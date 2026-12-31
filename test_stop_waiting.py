import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread, current_thread
from uuid import uuid4

import providers
from relay import Relay, server
from test_relay import request, wait_until


def new_session(base):
    status, session = request(base, "/api/sessions", {})
    if status != 201:
        raise AssertionError((status, session))
    return f"/api/sessions/{session['id']}"


def message(prompt, revision=0):
    return {"request_id": uuid4().hex, "prompt": prompt, "revision": revision, "model": "demo"}


class StopWaitingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.blocked = {}

        def provider(model, messages, attempt, **options):
            prompt = messages[-1]["content"]
            if options["simulate_interruption"] and attempt == 1:
                raise providers.ProviderError("first attempt failed")
            if prompt in self.blocked:
                release, workers = self.blocked[prompt]
                workers.append(current_thread())
                if not release.wait(15):
                    raise AssertionError("test did not release the provider")
                if prompt == "late failure":
                    raise providers.ProviderError("late failure")
            return json.dumps(messages)

        http = server(Relay(Path(temp.name) / "relay.db", provider), 0)
        self.base = f"http://127.0.0.1:{http.server_port}"
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(http.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(http.shutdown)

    def block(self, prompt):
        release, workers = Event(), []
        self.blocked[prompt] = release, workers

        def finish():
            release.set()
            for worker in workers:
                worker.join(5)
                self.assertFalse(worker.is_alive())

        self.addCleanup(finish)
        return finish

    def send(self, path, payload):
        code, body = request(self.base, path + "/turns", payload)
        self.assertEqual(code, 202, body)
        return body["id"]

    def test_late_success_and_failure_do_not_overwrite_stop_or_enter_history(self):
        for prompt in ("late success", "late failure"):
            with self.subTest(prompt=prompt):
                path = new_session(self.base)
                finish = self.block(prompt)
                turn_id = self.send(path, message(prompt))
                wait_until(lambda: self.blocked[prompt][1])
                stop = f"{path}/turns/{turn_id}/stop"
                for _ in range(2):
                    self.assertEqual(request(self.base, stop, {"attempt": 1}), (200, {"id": turn_id}))

                next_id = self.send(path, message("follow-up", turn_id))
                finish()
                def completed():
                    turns = request(self.base, path)[1]["turns"]
                    return turns if turns[-1]["state"] == "done" else None

                stopped, done = wait_until(completed)
                self.assertEqual((stopped["prompt"], stopped["state"], stopped["reply"], stopped["error"]),
                                 (prompt, "stopped", None, None))
                self.assertEqual(done["id"], next_id)
                self.assertEqual(json.loads(done["reply"]), [{"role": "user", "content": "follow-up"}])
                self.assertEqual(request(self.base, f"{path}/turns/{next_id}/stop", {"attempt": 1})[0], 409)

    def test_stale_stop_cannot_interrupt_retried_attempt(self):
        path = new_session(self.base)
        self.block("retry")
        turn_id = self.send(path, {**message("retry"), "simulate_interruption": True})
        action = f"{path}/turns/{turn_id}"
        wait_until(lambda: request(self.base, path)[1]["turns"][0]["state"] == "failed")
        self.assertEqual(request(self.base, action + "/stop", {"attempt": 1})[0], 409)
        self.assertEqual(request(self.base, action + "/retry", {"attempt": 1})[0], 202)
        wait_until(lambda: self.blocked["retry"][1])
        for body, expected in (({"attempt": 1}, 409), ({"attempt": True}, 400), ({}, 400)):
            self.assertEqual(request(self.base, action + "/stop", body)[0], expected)
        other = new_session(self.base)
        self.assertEqual(request(self.base, f"{other}/turns/{turn_id}/stop", {"attempt": 2})[0], 404)
        turn = request(self.base, path)[1]["turns"][0]
        self.assertEqual((turn["state"], turn["attempt"]), ("pending", 2))
        self.assertEqual(request(self.base, action + "/stop", {"attempt": 2})[0], 200)

    def test_stopped_requests_hold_capacity_until_provider_exits(self):
        workers = []
        stopped = []
        for index in range(4):
            prompt = f"blocked {index}"
            workers.append(self.block(prompt))
            path = new_session(self.base)
            payload = message(prompt)
            turn_id = self.send(path, payload)
            wait_until(lambda: self.blocked[prompt][1])
            self.assertEqual(request(self.base, f"{path}/turns/{turn_id}/stop", {"attempt": 1})[0], 200)
            stopped.append((path, payload, turn_id))

        # A client that lost its acknowledgement can still find the stopped turn at capacity.
        for path, payload, turn_id in stopped:
            self.assertEqual(self.send(path, payload), turn_id)
            self.assertEqual(request(self.base, path + "/status"),
                             (200, {"id": turn_id, "state": "stopped", "attempt": 1}))
            self.assertEqual(len(self.blocked[payload["prompt"]][1]), 1)
        path = new_session(self.base)
        pending = message("after capacity returns")
        self.assertEqual(request(self.base, path + "/turns", pending)[0], 503)
        self.assertEqual(request(self.base, path)[1]["turns"], [])
        workers[0]()
        self.send(path, pending)
        wait_until(lambda: request(self.base, path)[1]["turns"][0]["state"] == "done")


@contextmanager
def cli(directory, code):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent)}
    command = [sys.executable, "-B", "-c", code, "--db", "relay.db", "--port", "0"]
    with subprocess.Popen(command, cwd=directory, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True) as child:
        try:
            with ThreadPoolExecutor(1) as reader:
                try:
                    line = reader.submit(child.stdout.readline).result(timeout=5).strip()
                except TimeoutError:
                    child.kill()
                    raise
            if not line.startswith("Relay: http://127.0.0.1:"):
                raise AssertionError(f"Relay did not start: {line!r}")
            yield line.removeprefix("Relay: ").rstrip("/")
        finally:
            child.kill()
            child.wait(timeout=5)


class StoppedRestartTest(unittest.TestCase):
    def test_stopped_turn_survives_kill_while_provider_is_still_running(self):
        blocked = """
from pathlib import Path
from threading import Event
import relay

def provider(*args, **kwargs):
    Path("entered").touch()
    Event().wait()

factory = relay.Relay
relay.Relay = lambda db: factory(db, provider)
relay.main()
"""
        with tempfile.TemporaryDirectory() as directory:
            with cli(directory, blocked) as base:
                path = new_session(base)
                status, turn = request(base, path + "/turns", message("saved question"))
                self.assertEqual(status, 202)
                turn_id = turn["id"]
                wait_until((Path(directory) / "entered").is_file)
                stop = f"{path}/turns/{turn_id}/stop"
                self.assertEqual(request(base, stop, {"attempt": 1})[0], 200)
            with cli(directory, "import relay; relay.main()") as base:
                [saved] = request(base, path)[1]["turns"]
                self.assertEqual((saved["id"], saved["prompt"], saved["attempt"], saved["state"], saved["reply"]),
                                 (turn_id, "saved question", 1, "stopped", None))
                self.assertEqual(request(base, stop, {"attempt": 1}), (200, {"id": turn_id}))
                self.assertEqual(request(base, path + "/turns", message("new question", turn_id))[0], 202)
                wait_until(lambda: request(base, path)[1]["turns"][-1]["state"] == "done")
