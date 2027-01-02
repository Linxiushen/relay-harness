"""Single-user, local web app for portable text conversations."""

import argparse
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore, Event, Thread
from uuid import UUID, uuid4

import providers

WEB = Path(__file__).with_name("web")
HISTORY_LIMIT = 8
LEGACY_INTERRUPTED = "服务上次关闭前未确认回复。你的问题已保存，重试可能产生额外费用。"
DEMO_INTERRUPTED = "工作台重启后，本地演示已中断。你的问题已保存，可以免费重试或跳过。"
INTERRUPTED = "工作台重启后已停止等待回复。你的问题已保存。供应商可能仍在处理，Relay 无法确认上次请求是否完成或计费。重试会重新发送，可能再次计费。"
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    request_id TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt TEXT NOT NULL,
    context_mode TEXT NOT NULL,
    context TEXT NOT NULL,
    simulate INTEGER NOT NULL,
    state TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    reply TEXT,
    error TEXT,
    UNIQUE (session_id, request_id)
);
CREATE INDEX IF NOT EXISTS turns_by_session ON turns(session_id, id);
"""
FINISH_TURN = """
UPDATE turns SET reply=COALESCE(:reply, reply), error=:error,
    state=CASE WHEN :error IS NULL THEN 'done' ELSE 'failed' END,
    context=CASE WHEN :error IS NULL THEN '[]' ELSE context END
WHERE id=:id AND session_id=:session_id AND request_id=:request_id
    AND attempt=:attempt AND state='pending'
"""


def discard_receipt(path):
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logging.warning("Could not remove result receipt %s: %s", path, exc)


class InputError(Exception):
    def __init__(self, status, message, **details):
        super().__init__(message)
        self.status = status
        self.body = {"error": message, **details}


@contextmanager
def instance_lock(database):
    """The restart transition belongs to one server process per database."""
    with database.with_name(database.name + ".lock").open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            import msvcrt
        except ImportError:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        yield


class Relay:
    def __init__(self, database, call=providers.call):
        self.database = Path(database)
        self.results = self.database.with_name(self.database.name + ".results")
        self.call = call
        self.slots = BoundedSemaphore(4)
        with self.transaction(write=True) as db:
            db.executescript(SCHEMA)
            # executescript commits the initial transaction before running the schema.
            db.execute("BEGIN IMMEDIATE")
            receipts = self.restore_results(db)
            db.execute(
                """UPDATE turns SET state='failed', error=CASE WHEN model='demo' THEN ? ELSE ? END
                   WHERE state='pending' OR (state='failed' AND error=?)""",
                (DEMO_INTERRUPTED, INTERRUPTED, LEGACY_INTERRUPTED),
            )
        for path in receipts:
            discard_receipt(path)

    def restore_results(self, db):
        try:
            entries = list(self.results.iterdir())
        except FileNotFoundError:
            return []
        except OSError as exc:
            logging.warning("Could not read result directory %s: %s", self.results, exc)
            return []
        receipts = []
        for path in entries:
            if not path.name.startswith("relay-result-") or path.suffix not in (".json", ".tmp"):
                continue
            if path.suffix == ".json":
                try:
                    with path.open(encoding="utf-8") as stream:
                        result = json.load(stream)
                    if not isinstance(result, dict):
                        raise ValueError("expected a result object")
                    for key in ("id", "attempt"):
                        if type(result[key]) is not int or not 0 < result[key] < 2**63:
                            raise ValueError(f"invalid {key}")
                    for key in ("session_id", "request_id"):
                        if not isinstance(result[key], str):
                            raise ValueError(f"invalid {key}")
                    reply, error = result["reply"], result["error"]
                    if reply is None and error is None:
                        raise ValueError("missing reply and error")
                    if any(value is not None and not isinstance(value, str) for value in (reply, error)):
                        raise ValueError("expected text for reply and error")
                    db.execute(FINISH_TURN, result)
                except (OSError, ValueError, KeyError, RecursionError) as exc:
                    logging.warning("Could not restore result receipt %s: %s", path, exc)
                    continue
            receipts.append(path)
        return receipts

    def save_result(self, result):
        self.results.mkdir(mode=0o700, exist_ok=True)
        stream = tempfile.NamedTemporaryFile(dir=self.results, prefix="relay-result-", suffix=".tmp",
                                             mode="w", encoding="utf-8", delete=False)
        temporary = Path(stream.name)
        path = self.results / f"relay-result-{uuid4().hex}.json"
        try:
            with stream:
                json.dump(result, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except BaseException:
            discard_receipt(temporary)
            raise
        return path

    @contextmanager
    def transaction(self, *, write=False, timeout=5):
        with closing(sqlite3.connect(self.database, timeout=timeout)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def sessions(self):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM sessions ORDER BY created_at DESC")]

    def create_session(self):
        session = {"id": uuid4().hex, "title": "新会话", "created_at": datetime.now(UTC).isoformat()}
        with self.transaction(write=True) as db:
            db.execute("INSERT INTO sessions VALUES (:id, :title, :created_at)", session)
        return session

    @staticmethod
    def require_session(db, session_id):
        row = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise InputError(404, "找不到这个会话。")
        return dict(row)

    def session(self, session_id):
        with self.transaction() as db:
            session = self.require_session(db, session_id)
            turns = [dict(row) for row in db.execute(
                "SELECT id, model, prompt, state, attempt, reply, error FROM turns WHERE session_id=? ORDER BY id",
                (session_id,),
            )]
        return {**session, "turns": turns, "revision": turns[-1]["id"] if turns else 0}

    def latest_turn_status(self, session_id):
        with self.transaction() as db:
            self.require_session(db, session_id)
            row = db.execute(
                "SELECT id, state, attempt FROM turns WHERE session_id=? ORDER BY id DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            return dict(row) if row else None

    def with_worker(self, prepare):
        reserved = False
        ready = Event()
        committed = None

        def reserve_worker():
            nonlocal reserved
            if not self.slots.acquire(blocking=False):
                raise InputError(503, "当前有四个请求在运行。请稍后再试。")
            reserved = True

        def run_after_commit():
            ready.wait()
            if committed is not None:
                self.run_turn(committed)

        try:
            # Starting inside the transaction lets a failed launch roll back the turn or retry.
            with prepare(reserve_worker) as turn:
                if reserved:
                    try:
                        Thread(target=run_after_commit, daemon=True).start()
                    except RuntimeError as exc:
                        raise InputError(503, "暂时无法启动请求，请稍后再试。") from exc
            committed = turn
        finally:
            if reserved and committed is None:
                self.slots.release()
            ready.set()
        return turn["id"]

    def send(self, session_id, body):
        model = body.get("model")
        prompt = body.get("prompt")
        request_id = body.get("request_id")
        revision = body.get("revision")
        context_mode = body.get("context", "recent")
        if not isinstance(model, str) or model not in providers.MODELS:
            raise InputError(400, "请选择一个可用模型。")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4000:
            raise InputError(400, "请输入 1 至 4,000 字符。")
        try:
            request_id = UUID(request_id).hex
        except (TypeError, ValueError, AttributeError):
            raise InputError(400, "请求编号无效。") from None
        if context_mode not in ("recent", "prompt") or type(revision) is not int:
            raise InputError(400, "会话版本或历史范围无效。")
        prompt = prompt.strip()
        simulate = model == "demo" and body.get("simulate_interruption") is True

        @contextmanager
        def prepare(reserve_worker):
            with self.transaction(write=True) as db:
                old = db.execute("SELECT * FROM turns WHERE session_id=? AND request_id=?", (session_id, request_id)).fetchone()
                if old:
                    if (old["model"], old["prompt"], old["context_mode"], bool(old["simulate"])) != (model, prompt, context_mode, simulate):
                        raise InputError(409, "这个请求编号已用于另一条消息。")
                    yield dict(old)
                    return
                reserve_worker()
                self.require_session(db, session_id)
                previous = db.execute("SELECT id, state FROM turns WHERE session_id=? ORDER BY id DESC LIMIT 1", (session_id,)).fetchone()
                if previous and previous["state"] in ("pending", "failed"):
                    raise InputError(409, "请先处理这个会话中尚未完成的请求。")
                if revision != (previous["id"] if previous else 0):
                    raise InputError(409, "会话已更新，请查看最新内容后再发送。")
                if not providers.MODELS[model].available:
                    raise InputError(400, "此模型缺少 API 密钥。")
                history = []
                if context_mode == "recent":
                    history = db.execute(
                        "SELECT model, prompt, reply FROM turns WHERE session_id=? AND state='done' ORDER BY id DESC LIMIT ?",
                        (session_id, HISTORY_LIMIT),
                    ).fetchall()[::-1]
                different = model != "demo" and any(row["model"] != model for row in history)
                if different and body.get("confirm_history") is not True:
                    raise InputError(409, "请选择是否向该模型共享历史。", confirm_history_required=True, count=len(history))
                messages = []
                for row in history:
                    messages.append({"role": "user", "content": row["prompt"]})
                    messages.append({"role": "assistant", "content": row["reply"]})
                messages.append({"role": "user", "content": prompt})
                result = db.execute(
                    """INSERT INTO turns(session_id, request_id, model, prompt, context_mode, context, simulate, state, attempt)
                       VALUES (?,?,?,?,?,?,?, 'pending', 1)""",
                    (session_id, request_id, model, prompt, context_mode, json.dumps(messages, ensure_ascii=False), int(simulate)),
                )
                if not previous:
                    title = " ".join(prompt.split())[:36]
                    db.execute("UPDATE sessions SET title=? WHERE id=?", (title, session_id))
                yield dict(db.execute("SELECT * FROM turns WHERE id=?", (result.lastrowid,)).fetchone())

        return self.with_worker(prepare)

    def retry(self, session_id, turn_id, body):
        attempt = body.get("attempt")
        if type(attempt) is not int:
            raise InputError(400, "请求版本无效。")

        @contextmanager
        def prepare(reserve_worker):
            reserve_worker()
            with self.transaction(write=True) as db:
                row = self.failed_turn(db, session_id, turn_id, attempt)
                if row["model"] != "demo" and body.get("confirm_retry") is not True:
                    raise InputError(409, "请先确认重试可能产生额外费用。")
                if not providers.MODELS[row["model"]].available:
                    raise InputError(400, "此模型缺少 API 密钥。")
                db.execute("UPDATE turns SET state='pending', attempt=attempt+1, error=NULL WHERE id=?", (turn_id,))
                yield {**row, "attempt": attempt + 1}

        return self.with_worker(prepare)

    @staticmethod
    def failed_turn(db, session_id, turn_id, attempt):
        if type(attempt) is not int:
            raise InputError(400, "请求版本无效。")
        row = db.execute("SELECT * FROM turns WHERE session_id=? AND id=?", (session_id, turn_id)).fetchone()
        if row is None:
            raise InputError(404, "找不到这个请求。")
        if row["state"] != "failed" or row["attempt"] != attempt:
            raise InputError(409, "请求状态已更新，请先刷新会话。")
        return dict(row)

    def skip(self, session_id, turn_id, body):
        with self.transaction(write=True) as db:
            self.failed_turn(db, session_id, turn_id, body.get("attempt"))
            db.execute("UPDATE turns SET state='skipped', error=NULL, context='[]' WHERE id=?", (turn_id,))

    def stop(self, session_id, turn_id, body):
        attempt = body.get("attempt")
        if type(attempt) is not int or attempt < 1:
            raise InputError(400, "请求版本无效。")
        with self.transaction(write=True) as db:
            row = db.execute("SELECT state, attempt FROM turns WHERE session_id=? AND id=?", (session_id, turn_id)).fetchone()
            if row is None:
                raise InputError(404, "找不到这个请求。")
            if row["attempt"] != attempt or row["state"] not in ("pending", "stopped"):
                raise InputError(409, "请求状态已更新，请先刷新会话。")
            if row["state"] == "pending":
                db.execute("UPDATE turns SET state='stopped', context='[]' WHERE id=?", (turn_id,))

    def run_turn(self, turn):
        try:
            error, reply = None, None
            try:
                reply = self.call(turn["model"], json.loads(turn["context"]), turn["attempt"],
                                  simulate_interruption=bool(turn["simulate"]))
            except providers.ProviderError as exc:
                error = str(exc)
                reply = exc.partial_reply
            except Exception:
                logging.exception("Provider adapter failed")
                error = "模型请求失败，请稍后重试。"
            result = {key: turn[key] for key in ("id", "session_id", "request_id", "attempt")}
            result.update(reply=reply, error=error)
            receipt = None
            timeout = 0  # Save a contended result before waiting on SQLite's busy handler.
            while True:
                try:
                    with self.transaction(write=True, timeout=timeout) as db:
                        db.execute(FINISH_TURN, result)
                    break
                except sqlite3.OperationalError as exc:
                    # Extended busy codes share the same primary result code.
                    if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) != sqlite3.SQLITE_BUSY:
                        raise
                    if timeout == 0:
                        try:
                            receipt = self.save_result(result)
                        except OSError as write_error:
                            logging.warning("Keeping result in memory after receipt write failed: %s", write_error)
                        timeout = 5
                    # SQLite may return BUSY without waiting for the connection timeout.
                    time.sleep(0.1)
            if receipt is not None:
                discard_receipt(receipt)
        finally:
            self.slots.release()


class WebHandler(BaseHTTPRequestHandler):
    server_version = "Relay/0.1"
    timeout = 15

    def send_bytes(self, status, content_type, payload):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, status, payload):
        self.send_bytes(status, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def local_request(self):
        host = self.headers.get("Host")
        port = self.server.server_port
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            raise InputError(403, "请从本地地址访问 Relay。")
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{host}":
            raise InputError(403, "此请求来自其他站点。")

    def body(self):
        if self.headers.get_content_type() != "application/json":
            raise InputError(415, "此接口接收 JSON。")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 65_536:
                raise ValueError
            value = json.loads(self.rfile.read(size))
        except (ValueError, UnicodeError):
            raise InputError(400, "请求内容无效或过大。") from None
        if not isinstance(value, dict):
            raise InputError(400, "请求必须是 JSON 对象。")
        return value

    def handle_api(self, action):
        try:
            self.local_request()
            action()
        except InputError as exc:
            self.send_json(exc.status, exc.body)
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) != sqlite3.SQLITE_BUSY:
                raise
            self.send_json(503, {"error": "本地数据库正忙，请稍后重试。"})

    def do_GET(self):
        self.handle_api(self.get)

    def get(self):
        handler = self.server.relay
        static = {"/": ("index.html", "text/html"), "/relay.js": ("relay.js", "application/javascript"), "/relay.css": ("relay.css", "text/css")}
        if self.path in static:
            filename, content_type = static[self.path]
            self.send_bytes(200, content_type + "; charset=utf-8", (WEB / filename).read_bytes())
        elif self.path == "/api/models":
            self.send_json(200, {"history_limit": HISTORY_LIMIT, "models": [
                {"id": key, "provider": model.provider, "name": model.name, "available": model.available}
                for key, model in providers.MODELS.items()
            ]})
        elif self.path == "/api/sessions":
            self.send_json(200, handler.sessions())
        elif match := re.fullmatch(r"/api/sessions/([0-9a-f]{32})", self.path):
            self.send_json(200, handler.session(match[1]))
        elif match := re.fullmatch(r"/api/sessions/([0-9a-f]{32})/status", self.path):
            self.send_json(200, handler.latest_turn_status(match[1]))
        else:
            raise InputError(404, "没有找到这个页面。")

    def do_POST(self):
        self.handle_api(self.post)

    def post(self):
        body = self.body()
        handler = self.server.relay
        if self.path == "/api/sessions":
            self.send_json(201, handler.create_session())
        elif match := re.fullmatch(r"/api/sessions/([0-9a-f]{32})/turns", self.path):
            self.send_json(202, {"id": handler.send(match[1], body)})
        elif match := re.fullmatch(r"/api/sessions/([0-9a-f]{32})/turns/([1-9][0-9]{0,17})/(retry|skip|stop)", self.path):
            session_id, turn_id = match[1], int(match[2])
            if match[3] == "retry":
                self.send_json(202, {"id": handler.retry(session_id, turn_id, body)})
            else:
                if match[3] == "stop":
                    handler.stop(session_id, turn_id, body)
                else:
                    handler.skip(session_id, turn_id, body)
                self.send_json(200, {"id": turn_id})
        else:
            raise InputError(404, "没有找到这个接口。")


def server(relay, port):
    http = ThreadingHTTPServer(("127.0.0.1", port), WebHandler)
    http.relay = relay
    return http


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db", type=Path, default=Path.home() / ".relay-harness" / "sessions.sqlite3")
    args = parser.parse_args()
    db = args.db.expanduser().resolve()
    db.parent.mkdir(parents=True, exist_ok=True)
    try:
        with instance_lock(db), server(Relay(db), args.port) as http:
            print(f"Relay: http://127.0.0.1:{http.server_port}/", flush=True)
            http.serve_forever()
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        parser.exit(1, f"Could not start Relay: {exc}\n")


if __name__ == "__main__":
    main()
