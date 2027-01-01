import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from io import BytesIO
from pathlib import Path
from threading import Thread
from unittest.mock import Mock, patch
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


class ResultPersistenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.provider = Mock(return_value="ready")
        self.app = Relay(Path(directory.name) / "turns.db", self.provider)
        self.session_id = self.app.create_session()["id"]
        # Run the submitted worker synchronously so a transaction error reaches the test.
        with patch("relay.Thread") as worker:
            self.app.send(self.session_id, {"model": "demo", "prompt": "one", "revision": 0, "request_id": uuid4().hex})
        self.turn, = worker.call_args.kwargs["args"]

    def under_contention(self, *, lock, failures=1, changed_attempt=False):
        connect = sqlite3.connect
        transaction = self.app.transaction
        busy = []
        with closing(connect(self.app.database)) as holder:
            holder.execute("BEGIN IMMEDIATE" if lock == "writer" else "BEGIN")
            holder.execute("SELECT state FROM turns").fetchall()
            if changed_attempt:
                holder.execute("UPDATE turns SET attempt=2 WHERE id=?", (self.turn["id"],))

            @contextmanager
            def observe(*, write=False, timeout=5):
                try:
                    with transaction(write=write, timeout=timeout) as db:
                        yield db
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                        busy.append(exc.sqlite_errorcode)
                        if len(busy) == failures:
                            holder.commit()
                    raise

            # Exercise real BEGIN and COMMIT failures without waiting five seconds per lock.
            def short_connect(path, timeout):
                return connect(path, timeout=0.01)

            with patch.object(self.app, "transaction", observe), patch("relay.sqlite3.connect", short_connect):
                self.app.run_turn(self.turn)
        self.provider.assert_called_once()
        self.assertEqual(len(busy), failures)
        return self.app.session(self.session_id)["turns"][0]

    def test_writer_contention_preserves_one_completed_reply(self):
        turn = self.under_contention(lock="writer", failures=3)
        self.assertEqual((turn["state"], turn["attempt"], turn["reply"]), ("done", 1, "ready"))

    def test_busy_commit_preserves_the_provider_failure(self):
        self.provider.side_effect = providers.ProviderError("provider refused")
        turn = self.under_contention(lock="reader")
        self.assertEqual((turn["state"], turn["attempt"], turn["error"]), ("failed", 1, "provider refused"))

    def test_released_writer_cannot_overwrite_a_new_attempt(self):
        turn = self.under_contention(lock="writer", changed_attempt=True)
        self.assertEqual((turn["state"], turn["attempt"], turn["reply"]), ("pending", 2, None))

    def interrupt_after_busy(self, turn, lock="writer"):
        with closing(sqlite3.connect(self.app.database)) as holder:
            holder.execute("BEGIN IMMEDIATE" if lock == "writer" else "BEGIN")
            holder.execute("SELECT state FROM turns").fetchall()
            with patch("relay.time.sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                self.app.run_turn(turn)

    def test_restart_restores_both_contended_results_without_calling_provider(self):
        other = self.app.create_session()["id"]
        with patch("relay.Thread") as worker:
            self.app.send(other, {"model": "demo", "prompt": "two", "revision": 0, "request_id": uuid4().hex})
        second, = worker.call_args.kwargs["args"]
        self.interrupt_after_busy(self.turn)
        self.provider.side_effect = providers.ProviderError("provider refused")
        self.interrupt_after_busy(second, lock="reader")

        receipts = list(self.app.results.glob("*.json"))
        self.assertEqual(len(receipts), 2)
        for path in receipts:
            self.assertEqual(set(json.loads(path.read_text(encoding="utf-8"))),
                             {"id", "session_id", "request_id", "attempt", "reply", "error"})
        for _ in range(2):
            reopened = Relay(self.app.database, self.provider)
            with reopened.transaction() as db:
                rows = db.execute("SELECT state, reply, error, context, attempt FROM turns ORDER BY id").fetchall()
                self.assertEqual([tuple(row) for row in rows], [
                    ("done", "ready", None, "[]", 1),
                    ("failed", None, "provider refused", second["context"], 1),
                ])
        self.assertEqual(self.provider.call_count, 2)
        self.assertEqual(list(self.app.results.iterdir()), [])

    def test_recovery_matches_the_session_request_turn_and_attempt(self):
        self.interrupt_after_busy(self.turn)
        receipt, = self.app.results.glob("*.json")
        result = json.loads(receipt.read_text(encoding="utf-8"))
        receipt.unlink()
        for key in ("session_id", "request_id", "id", "attempt"):
            stale = {**result, key: uuid4().hex if key.endswith("_id") else result[key] + 1}
            self.app.save_result(stale)
        temp = self.app.results / "relay-result-unfinished.tmp"
        temp.write_bytes(b"{")
        reopened = Relay(self.app.database, self.provider)
        turn, = reopened.session(self.session_id)["turns"]
        self.assertEqual((turn["state"], turn["error"], turn["reply"]), ("failed", INTERRUPTED, None))
        self.assertEqual(list(self.app.results.iterdir()), [])
        self.provider.assert_called_once()

    def test_leftover_receipt_cannot_replace_a_terminal_result(self):
        self.interrupt_after_busy(self.turn)
        with self.app.transaction(write=True) as db:
            db.execute("UPDATE turns SET state='done', reply='committed', context='[]' WHERE id=?", (self.turn["id"],))
        reopened = Relay(self.app.database, self.provider)
        turn, = reopened.session(self.session_id)["turns"]
        self.assertEqual(turn["reply"], "committed")
        self.assertEqual(list(self.app.results.iterdir()), [])

    def test_failed_recovery_transaction_leaves_receipt_available_for_reopen(self):
        self.interrupt_after_busy(self.turn)
        receipt, = self.app.results.glob("*.json")
        with self.app.transaction(write=True) as db:
            db.execute("CREATE TRIGGER stop_restore BEFORE UPDATE ON turns BEGIN SELECT RAISE(ABORT, 'stop'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stop"):
            Relay(self.app.database, self.provider)
        self.assertTrue(receipt.is_file())
        with self.app.transaction(write=True) as db:
            db.execute("DROP TRIGGER stop_restore")
        reopened = Relay(self.app.database, self.provider)
        self.assertEqual(reopened.session(self.session_id)["turns"][0]["reply"], "ready")
        self.assertFalse(receipt.exists())

    def test_bad_receipts_do_not_block_valid_results(self):
        self.interrupt_after_busy(self.turn)
        valid, = self.app.results.glob("*.json")
        payload = json.loads(valid.read_text(encoding="utf-8"))
        invalid = ["{", "{}", json.dumps({**payload, "error": "also failed"}),
                   json.dumps({**payload, "attempt": []})]
        invalid_paths = []
        for number, content in enumerate(invalid):
            path = self.app.results / f"relay-result-bad-{number}.json"
            path.write_text(content, encoding="utf-8")
            invalid_paths.append(path)
        with self.assertLogs(level="WARNING") as logs:
            reopened = Relay(self.app.database, self.provider)
        self.assertEqual(set(self.app.results.iterdir()), set(invalid_paths))
        for path in invalid_paths:
            self.assertIn(str(path), "\n".join(logs.output))
        turn, = reopened.session(self.session_id)["turns"]
        self.assertEqual((turn["state"], turn["reply"]), ("done", "ready"))
        self.provider.assert_called_once()

    def test_unusable_receipt_directory_allows_in_memory_retry_and_restart(self):
        self.app.results.write_text("occupied", encoding="utf-8")
        with self.assertLogs(level="WARNING") as write_logs:
            turn = self.under_contention(lock="writer")
        self.assertEqual((turn["state"], turn["reply"]), ("done", "ready"))
        self.assertIn("receipt write failed", "\n".join(write_logs.output))
        with self.assertLogs(level="WARNING") as read_logs:
            reopened = Relay(self.app.database, self.provider)
        self.assertIn(str(self.app.results), "\n".join(read_logs.output))
        self.assertEqual(reopened.session(self.session_id)["turns"], [turn])

    def test_uncontended_result_creates_no_receipt_directory(self):
        self.app.run_turn(self.turn)
        self.assertFalse(self.app.results.exists())

    def test_unrelated_storage_error_is_propagated(self):
        with self.app.transaction(write=True) as db:
            db.execute("CREATE TRIGGER fail_update BEFORE UPDATE ON turns BEGIN DELETE FROM missing_table; END")
        with self.assertRaisesRegex(sqlite3.OperationalError, "missing_table") as raised:
            self.app.run_turn(self.turn)
        self.assertEqual(raised.exception.sqlite_errorcode, sqlite3.SQLITE_ERROR)
        self.provider.assert_called_once()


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
