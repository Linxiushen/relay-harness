import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import providers
from relay import Relay, server


def request(base, path, payload=None):
    params = {}
    if payload is not None:
        params = {"data": json.dumps(payload).encode(), "headers": {"Content-Type": "application/json"}}
    try:
        response = urlopen(Request(base + path, **params), timeout=5)
    except HTTPError as exc:
        response = exc
    with response:
        if response.headers.get_content_type() == "application/json":
            return response.code, json.load(response)
        return response.code, response.read()


def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.025)
    raise AssertionError("timed out waiting for condition")


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.calls = []

        def mock_call(model, messages, attempt, **kwargs):
            self.calls.append((model, messages, attempt))
            if model == "demo":
                return providers.call(model, messages, attempt, **kwargs)
            return "模型回复"

        self.http = server(Relay(Path(self.directory.name) / "relay.db", mock_call), 0)
        self.base = f"http://127.0.0.1:{self.http.server_port}"
        self.thread = Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.http.shutdown)
        env = patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test", "MOONSHOT_API_KEY": "test"})
        env.start()
        self.addCleanup(env.stop)
        status, session = request(self.base, "/api/sessions", {})
        self.assertEqual(status, 201)
        self.path = f"/api/sessions/{session['id']}"

    def turn(self, prompt, revision=0, model="demo", **fields):
        return {"request_id": uuid4().hex, "prompt": prompt, "revision": revision, "model": model, **fields}

    def wait_state(self, state):
        def poll():
            status, session = request(self.base, self.path)
            self.assertEqual(status, 200)
            turn = session["turns"][-1]
            return turn if turn["state"] == state else None

        return wait_until(poll)

    def test_demo_can_retry_without_duplicate_turn(self):
        payload = self.turn("中文问题", simulate_interruption=True)
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: request(self.base, self.path + "/turns", payload), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0][0], 202)
        failed = self.wait_state("failed")
        retry = f"{self.path}/turns/{failed['id']}/retry"
        self.assertEqual(request(self.base, retry, {"attempt": 1})[0], 202)
        done = self.wait_state("done")
        self.assertIn("中文问题", done["reply"])
        self.assertEqual((done["id"], done["attempt"]), (failed["id"], 2))
        self.assertEqual([attempt for _, _, attempt in self.calls], [1, 2])
        self.assertEqual(request(self.base, retry, {"attempt": 1})[0], 409)

    def test_cross_provider_sending_requires_current_explicit_consent(self):
        request(self.base, self.path + "/turns", self.turn("本地内容"))
        local = self.wait_state("done")
        first = self.turn("只发这条", local["id"], "deepseek")
        code, guard = request(self.base, self.path + "/turns", first)
        self.assertEqual(code, 409)
        self.assertTrue(guard["confirm_history_required"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(request(self.base, self.path + "/turns", {**first, "context": "prompt"})[0], 202)
        deepseek = self.wait_state("done")
        self.assertEqual(self.calls[-1][1], [{"role": "user", "content": "只发这条"}])
        stale = self.turn("接着来", local["id"], "kimi", confirm_history=True)
        self.assertEqual(request(self.base, self.path + "/turns", stale)[0], 409)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(request(self.base, self.path + "/turns", {**stale, "revision": deepseek["id"]})[0], 202)
        self.wait_state("done")
        self.assertEqual([message["role"] for message in self.calls[-1][1]], ["user", "assistant", "user", "assistant", "user"])

    def test_skip_leaves_failed_prompt_out_of_future_context(self):
        request(self.base, self.path + "/turns", self.turn("中断记录", simulate_interruption=True))
        failed = self.wait_state("failed")
        skip = f"{self.path}/turns/{failed['id']}/skip"
        self.assertEqual(request(self.base, skip, {"attempt": 1})[0], 200)
        self.assertEqual(request(self.base, self.path + "/turns", self.turn("下一个问题", failed["id"]))[0], 202)
        self.wait_state("done")
        self.assertEqual(self.calls[-1][1], [{"role": "user", "content": "下一个问题"}])
        status, session = request(self.base, self.path)
        self.assertEqual(status, 200)
        self.assertEqual([turn["state"] for turn in session["turns"]], ["skipped", "done"])


class RestartTest(unittest.TestCase):
    def test_restart_updates_legacy_interruption_messages_only_once(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "legacy.db"
            relay = Relay(db)
            session_id = relay.create_session()["id"]
            old = "服务上次关闭前未确认回复。你的问题已保存，重试可能产生额外费用。"
            with relay.transaction(write=True) as conn:
                conn.executemany(
                    """INSERT INTO turns(session_id, request_id, model, prompt, context_mode, context,
                                         simulate, state, attempt, error)
                       VALUES (?, ?, ?, '原问题', 'recent', '[]', 0, 'failed', 2, ?)""",
                    [(session_id, uuid4().hex, model, error)
                     for model, error in (("demo", old), ("deepseek", old), ("kimi", "普通错误"))],
                )
            recovered = Relay(db).session(session_id)
            demo, remote, other = recovered["turns"]
            self.assertIn("免费重试", demo["error"])
            self.assertIn("是否完成或计费", remote["error"])
            self.assertEqual(other["error"], "普通错误")
            self.assertTrue(all(turn["state"] == "failed" and turn["attempt"] == 2 for turn in recovered["turns"]))
            self.assertEqual(Relay(db).session(session_id), recovered)

    def test_cli_recovers_a_pending_turn_after_the_server_process_is_killed(self):
        cwd = Path(__file__).parent
        with tempfile.TemporaryDirectory() as directory:
            db = str(Path(directory) / "recovery.db")
            mock = """
from pathlib import Path
from threading import Event
import relay

def wait_for_interrupt(model, *args, **kwargs):
    Path('entered-' + model).touch()
    Event().wait()

factory = relay.Relay
relay.Relay = lambda db: factory(db, wait_for_interrupt)
relay.main()
"""
            env = {**os.environ, "PYTHONPATH": str(cwd.resolve()), "DEEPSEEK_API_KEY": "fixture"}
            turns = {}
            command = [sys.executable, "-B", "-c", mock, "--db", db, "--port", "0"]
            with subprocess.Popen(command, cwd=directory, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as old:
                try:
                    base = self.wait_for_address(old)
                    for model in ("demo", "deepseek"):
                        _, session = request(base, "/api/sessions", {})
                        path = f"/api/sessions/{session['id']}"
                        body = {"request_id": uuid4().hex, "revision": 0, "model": model, "prompt": "进程重启"}
                        code, accepted = request(base, path + "/turns", body)
                        self.assertEqual(code, 202)
                        wait_until((Path(directory) / f"entered-{model}").is_file)
                        self.assertEqual(request(base, path)[1]["turns"][0]["state"], "pending")
                        turns[model] = path, body, accepted["id"]
                finally:
                    old.kill()
                    old.wait(timeout=5)

            command = [sys.executable, "-B", str(cwd.resolve() / "relay.py"), "--db", db, "--port", "0"]
            env["DEEPSEEK_API_KEY"] = ""
            with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as new:
                try:
                    base = self.wait_for_address(new)
                    for model, (path, body, turn_id) in turns.items():
                        with self.subTest(model=model):
                            self.assertEqual(request(base, path + "/turns", body), (202, {"id": turn_id}))
                            status, session = request(base, path)
                            self.assertEqual(status, 200)
                            (turn,) = session["turns"]
                            self.assertEqual((turn["id"], turn["state"], turn["attempt"], turn["prompt"]),
                                             (turn_id, "failed", 1, "进程重启"))
                            if model == "demo":
                                self.assertIn("免费重试", turn["error"])
                            else:
                                self.assertIn("是否完成或计费", turn["error"])
                                self.assertIn("重新发送", turn["error"])
                                self.assertEqual(request(base, f"{path}/turns/{turn_id}/retry", {"attempt": 1})[0], 409)

                    path, _, turn_id = turns["demo"]
                    code, _ = request(base, f"{path}/turns/{turn_id}/retry", {"attempt": 1})
                    self.assertEqual(code, 202)

                    def reply_arrives():
                        recovered = request(base, path)[1]["turns"][0]
                        return recovered if recovered["state"] == "done" else None

                    recovered = wait_until(reply_arrives)
                    self.assertEqual(recovered["attempt"], 2)
                    self.assertIn("进程重启", recovered["reply"])
                finally:
                    new.kill()
                    new.wait(timeout=5)

    def wait_for_address(self, process):
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(process.stdout.readline)
            try:
                line = pending.result(timeout=5).strip()
            except TimeoutError:
                process.kill()
                raise
        self.assertTrue(line.startswith("Relay: http://127.0.0.1:"), line)
        return line.removeprefix("Relay: ").rstrip("/")


class ProviderTests(unittest.TestCase):
    def test_provider_wire_contract_and_reply_extraction(self):
        messages = [{"role": "user", "content": "你好"}]
        response = {"choices": [{"finish_reason": "stop", "message": {"content": " 你好 ", "reasoning_content": "private"}}]}
        for model_id, model in providers.MODELS.items():
            if model_id == "demo":
                continue
            with self.subTest(model=model_id), patch.dict(os.environ, {model.key_env: "fixture"}), patch("providers.build_opener") as opener:
                opener.return_value.open.return_value = BytesIO(json.dumps(response).encode())
                self.assertEqual(providers.call(model_id, messages, 1), "你好")
                req = opener.return_value.open.call_args.args[0]
                self.assertEqual((req.get_method(), req.full_url, req.get_header("Authorization")),
                                 ("POST", model.endpoint, "Bearer fixture"))
                self.assertEqual(json.loads(req.data), {"messages": messages, "model": model.name, "stream": False, **model.options})


if __name__ == "__main__":
    unittest.main()
