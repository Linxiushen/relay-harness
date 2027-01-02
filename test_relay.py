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
from threading import Event, Thread
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import providers
from relay import DEMO_INTERRUPTED, Relay, WebHandler, server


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

    def test_database_busy_returns_retryable_errors_without_admitting_a_turn(self):
        payload = self.turn("retry after the database is available")
        connect = sqlite3.connect
        with closing(connect(self.http.relay.database)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            # Exercise real lock errors without waiting for the production timeout.
            with patch("relay.sqlite3.connect", side_effect=lambda path, timeout: connect(path, timeout=0)):
                for route, body in [(self.path + "/status", None), (self.path + "/turns", payload)]:
                    status, response = request(self.base, route, body)
                    self.assertEqual(status, 503)
                    self.assertIn("数据库", response["error"])
            self.assertEqual(writer.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
            writer.rollback()
        self.assertEqual(self.calls, [])
        sent = request(self.base, self.path + "/turns", payload)
        self.assertEqual(sent[0], 202)
        self.assertEqual(request(self.base, self.path + "/turns", payload), sent)
        self.wait_state("done")
        self.assertEqual(len(self.calls), 1)

    def test_unrelated_sql_error_is_not_reported_as_database_busy(self):
        handler = Mock(spec=WebHandler)
        with closing(sqlite3.connect(":memory:")) as db:
            with self.assertRaises(sqlite3.OperationalError) as failure:
                WebHandler.handle_api(handler, lambda: db.execute("SELECT * FROM missing_table"))
        self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_ERROR)
        handler.send_json.assert_not_called()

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

    def test_worker_start_failure_preserves_send_and_retry(self):
        def refused(path, payload):
            before = request(self.base, self.path)
            call_count = len(self.calls)
            with patch("relay.Thread") as worker:
                worker.return_value.start.side_effect = RuntimeError("can't start new thread")
                for _ in range(4):
                    self.assertEqual(request(self.base, path, payload)[0], 503)
                self.assertEqual(worker.return_value.start.call_count, 4)
            self.assertEqual(request(self.base, self.path), before)
            self.assertEqual(len(self.calls), call_count)

        send = self.path + "/turns"
        payload = self.turn("recover", simulate_interruption=True)
        refused(send, payload)
        self.assertEqual(request(self.base, send, payload)[0], 202)
        failed = self.wait_state("failed")
        retry = f"{send}/{failed['id']}/retry"
        refused(retry, {"attempt": 1})
        self.assertEqual(request(self.base, retry, {"attempt": 1})[0], 202)
        self.assertEqual(self.wait_state("done")["attempt"], 2)
        self.assertEqual([a for _, _, a in self.calls], [1, 2])
        self.assertEqual(self.calls[0][1], self.calls[1][1])

    def test_commit_failure_prevents_dispatch_on_send_and_retry(self):
        relay = self.http.relay
        session_id = self.path.rsplit("/", 1)[1]
        transaction = relay.transaction

        @contextmanager
        def reject_commit(*, write=False):
            with transaction(write=write) as db:
                yield db
                if write:
                    # The deferred FK violation makes SQLite reject the commit.
                    db.execute("PRAGMA defer_foreign_keys=ON")
                    db.execute("UPDATE turns SET session_id='missing' WHERE session_id=?", (session_id,))

        def rejected(operation):
            before = relay.session(session_id)
            call_count = len(self.calls)
            workers = []

            def capture_thread(*args, **kwargs):
                thread = Thread(*args, **kwargs)
                workers.append(thread)
                return thread

            with patch.object(relay, "transaction", reject_commit), patch("relay.Thread", capture_thread):
                for _ in range(4):
                    with self.assertRaises(sqlite3.IntegrityError):
                        operation()
            self.assertEqual(len(workers), 4)
            for thread in workers:
                thread.join(5)
                self.assertFalse(thread.is_alive())
            self.assertEqual(relay.session(session_id), before)
            self.assertEqual(len(self.calls), call_count)

        payload = self.turn("recover", simulate_interruption=True)
        rejected(lambda: relay.send(session_id, payload))
        turn_id = relay.send(session_id, payload)
        self.wait_state("failed")
        rejected(lambda: relay.retry(session_id, turn_id, {"attempt": 1}))
        self.assertEqual(relay.retry(session_id, turn_id, {"attempt": 1}), turn_id)
        self.assertEqual(self.wait_state("done")["attempt"], 2)
        self.assertEqual([a for _, _, a in self.calls], [1, 2])
        self.assertEqual(self.calls[0][1], self.calls[1][1])

    def test_replay_and_conflict_when_all_workers_are_busy(self):
        completed = self.turn("original")
        done = request(self.base, self.path + "/turns", completed)
        self.assertEqual(done[0], 202)
        self.wait_state("done")

        release = Event()
        original_call = self.http.relay.call

        def hold(*args, **kwargs):
            if not release.wait(15):
                raise RuntimeError("test worker timed out")
            return original_call(*args, **kwargs)

        active = []
        self.http.relay.call = hold
        try:
            for index in range(4):
                status, session = request(self.base, "/api/sessions", {})
                self.assertEqual(status, 201)
                path = f"/api/sessions/{session['id']}"
                payload = self.turn("pending")
                if index == 3:
                    with ThreadPoolExecutor(max_workers=2) as executor:
                        result, repeat = executor.map(lambda _: request(self.base, path + "/turns", payload), range(2))
                    self.assertEqual(repeat, result)
                else:
                    result = request(self.base, path + "/turns", payload)
                self.assertEqual(result[0], 202)
                active.append((path, payload, result))

            path, pending, accepted = active[0]
            self.assertEqual(request(self.base, path + "/turns", pending), accepted)
            self.assertEqual(request(self.base, self.path + "/turns", completed), done)
            self.assertEqual(request(self.base, path + "/turns", {**pending, "prompt": "changed"})[0], 409)
            new_turn = self.turn("new", done[1]["id"])
            reply = request(self.base, self.path + "/turns", new_turn)
            self.assertEqual(reply[0], 503)
            self.assertEqual(len(request(self.base, self.path)[1]["turns"]), 1)
        finally:
            release.set()
            for path, _, _ in active:
                wait_until(lambda: request(self.base, path)[1]["turns"][0]["state"] == "done")
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(request(self.base, self.path + "/turns", new_turn)[0], 202)
        self.wait_state("done")
        self.assertEqual(len(self.calls), 6)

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

    def test_status_tracks_latest_turn_and_attempt_without_returning_history(self):
        status_path = self.path + "/status"
        self.assertEqual(request(self.base, status_path), (200, None))
        self.assertEqual(request(self.base, f"/api/sessions/{uuid4().hex}/status")[0], 404)
        payload = self.turn("中断后重试", simulate_interruption=True)
        code, accepted = request(self.base, self.path + "/turns", payload)
        self.assertEqual(code, 202)
        self.wait_state("failed")
        expected = {"id": accepted["id"], "state": "failed", "attempt": 1}
        self.assertEqual(request(self.base, status_path), (200, expected))
        retry = f"{self.path}/turns/{accepted['id']}/retry"
        self.assertEqual(request(self.base, retry, {"attempt": 1})[0], 202)
        self.wait_state("done")
        self.assertEqual(request(self.base, status_path), (200, {**expected, "state": "done", "attempt": 2}))
        code, following = request(self.base, self.path + "/turns", self.turn("下一条", revision=accepted["id"]))
        self.assertEqual(code, 202)
        self.wait_state("done")
        self.assertEqual(request(self.base, status_path), (200, {"id": following["id"], "state": "done", "attempt": 1}))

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


class ResultPersistenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.provider = Mock(return_value="ready")
        self.app = Relay(Path(directory.name) / "turns.db", self.provider)
        self.session_id = self.app.create_session()["id"]
        self.turn = self.prepare_turn(self.session_id, "one")

    def prepare_turn(self, session_id, prompt):
        # Exercise terminal writes synchronously while retaining real admission and storage.
        with patch("relay.Thread"):
            turn_id = self.app.send(session_id, {"model": "demo", "prompt": prompt, "revision": 0,
                                                 "request_id": uuid4().hex})
        with self.app.transaction() as db:
            return dict(db.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone())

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
        second = self.prepare_turn(other, "two")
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

    def test_restart_preserves_partial_reply_and_failure_reason(self):
        self.provider.side_effect = providers.ProviderError("response length limit", partial_reply="visible answer")
        self.interrupt_after_busy(self.turn)
        for _ in range(2):
            reopened = Relay(self.app.database, self.provider)
            record, = reopened.session(self.session_id)["turns"]
            self.assertEqual((record["state"], record["attempt"], record["reply"], record["error"]),
                             ("failed", 1, "visible answer", "response length limit"))
        self.provider.assert_called_once()
        self.assertEqual(list(self.app.results.iterdir()), [])

    def test_stop_before_restart_discards_late_partial_reply(self):
        self.provider.side_effect = providers.ProviderError("response length limit", partial_reply="late text")
        self.interrupt_after_busy(self.turn)
        self.app.stop(self.session_id, self.turn["id"], {"attempt": 1})
        reopened = Relay(self.app.database, self.provider)
        record, = reopened.session(self.session_id)["turns"]
        self.assertEqual((record["state"], record["reply"], record["error"]), ("stopped", None, None))
        self.provider.assert_called_once()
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
        self.assertEqual((turn["state"], turn["error"], turn["reply"]), ("failed", DEMO_INTERRUPTED, None))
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
        invalid = ["{", "{}", json.dumps({**payload, "reply": None, "error": None}),
                   json.dumps({**payload, "reply": [], "error": "cut short"}), json.dumps({**payload, "error": 1}),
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
