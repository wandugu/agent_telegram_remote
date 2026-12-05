"""Local loopback fake Telegram Bot API server for offline tests (stdlib only).

Binds ``127.0.0.1`` on an ephemeral port (port 0 on first start) in a daemon thread,
returns plausible forum-supergroup responses for every Bot API method used by
``tgbridge``, records every call with the bot token stripped (including per-poll
returned ``update_id``s, monotonic start/end times, and dropped requests), and
supports injecting updates, 409 Conflicts, HTTP 5xx errors, 429 rate limits,
connection-drop outage mode (keeping the port bound), and stop/start cycles
on the same port.
"""

from __future__ import annotations

import contextlib
import copy
import json
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

_PATH_RE = re.compile(r"^/bot[^/]+/([A-Za-z][A-Za-z0-9_]*)$")


@dataclass(frozen=True)
class RecordedCall:
    """One Bot API call recorded by :class:`FakeTelegramServer` (token stripped)."""

    method: str
    params: dict[str, Any]
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    timestamp: float = 0.0
    started_at: float = 0.0
    completed_at: float | None = None
    returned_update_ids: tuple[int, ...] = ()
    dropped: bool = False


@dataclass(frozen=True)
class _InjectedFault:
    status: int
    payload: dict[str, Any] | str
    is_json: bool = True


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Parse multipart/form-data with stdlib ``email`` (Python 3.11+ compatible)."""

    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
    message = BytesParser(policy=email_policy).parsebytes(header + body)
    params: dict[str, Any] = {}
    files: dict[str, dict[str, Any]] = {}
    if not message.is_multipart():
        return params, files
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = part.get_filename()
        raw = part.get_payload(decode=True) or b""
        if filename is not None:
            files[name] = {
                "filename": filename,
                "content_type": part.get_content_type(),
                "size": len(raw),
            }
        else:
            params[name] = raw.decode("utf-8", errors="replace")
    return params, files


def _parse_body(content_type: str, raw_body: bytes, query: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype == "application/json":
        if not raw_body:
            return {}, {}
        try:
            data = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}, {}
        return (data if isinstance(data, dict) else {}), {}
    if ctype == "multipart/form-data":
        return _parse_multipart(content_type, raw_body)
    if ctype == "application/x-www-form-urlencoded":
        parsed = parse_qs(raw_body.decode("utf-8", errors="replace"), keep_blank_values=True)
        return {key: values[-1] if len(values) == 1 else values for key, values in parsed.items()}, {}
    if query:
        parsed = parse_qs(query, keep_blank_values=True)
        return {key: values[-1] if len(values) == 1 else values for key, values in parsed.items()}, {}
    return {}, {}


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    fake: FakeTelegramServer

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Clients killed mid-poll reset connections; never spam stderr during tests.
        pass


class _Handler(BaseHTTPRequestHandler):
    server: _HTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def _send_raw(self, status: int, body: bytes, content_type: str) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_raw(status, raw, "application/json; charset=utf-8")

    def _handle(self) -> None:
        with self.server.fake._track_request():
            parts = urlsplit(self.path)
            match = _PATH_RE.fullmatch(parts.path)
            if match is None:
                if self.server.fake.dropping_connections:
                    self.close_connection = True
                    return
                self._send_json(404, {"ok": False, "error_code": 404, "description": "Not Found"})
                return
            method = match.group(1)
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            raw_body = self.rfile.read(length) if length > 0 else b""
            params, files = _parse_body(self.headers.get("Content-Type") or "", raw_body, parts.query)
            dispatched = self.server.fake._dispatch(method, params, files)
            if dispatched is None:
                # Outage mode: close connection without writing any HTTP response (exercises TransportError).
                self.close_connection = True
                return
            status, payload, is_json = dispatched
            if is_json and isinstance(payload, dict):
                self._send_json(status, payload)
            else:
                raw = str(payload).encode("utf-8")
                self._send_raw(status, raw, "text/plain; charset=utf-8")

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def do_GET(self) -> None:  # noqa: N802
        self._handle()


class FakeTelegramServer:
    """In-process loopback fake Telegram Bot API server.

    State (recorded calls, queued updates, injected faults, and bound port) is
    preserved across ``stop()`` and ``start()`` so tests can simulate Telegram
    outages and recoveries on the exact same port.
    """

    def __init__(
        self,
        *,
        port: int = 0,
        bot_id: int = 900001,
        bot_username: str = "fake_test_bot",
        bot_first_name: str = "FakeTestBot",
        chat_id: int = -1001234567890,
        chat_title: str = "Fake Forum Group",
        owner_id: int = 42001,
        owner_username: str = "test_owner",
        member_count: int = 2,
        webhook_url: str = "",
        poll_wait_s: float = 0.25,
    ) -> None:
        self._port = int(port)
        self.bot_id = bot_id
        self.bot_username = bot_username
        self.bot_first_name = bot_first_name
        self.chat_id = chat_id
        self.chat_title = chat_title
        self.owner_id = owner_id
        self.owner_username = owner_username
        self.member_count = member_count
        self.webhook_url = webhook_url
        self.poll_wait_s = max(0.0, float(poll_wait_s))

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._call_cond = threading.Condition(self._lock)
        self._in_flight_cond = threading.Condition(self._lock)

        self._calls: list[RecordedCall] = []
        self._updates: list[tuple[dict[str, Any], bool]] = []  # (update, force_once)
        self._next_update_id = 1
        self._next_message_id = 1000
        self._next_thread_id = 500
        self._faults: dict[str | None, deque[_InjectedFault]] = {}

        self._server: _HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._in_flight = 0
        self._drop_connections = False

    # -- lifecycle --------------------------------------------------------------------

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        if self._port <= 0:
            raise RuntimeError("FakeTelegramServer has no bound port yet; call start() first")
        return f"http://127.0.0.1:{self._port}"

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def dropping_connections(self) -> bool:
        with self._lock:
            return self._drop_connections

    @contextlib.contextmanager
    def _track_request(self) -> Iterator[None]:
        with self._lock:
            self._in_flight += 1
        try:
            yield
        finally:
            with self._lock:
                self._in_flight -= 1
                if self._in_flight == 0:
                    self._in_flight_cond.notify_all()

    def set_drop_connections(self, enabled: bool) -> None:
        """Keep listening on the bound port, but drop every request without a response when enabled."""

        with self._lock:
            self._drop_connections = bool(enabled)
            self._cond.notify_all()

    def start(self) -> FakeTelegramServer:
        with self._lock:
            if self._running:
                return self
        last_error: OSError | None = None
        server: _HTTPServer | None = None
        for _ in range(25):
            try:
                server = _HTTPServer(("127.0.0.1", self._port), _Handler)
                break
            except OSError as exc:
                last_error = exc
                if self._port == 0:
                    raise
                time.sleep(0.04)
        if server is None:
            assert last_error is not None
            raise last_error
        server.fake = self
        bound_port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                                  name=f"fake-tg-{bound_port}", daemon=True)
        with self._lock:
            self._port = bound_port
            self._server = server
            self._thread = thread
            self._running = True
            self._cond.notify_all()
        thread.start()
        return self

    def stop(self) -> None:
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self._running = False
            self._cond.notify_all()
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5.0)
        deadline = time.monotonic() + 5.0
        with self._lock:
            while self._in_flight > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._in_flight_cond.wait(min(remaining, 0.2))

    def __enter__(self) -> FakeTelegramServer:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    # -- injection API ----------------------------------------------------------------

    def queue_update(self, update: dict[str, Any], *, force_once: bool = False) -> int:
        """Append a Telegram update; auto-assigns ``update_id`` when omitted."""

        item = copy.deepcopy(update)
        with self._lock:
            if "update_id" not in item or item["update_id"] is None:
                item["update_id"] = self._next_update_id
                self._next_update_id += 1
            else:
                uid = int(item["update_id"])
                item["update_id"] = uid
                if uid >= self._next_update_id:
                    self._next_update_id = uid + 1
            self._updates.append((item, bool(force_once)))
            self._cond.notify_all()
            return int(item["update_id"])

    def queue_message(
        self,
        text: str,
        *,
        update_id: int | None = None,
        message_id: int | None = None,
        user_id: int | None = None,
        chat_id: int | None = None,
        thread_id: int | None = None,
        date: int | None = None,
        force_once: bool = False,
    ) -> tuple[int, int]:
        """Build and queue a forum-supergroup text message; returns ``(update_id, message_id)``."""

        with self._lock:
            if message_id is None:
                self._next_message_id += 1
                msg_id = self._next_message_id
            else:
                msg_id = int(message_id)
                if msg_id >= self._next_message_id:
                    self._next_message_id = msg_id
        uid = self.owner_id if user_id is None else user_id
        cid = self.chat_id if chat_id is None else chat_id
        msg: dict[str, Any] = {
            "message_id": msg_id,
            "from": {
                "id": uid,
                "is_bot": False,
                "first_name": "Owner",
                "username": self.owner_username,
            },
            "chat": self._chat_dict(cid),
            "date": int(time.time()) if date is None else int(date),
            "text": text,
        }
        if thread_id is not None:
            msg["message_thread_id"] = thread_id
            msg["is_topic_message"] = True
        assigned_uid = self.queue_update({"update_id": update_id, "message": msg}, force_once=force_once)
        return assigned_uid, msg_id

    def inject_conflict(
        self,
        count: int = 1,
        *,
        description: str = "Conflict: terminated by other getUpdates request; make sure that only one bot instance is running",
    ) -> None:
        """Return HTTP 409 Conflict for the next ``count`` ``getUpdates`` calls."""

        payload = {"ok": False, "error_code": 409, "description": description}
        with self._lock:
            bucket = self._faults.setdefault("getUpdates", deque())
            for _ in range(max(0, int(count))):
                bucket.append(_InjectedFault(409, payload, is_json=True))
            self._cond.notify_all()

    def inject_http_error(
        self,
        status: int = 500,
        *,
        method: str | None = None,
        count: int = 1,
        description: str | None = None,
        json_body: bool = True,
    ) -> None:
        """Return HTTP ``status`` (e.g. 500/502/503) for the next ``count`` calls."""

        desc = description or f"HTTP {status} injected error"
        payload: dict[str, Any] | str = (
            {"ok": False, "error_code": status, "description": desc} if json_body else desc
        )
        with self._lock:
            bucket = self._faults.setdefault(method, deque())
            for _ in range(max(0, int(count))):
                bucket.append(_InjectedFault(int(status), payload, is_json=json_body))
            self._cond.notify_all()

    def inject_rate_limit(
        self,
        retry_after: float = 1.0,
        *,
        method: str | None = None,
        count: int = 1,
    ) -> None:
        """Return HTTP 429 with ``parameters.retry_after`` for the next ``count`` calls."""

        payload = {
            "ok": False,
            "error_code": 429,
            "description": f"Too Many Requests: retry after {retry_after}",
            "parameters": {"retry_after": retry_after},
        }
        with self._lock:
            bucket = self._faults.setdefault(method, deque())
            for _ in range(max(0, int(count))):
                bucket.append(_InjectedFault(429, payload, is_json=True))
            self._cond.notify_all()

    def clear_faults(self) -> None:
        with self._lock:
            self._faults.clear()
            self._cond.notify_all()

    # -- inspection helpers -----------------------------------------------------------

    @property
    def calls(self) -> list[RecordedCall]:
        with self._lock:
            return list(self._calls)

    def calls_for(self, method: str) -> list[RecordedCall]:
        with self._lock:
            return [call for call in self._calls if call.method == method]

    def dropped_calls(self, method: str | None = None) -> list[RecordedCall]:
        with self._lock:
            return [
                call for call in self._calls
                if call.dropped and (method is None or call.method == method)
            ]

    def sent_messages(self) -> list[RecordedCall]:
        return self.calls_for("sendMessage")

    def wait_for_call(
        self,
        method: str,
        *,
        count: int = 1,
        predicate: Callable[[RecordedCall], bool] | None = None,
        timeout: float = 15.0,
    ) -> list[RecordedCall]:
        """Block until at least ``count`` matching calls to ``method`` have been recorded."""

        deadline = time.monotonic() + timeout
        with self._call_cond:
            while True:
                matched = [
                    call for call in self._calls
                    if call.method == method and (predicate is None or predicate(call))
                ]
                if len(matched) >= count:
                    return matched
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out waiting for {count} {method} call(s); saw {len(matched)} matching "
                        f"out of {len([c for c in self._calls if c.method == method])} total {method} call(s)"
                    )
                self._call_cond.wait(min(remaining, 0.2))

    # -- Bot API method dispatch ------------------------------------------------------

    def _bot_user(self) -> dict[str, Any]:
        return {
            "id": self.bot_id,
            "is_bot": True,
            "first_name": self.bot_first_name,
            "username": self.bot_username,
            "can_join_groups": True,
            "can_read_all_group_messages": True,
            "supports_inline_queries": False,
        }

    def _chat_dict(self, chat_id: int | None = None) -> dict[str, Any]:
        return {
            "id": self.chat_id if chat_id is None else int(chat_id),
            "title": self.chat_title,
            "type": "supergroup",
            "is_forum": True,
        }

    def _bot_member(self) -> dict[str, Any]:
        return {
            "status": "administrator",
            "user": self._bot_user(),
            "can_be_edited": False,
            "is_anonymous": False,
            "can_manage_chat": True,
            "can_delete_messages": True,
            "can_manage_video_chats": False,
            "can_restrict_members": False,
            "can_promote_members": False,
            "can_change_info": True,
            "can_invite_users": False,
            "can_post_stories": False,
            "can_edit_stories": False,
            "can_delete_stories": False,
            "can_pin_messages": True,
            "can_manage_topics": True,
        }

    def _owner_member(self) -> dict[str, Any]:
        return {
            "status": "creator",
            "user": {
                "id": self.owner_id,
                "is_bot": False,
                "first_name": "Owner",
                "username": self.owner_username,
            },
            "is_anonymous": False,
        }

    def _pop_fault_locked(self, method: str) -> _InjectedFault | None:
        for key in (method, None):
            bucket = self._faults.get(key)
            if bucket:
                return bucket.popleft()
        return None

    def _next_msg_id_locked(self) -> int:
        self._next_message_id += 1
        return self._next_message_id

    def _next_thread_id_locked(self) -> int:
        self._next_thread_id += 1
        return self._next_thread_id

    def _dispatch(
        self,
        method: str,
        params: dict[str, Any],
        files: dict[str, dict[str, Any]],
    ) -> tuple[int, dict[str, Any] | str, bool] | None:
        now_wall = time.time()
        now_mono = time.perf_counter()
        with self._lock:
            if self._drop_connections:
                recorded = RecordedCall(
                    method=method,
                    params=copy.deepcopy(params),
                    files=copy.deepcopy(files),
                    timestamp=now_wall,
                    started_at=now_mono,
                    completed_at=now_mono,
                    dropped=True,
                )
                self._calls.append(recorded)
                self._call_cond.notify_all()
                return None

            recorded = RecordedCall(
                method=method,
                params=copy.deepcopy(params),
                files=copy.deepcopy(files),
                timestamp=now_wall,
                started_at=now_mono,
            )
            call_index = len(self._calls)
            self._calls.append(recorded)
            self._call_cond.notify_all()
            fault = self._pop_fault_locked(method)
            if fault is not None:
                self._calls[call_index] = replace(recorded, completed_at=time.perf_counter())
                self._call_cond.notify_all()
                return fault.status, copy.deepcopy(fault.payload), fault.is_json

        if method == "getUpdates":
            response = self._handle_get_updates(params)
            if response is None:
                with self._lock:
                    self._calls[call_index] = replace(
                        self._calls[call_index],
                        completed_at=time.perf_counter(),
                        dropped=True,
                    )
                    self._call_cond.notify_all()
                return None
            status, payload, is_json = response
            returned_ids: tuple[int, ...] = ()
            if (
                status == 200
                and isinstance(payload, dict)
                and payload.get("ok") is True
                and isinstance(payload.get("result"), list)
            ):
                returned_ids = tuple(
                    int(item["update_id"])
                    for item in payload["result"]
                    if isinstance(item, dict) and isinstance(item.get("update_id"), int)
                )
            with self._lock:
                self._calls[call_index] = replace(
                    self._calls[call_index],
                    completed_at=time.perf_counter(),
                    returned_update_ids=returned_ids,
                )
                self._call_cond.notify_all()
            return status, payload, is_json

        with self._lock:
            result = self._handle_sync_method_locked(method, params, files)
            self._calls[call_index] = replace(self._calls[call_index], completed_at=time.perf_counter())
            self._call_cond.notify_all()
            if result is _UNKNOWN_METHOD:
                return (
                    404,
                    {"ok": False, "error_code": 404, "description": f"Not Found: unknown method {method}"},
                    True,
                )
            return 200, {"ok": True, "result": result}, True

    def _handle_get_updates(self, params: dict[str, Any]) -> tuple[int, dict[str, Any] | str, bool] | None:
        raw_offset = params.get("offset")
        offset: int | None
        try:
            offset = int(raw_offset) if raw_offset is not None else None
        except (TypeError, ValueError):
            offset = None
        raw_timeout = params.get("timeout", 0)
        try:
            req_timeout = max(0.0, float(raw_timeout))
        except (TypeError, ValueError):
            req_timeout = 0.0
        wait_limit = min(req_timeout, self.poll_wait_s)
        deadline = time.monotonic() + wait_limit

        with self._cond:
            while True:
                if self._drop_connections:
                    return None
                if not self._running:
                    return 200, {"ok": True, "result": []}, True
                if offset is not None:
                    if offset < 0:
                        normal = [(u, f) for u, f in self._updates if not f]
                        forced = [(u, f) for u, f in self._updates if f]
                        self._updates = forced + normal[offset:]
                    else:
                        self._updates = [
                            (u, f) for u, f in self._updates
                            if f or int(u["update_id"]) >= offset
                        ]
                if self._updates:
                    batch = [copy.deepcopy(u) for u, _ in self._updates]
                    self._updates = [(u, False) for u, _ in self._updates]
                    return 200, {"ok": True, "result": batch}, True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return 200, {"ok": True, "result": []}, True
                self._cond.wait(remaining)
                if self._drop_connections:
                    return None
                if not self._running:
                    return 200, {"ok": True, "result": []}, True
                fault = self._pop_fault_locked("getUpdates")
                if fault is not None:
                    return fault.status, copy.deepcopy(fault.payload), fault.is_json

    def _handle_sync_method_locked(
        self,
        method: str,
        params: dict[str, Any],
        files: dict[str, dict[str, Any]],
    ) -> Any:
        if method == "getMe":
            return self._bot_user()
        if method == "getChat":
            chat_id = params.get("chat_id", self.chat_id)
            return self._chat_dict(int(chat_id))
        if method == "getChatMember":
            user_id = params.get("user_id")
            if user_id is not None and int(user_id) == self.owner_id:
                return self._owner_member()
            return self._bot_member()
        if method == "getChatAdministrators":
            return [self._owner_member(), self._bot_member()]
        if method == "getChatMemberCount":
            return self.member_count
        if method == "getWebhookInfo":
            return {
                "url": self.webhook_url,
                "has_custom_certificate": False,
                "pending_update_count": len(self._updates),
            }
        if method == "deleteWebhook":
            self.webhook_url = ""
            return True
        if method == "sendMessage":
            msg_id = self._next_msg_id_locked()
            chat_id = int(params.get("chat_id", self.chat_id))
            result: dict[str, Any] = {
                "message_id": msg_id,
                "from": self._bot_user(),
                "chat": self._chat_dict(chat_id),
                "date": int(time.time()),
                "text": str(params.get("text") or ""),
            }
            if params.get("message_thread_id") is not None:
                result["message_thread_id"] = int(params["message_thread_id"])
                result["is_topic_message"] = True
            return result
        if method == "editMessageText":
            chat_id = int(params.get("chat_id", self.chat_id))
            return {
                "message_id": int(params.get("message_id", 1)),
                "from": self._bot_user(),
                "chat": self._chat_dict(chat_id),
                "date": int(time.time()),
                "edit_date": int(time.time()),
                "text": str(params.get("text") or ""),
            }
        if method == "editMessageReplyMarkup":
            chat_id = int(params.get("chat_id", self.chat_id))
            return {
                "message_id": int(params.get("message_id", 1)),
                "from": self._bot_user(),
                "chat": self._chat_dict(chat_id),
                "date": int(time.time()),
            }
        if method == "deleteMessage":
            return True
        if method == "answerCallbackQuery":
            return True
        if method == "createForumTopic":
            thread_id = self._next_thread_id_locked()
            return {
                "message_thread_id": thread_id,
                "name": str(params.get("name") or ""),
                "icon_color": 7322096,
            }
        if method in ("editForumTopic", "closeForumTopic", "reopenForumTopic", "setMyCommands", "leaveChat"):
            return True
        if method == "sendDocument":
            msg_id = self._next_msg_id_locked()
            chat_id = int(params.get("chat_id", self.chat_id))
            doc_info = files.get("document") or {}
            return {
                "message_id": msg_id,
                "from": self._bot_user(),
                "chat": self._chat_dict(chat_id),
                "date": int(time.time()),
                "document": {
                    "file_id": f"fake_doc_{msg_id}",
                    "file_name": doc_info.get("filename") or "document",
                    "file_size": doc_info.get("size", 0),
                },
            }
        if method == "sendPhoto":
            msg_id = self._next_msg_id_locked()
            chat_id = int(params.get("chat_id", self.chat_id))
            photo_info = files.get("photo") or {}
            return {
                "message_id": msg_id,
                "from": self._bot_user(),
                "chat": self._chat_dict(chat_id),
                "date": int(time.time()),
                "photo": [
                    {
                        "file_id": f"fake_photo_{msg_id}",
                        "width": 1,
                        "height": 1,
                        "file_size": photo_info.get("size", 0),
                    }
                ],
            }
        return _UNKNOWN_METHOD


_UNKNOWN_METHOD = object()
