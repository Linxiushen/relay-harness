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
from relay import INTERRUPTED, Relay, server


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

    def test_partial_reply_survives_a_failed_retry_until_a_complete_reply_arrives(self):
        self.http.relay.call = providers.call
        partial = "第一行\n第二"
        choices = [("length", partial), ("content_filter", "不可显示"), ("stop", "完整回复")]
        with patch("providers.build_opener") as opener:
            post = opener.return_value.open
            post.side_effect = [BytesIO(json.dumps({"choices": [{
                "finish_reason": reason, "message": {"content": content, "reasoning_content": "不可显示"}
            }]}).encode()) for reason, content in choices]
            payload = self.turn("请列举", model="deepseek")
            self.assertEqual(request(self.base, self.path + "/turns", payload)[0], 202)
            failed = self.wait_state("failed")
            self.assertEqual(failed["reply"], partial)
            retry = f"{self.path}/turns/{failed['id']}/retry"
            self.assertEqual(request(self.base, retry, {"attempt": 1})[0], 409)
            self.assertEqual(post.call_count, 1)
            self.assertEqual(request(self.base, retry, {"attempt": 1, "confirm_retry": True})[0], 202)
            self.assertEqual(self.wait_state("failed")["reply"], partial)
            self.assertEqual(request(self.base, retry, {"attempt": 2, "confirm_retry": True})[0], 202)
            self.assertEqual(self.wait_state("done")["reply"], "完整回复")
            sent = [json.loads(call.args[0].data)["messages"] for call in post.call_args_list]
            self.assertEqual(sent, [[{"role": "user", "content": "请列举"}]] * 3)


class RestartTest(unittest.TestCase):
    def test_cli_recovers_a_pending_turn_after_the_server_process_is_killed(self):
        cwd = Path(__file__).parent
        with tempfile.TemporaryDirectory() as directory:
            db = str(Path(directory) / "recovery.db")
            mock = """
from pathlib import Path
from threading import Event
import relay

def wait_for_interrupt(*args, **kwargs):
    Path('entered').touch()
    Event().wait()

factory = relay.Relay
relay.Relay = lambda db: factory(db, wait_for_interrupt)
relay.main()
"""
            env = {**os.environ, "PYTHONPATH": str(cwd.resolve())}
            command = [sys.executable, "-B", "-c", mock, "--db", db, "--port", "0"]
            with subprocess.Popen(command, cwd=directory, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as old:
                try:
                    base = self.wait_for_address(old)
                    _, session = request(base, "/api/sessions", {})
                    path = f"/api/sessions/{session['id']}"
                    code, _ = request(base, path + "/turns", {"request_id": uuid4().hex, "revision": 0, "model": "demo", "prompt": "进程重启"})
                    self.assertEqual(code, 202)
                    wait_until((Path(directory) / "entered").is_file)
                    self.assertEqual(request(base, path)[1]["turns"][0]["state"], "pending")
                finally:
                    old.kill()
                    old.wait(timeout=5)

            command = [sys.executable, "-B", str(cwd.resolve() / "relay.py"), "--db", db, "--port", "0"]
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as new:
                try:
                    base = self.wait_for_address(new)
                    status, session = request(base, path)
                    self.assertEqual(status, 200)
                    turn = session["turns"][0]
                    self.assertEqual((turn["state"], turn["error"], turn["attempt"], turn["prompt"]),
                                     ("failed", INTERRUPTED, 1, "进程重启"))
                    code, _ = request(base, f"{path}/turns/{turn['id']}/retry", {"attempt": 1})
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
    def test_only_visible_text_from_a_length_limited_reply_can_be_preserved(self):
        for reason, content in [("length", "  "), ("tool_calls", "前言"), ("content_filter", "片段")]:
            with self.subTest(reason=reason), patch.dict(os.environ, DEEPSEEK_API_KEY="fixture"), patch("providers.build_opener") as opener:
                response = {"choices": [{"finish_reason": reason, "message": {"content": content, "reasoning_content": "推理"}}]}
                opener.return_value.open.return_value = BytesIO(json.dumps(response).encode())
                with self.assertRaises(providers.ProviderError) as error:
                    providers.call("deepseek", [{"role": "user", "content": "提问"}], 1)
                self.assertIsNone(error.exception.partial_reply)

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
