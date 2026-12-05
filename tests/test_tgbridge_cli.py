from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest

from agent_telegram.tgbridge import cli, redact, telegram_api
from agent_telegram.tgbridge import config as config_module
from agent_telegram.tgbridge.bridge import OWNER_LOCK
from agent_telegram.tgbridge.config import Config
from agent_telegram.tgbridge.state import BridgeState
from agent_telegram.tgbridge.telegram_api import TelegramError

TOKEN = "123456789:" + "AbC-d_" * 6
MARKER = "（群已安全锁定，只发标题）"


class FakeAPI:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.media: list[dict[str, Any]] = []   # uploads that went through
        self.calls: list[tuple[str, str]] = []  # (method, text or file name) in order, failed ones too
        self.errors: dict[tuple[str, str], Exception] = {}   # (method, file name) -> raised error
        self.members: int | Exception = 2      # the owner and one bot: fine (expected 1 + 2)

    def member_count(self, chat_id: int) -> int:
        if isinstance(self.members, Exception):
            raise self.members
        return self.members

    def send_message(self, chat_id: int, text: str, **kwargs: Any) -> dict:
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        self.calls.append(("sendMessage", text))
        return {"message_id": 1}

    def _upload(self, method: str, chat_id: int, filename: str, data: bytes, **kwargs: Any) -> dict:
        self.calls.append((method, filename))
        if (method, filename) in self.errors:
            raise self.errors[method, filename]
        self.media.append({"method": method, "chat_id": chat_id, "filename": filename, "data": data, **kwargs})
        return {"message_id": 2}

    def send_photo(self, chat_id: int, filename: str, data: bytes, **kwargs: Any) -> dict:
        return self._upload("sendPhoto", chat_id, filename, data, **kwargs)

    def send_document(self, chat_id: int, filename: str, data: bytes, **kwargs: Any) -> dict:
        return self._upload("sendDocument", chat_id, filename, data, **kwargs)


@pytest.fixture
def bound(monkeypatch: pytest.MonkeyPatch) -> FakeAPI:
    cfg = Config(chat_id=-1001, allowed_user_ids=[42])
    api = FakeAPI()
    monkeypatch.setattr(Config, "load", classmethod(lambda cls, *a, **k: cfg))
    monkeypatch.setattr(config_module, "load_bot_token", lambda: TOKEN)
    monkeypatch.setattr(redact, "load_local_secrets", lambda *a, **k: [])  # never read ~/.codex
    monkeypatch.setattr(cli, "_api", lambda cfg, token: api)
    return api


def write(tmp_path: Path, text: str) -> str:
    path = tmp_path / "msg.txt"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_notify_sends_the_file_as_plain_text(bound: FakeAPI, tmp_path: Path) -> None:
    assert cli.main(["notify", "--file", write(tmp_path, "🎨 设计有更新\n改动 <3>\n"), "--silent"]) == 0
    assert bound.sent == [{"chat_id": -1001, "text": "🎨 设计有更新\n改动 <3>", "silent": True,
                           "parse_mode": None}]


def test_notify_reads_stdin(bound: FakeAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("hello\n"))
    assert cli.main(["notify"]) == 0
    assert bound.sent[0]["text"] == "hello" and bound.sent[0]["silent"] is False


def test_notify_redacts_the_bot_token(bound: FakeAPI, tmp_path: Path) -> None:
    assert cli.main(["notify", "--file", write(tmp_path, f"title\nlog says {TOKEN}")]) == 0
    assert TOKEN not in bound.sent[0]["text"] and bound.sent[0]["text"].startswith("title\nlog says ")


def test_notify_refuses_empty_text_and_unbound_bridge(bound: FakeAPI, tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    assert cli.main(["notify", "--file", write(tmp_path, "  \n")]) == 2
    assert cli.main(["notify", "--file", str(tmp_path / "missing.txt")]) == 2
    monkeypatch.setattr(config_module, "load_bot_token", lambda: None)
    assert cli.main(["notify", "--file", write(tmp_path, "x")]) == 2
    assert bound.sent == []


def test_notify_sends_a_short_title_under_a_security_lock(bound: FakeAPI, tmp_path: Path) -> None:
    first = "⚠️ export failed: " + "https://example.com/design/K " * 20
    BridgeState().set_locked(True, "群成员数 3 超过预期 2")
    assert cli.main(["notify", "--file", write(tmp_path, first + "\ndetails that may be private")]) == 5
    title, marker = bound.sent[-1]["text"].split("\n")
    assert marker == MARKER and len(title) <= 128 and title.startswith("⚠️ export failed: https://")
    assert "private" not in bound.sent[-1]["text"]
    BridgeState().set_locked(True, OWNER_LOCK)   # the owner's own /lock blocks writes only
    assert cli.main(["notify", "--file", write(tmp_path, "title\ndetails")]) == 0
    assert bound.sent[-1]["text"] == "title\ndetails"


@pytest.mark.parametrize("first", ["⚠️ export failed: " + TOKEN,
                                   "⚠️ export failed: " + "x" * 90 + " " + TOKEN])
def test_the_locked_title_is_redacted_before_it_is_cut(bound: FakeAPI, tmp_path: Path, first: str) -> None:
    BridgeState().set_locked(True, "群成员数 3 超过预期 2")
    assert cli.main(["notify", "--file", write(tmp_path, first + "\ndetails")]) == 5
    text = bound.sent[-1]["text"]
    assert not any(TOKEN[:n] in text for n in range(10, len(TOKEN) + 1))   # no prefix left at the cut


def test_notify_fails_closed_on_a_damaged_state_without_touching_it(bound: FakeAPI, tmp_path: Path) -> None:
    state = config_module.tg_dir() / "state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_bytes(b"\x00" * 64)
    assert cli.main(["notify", "--file", write(tmp_path, "title\ndetails")]) == 5
    assert bound.sent[-1]["text"] == "title\n" + MARKER
    assert state.read_bytes() == b"\x00" * 64
    assert [p.name for p in state.parent.iterdir()] == ["state.json"]


@pytest.mark.parametrize("members", [4, TelegramError("network")])
def test_extra_members_or_an_unknown_count_mean_titles_only(bound: FakeAPI, tmp_path: Path,
                                                             members: int | Exception) -> None:
    bound.members = members      # this machine's bridge has not locked (yet): check anyway
    assert cli.main(["notify", "--file", write(tmp_path, "title\ndetails")]) == 5
    assert bound.sent[-1]["text"] == "title\n" + MARKER


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def image(tmp_path: Path, name: str, size: int = 0) -> str:
    path = tmp_path / name
    path.write_bytes(PNG + bytes([len(name)]) * size)
    return str(path)


def test_notify_sends_photos_in_order_after_the_text(bound: FakeAPI, tmp_path: Path,
                                                     capsys: pytest.CaptureFixture[str]) -> None:
    first, second = image(tmp_path, "home.png"), image(tmp_path, "设置页.jpg", 3)
    args = ["notify", "--file", write(tmp_path, "🎨 设计有更新\n改动 3 处"), "--photo", first, "--photo", second]

    assert cli.main(args) == 0

    assert bound.calls == [("sendMessage", "🎨 设计有更新\n改动 3 处"), ("sendPhoto", "home.png"),
                           ("sendPhoto", "设置页.jpg")]
    assert [item["data"] for item in bound.media] == [Path(first).read_bytes(), Path(second).read_bytes()]
    assert [item["caption"] for item in bound.media] == ["🎨 设计有更新\nhome.png", "🎨 设计有更新\n设置页.jpg"]
    assert all(item["chat_id"] == -1001 and item["parse_mode"] is None and item["silent"] is True
               for item in bound.media)
    out = capsys.readouterr().out
    # A caller may time out during the uploads: this line says the text went out.
    assert out.index(cli.NOTIFY_TEXT_SENT) < out.index("图片 2/2 张")


@pytest.mark.parametrize("lock", ["state", "members"])
def test_notify_sends_no_photos_when_only_a_title_may_go_out(bound: FakeAPI, tmp_path: Path, lock: str,
                                                             capsys: pytest.CaptureFixture[str]) -> None:
    if lock == "state":
        BridgeState().set_locked(True, "群成员数 3 超过预期 2")
    else:
        bound.members = 4
    photo = image(tmp_path, "home.png")

    assert cli.main(["notify", "--file", write(tmp_path, "title\ndetails"), "--photo", photo]) == 5

    assert bound.calls == [("sendMessage", "title\n" + MARKER)] and bound.media == []
    assert "1 张图片没有发送" in capsys.readouterr().out


def test_notify_sends_no_photos_when_the_text_fails(bound: FakeAPI, tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(chat_id: int, text: str, **kwargs: Any) -> dict:
        raise TelegramError("network")

    monkeypatch.setattr(bound, "send_message", refuse)
    assert cli.main(["notify", "--file", write(tmp_path, "title"), "--photo", image(tmp_path, "a.png")]) == 1
    assert bound.calls == []


def test_large_images_go_as_documents_and_huge_ones_are_skipped(bound: FakeAPI, tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch,
                                                                capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(telegram_api, "PHOTO_MAX_BYTES", len(PNG) + 10)
    monkeypatch.setattr(telegram_api, "DOCUMENT_MAX_BYTES", len(PNG) + 100)
    small, large, huge = image(tmp_path, "s.png", 10), image(tmp_path, "l.png", 11), image(tmp_path, "h.png", 101)

    assert cli.main(["notify", "--file", write(tmp_path, "title"), "--photo", small, "--photo", large,
                     "--photo", huge]) == 0

    assert bound.calls[1:] == [("sendPhoto", "s.png"), ("sendDocument", "l.png")]
    assert bound.media[1]["data"] == Path(large).read_bytes() and bound.media[1]["caption"] == "title\nl.png"
    out = capsys.readouterr().out
    assert f"跳过图片 {huge}" in out and "50 MB" in out
    assert "图片 2/3 张（1 张按文件发送），1 张没有发出去" in out


def test_images_telegram_refuses_as_photos_go_as_documents(bound: FakeAPI, tmp_path: Path,
                                                           capsys: pytest.CaptureFixture[str]) -> None:
    bound.errors[("sendPhoto", "long.png")] = TelegramError("Bad Request: PHOTO_INVALID_DIMENSIONS", code=400)
    bound.errors[("sendPhoto", "down.png")] = TelegramError("网络错误（ConnectError）")
    paths = [image(tmp_path, name) for name in ("long.png", "down.png", "ok.png")]

    assert cli.main(["notify", "--file", write(tmp_path, "title"), *sum((["--photo", p] for p in paths), [])]) == 0

    assert bound.calls[1:] == [("sendPhoto", "long.png"), ("sendDocument", "long.png"), ("sendPhoto", "down.png"),
                               ("sendPhoto", "ok.png")]      # a network error is not retried as a document
    assert [(item["method"], item["filename"]) for item in bound.media] == [("sendDocument", "long.png"),
                                                                          ("sendPhoto", "ok.png")]
    out = capsys.readouterr().out
    assert "PHOTO_INVALID_DIMENSIONS" in out and f"图片 {paths[1]} 没有发出去" in out
    assert "图片 2/3 张（1 张按文件发送），1 张没有发出去" in out


def test_missing_unreadable_or_empty_images_are_skipped(bound: FakeAPI, tmp_path: Path,
                                                        capsys: pytest.CaptureFixture[str]) -> None:
    missing, empty = str(tmp_path / "missing.png"), tmp_path / "empty.png"
    empty.write_bytes(b"")
    folder = tmp_path / "folder.png"
    folder.mkdir()
    photo = image(tmp_path, "ok.png")

    args = ["notify", "--file", write(tmp_path, "title")]
    for path in (missing, str(empty), str(folder), photo):
        args += ["--photo", path]
    assert cli.main(args) == 0

    assert bound.calls == [("sendMessage", "title"), ("sendPhoto", "ok.png")]
    out = capsys.readouterr().out
    assert f"跳过图片 {missing}" in out and f"跳过图片 {empty}：文件是空的" in out and f"跳过图片 {folder}" in out
    assert "图片 1/4 张，3 张没有发出去" in out


def test_photo_captions_are_redacted_and_short(bound: FakeAPI, tmp_path: Path) -> None:
    key = "sk-" + "Q7" * 12
    first = "⚠️ export failed: " + "x" * 300 + " " + TOKEN
    photo = image(tmp_path, f"shot-{key}.png")

    assert cli.main(["notify", "--file", write(tmp_path, f"{TOKEN} {first}\nmore"), "--photo", photo]) == 0

    caption, name = bound.media[0]["caption"], bound.media[0]["filename"]
    assert not any(TOKEN[:n] in caption for n in range(10, len(TOKEN) + 1))
    assert key not in caption and key not in name and redact.MARK in name
    head, tail = caption.split("\n")
    assert head.startswith(redact.MARK + " ⚠️ export failed: xxx") and head.endswith("…")
    assert len(head) <= cli.NOTIFY_CAPTION_MAX and tail == name


def test_notify_refuses_more_than_ten_photos(bound: FakeAPI, tmp_path: Path) -> None:
    photos = [image(tmp_path, f"p{index}.png") for index in range(11)]
    args = ["notify", "--file", write(tmp_path, "title"), *sum((["--photo", p] for p in photos), [])]
    assert cli.main(args) == 2
    assert bound.calls == []
    assert cli.main(args[:-2]) == 0
    assert len(bound.media) == 10


def test_status_hides_proxy_credentials(monkeypatch, capsys) -> None:
    proxy = "http://user:secret@127.0.0.1:7897"
    monkeypatch.setattr(config_module, "resolve_proxy", lambda _cfg: proxy)
    monkeypatch.setattr(cli, "running_status", lambda _cfg: {"service": "tgbridge", "proxy": proxy})
    assert cli.main(["status"]) == 0
    display = capsys.readouterr().out
    assert display.count("http://127.0.0.1:7897") == 2
    assert "user:secret" not in display and "secret@" not in display


def test_status_shows_only_the_log_of_the_current_run() -> None:
    from datetime import datetime

    started = datetime(2026, 10, 2, 12, 29, 7).timestamp()
    lines = [
        "2026-10-02 09:13:17 WARNING getUpdates 失败：旧的网络错误",
        "2026-10-02 12:18:57 INFO 桥已启动：上一次",
        "2026-10-02 12:29:07 INFO tgbridge 启动（pid 27328）",
        "2026-10-02 12:29:09 ERROR 出错了：",
        "Traceback (most recent call last):",
        "2026-10-02 12:30:00 INFO 后来的一行",
    ]
    assert cli.lines_since(lines, started) == lines[2:]
    assert cli.lines_since(lines, started + 3600) == []


@pytest.mark.skip(reason='Old agent_telegram cutover guard is excluded from agent_telegram; its migration gate is a later step.')
def test_run_and_hooks_install_refuse_after_cutover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip("agent_telegram.cutover")  # the standalone bridge build has no cutover guard
    state = tmp_path / "migration-state.json"
    state.write_text('{"phase": "ACTIVE"}', encoding="utf-8")
    monkeypatch.setenv("AGENT_TG_SUPERSEDED_STATE", str(state))
    monkeypatch.setattr(cli, "cmd_run", lambda _args: pytest.fail("bridge ran after cutover"))
    calls: list[str] = []
    monkeypatch.setattr(cli, "cmd_hooks", lambda args: calls.append(args.hooks_action) or 0)
    for argv in (["run"], ["hooks", "install"], ["hooks", "install", "--force"]):
        with pytest.raises(SystemExit) as exit_info:
            cli.main(argv)
        assert exit_info.value.code == 3
        assert "phase=ACTIVE" in capsys.readouterr().err
    assert calls == []
    assert cli.main(["hooks", "remove"]) == 0
    assert cli.main(["hooks", "status"]) == 0
    assert calls == ["remove", "status"]


def _make_fake_pythonw(folder: Path) -> Path:
    exe = folder / "Scripts" / "pythonw.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"")
    return exe


def test_hooks_install_if_present_both_ways_and_running_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import os
    from agent_telegram.tgbridge import hooks_install

    home = tmp_path / "claude-home"
    home.mkdir(exist_ok=True)
    new_py = _make_fake_pythonw(tmp_path / "new-venv")
    new_python = new_py.with_name("python.exe")
    new_python.write_bytes(b"")
    old_py = _make_fake_pythonw(tmp_path / "old-venv")
    cfg = Config(hook_port=8767)
    monkeypatch.setattr(Config, "load", classmethod(lambda cls, *a, **k: cfg))
    monkeypatch.setattr(cli, "claude_home", lambda: home)
    monkeypatch.setattr(cli.sys, "executable", str(new_python))
    monkeypatch.setattr(hooks_install, "default_pythonw", lambda: new_py)
    monkeypatch.setattr(config_module, "hook_token", lambda *a, **k: "hook-tok-1234567890abcdef1234567890")

    # Bridge not running: refuses even with --if-present unless --force is passed.
    monkeypatch.setattr(cli, "running_status", lambda _cfg, timeout=3.0: None)
    assert cli.main(["hooks", "install", "--if-present"]) == 2
    assert not (home / "settings.json").exists()

    # With --force and no hooks present: exits 0 without installing anything.
    assert cli.main(["hooks", "install", "--if-present", "--force"]) == 0
    assert not (home / "settings.json").exists()
    assert capsys.readouterr().out.strip()

    # Bridge running with matching python_dir and no hooks present: prints nothing changed and exits 0.
    monkeypatch.setattr(
        cli,
        "running_status",
        lambda _cfg, timeout=3.0: {"service": "tgbridge", "python_dir": str(new_py.parent)},
    )
    assert cli.main(["hooks", "install", "--if-present"]) == 0
    assert not (home / "settings.json").exists()
    assert capsys.readouterr().out.strip()

    # Install old hooks; running bridge missing python_dir -> print why, change nothing, exit 0.
    hooks_install.install(
        claude_home=home, pythonw=old_py, port=8767, token="hook-tok-1234567890abcdef1234567890",
        include_http=False,
    )
    settings_path = home / "settings.json"
    before = settings_path.read_bytes()
    monkeypatch.setattr(cli, "running_status", lambda _cfg, timeout=3.0: {"service": "tgbridge"})
    assert cli.main(["hooks", "install", "--if-present"]) == 0
    assert settings_path.read_bytes() == before
    assert "python_dir" in capsys.readouterr().out

    # Running bridge from another installation -> print why, change nothing, exit 0.
    monkeypatch.setattr(
        cli,
        "running_status",
        lambda _cfg, timeout=3.0: {"service": "tgbridge", "python_dir": str(old_py.parent)},
    )
    assert cli.main(["hooks", "install", "--if-present"]) == 0
    assert settings_path.read_bytes() == before
    out = capsys.readouterr().out
    assert str(old_py.parent) in out and str(new_py.parent) in out

    # Running bridge is this installation (same-file alias via trailing separator/case) -> refreshes.
    alias_dir = str(new_py.parent).upper() + os.sep
    if os.name == "nt":
        import _winapi

        junction_dir = tmp_path / "new-venv-alias"
        _winapi.CreateJunction(str(new_py.parent), str(junction_dir))
        alias_dir = str(junction_dir)
    monkeypatch.setattr(
        cli,
        "running_status",
        lambda _cfg, timeout=3.0: {"service": "tgbridge", "python_dir": alias_dir},
    )
    # Command-only install stays command-only under --if-present while refreshing interpreter path.
    assert cli.main(["hooks", "install", "--if-present"]) == 0
    st = hooks_install.status(claude_home=home)
    assert st["installed"] and not st["http_installed"]
    assert st["commands"] == [str(new_py)] and st["ports"] == []

    # Plain `hooks install` (no flag) still writes the full set including HTTP hooks.
    assert cli.main(["hooks", "install"]) == 0
    st_plain = hooks_install.status(claude_home=home)
    assert st_plain["installed"] and st_plain["http_installed"]
    assert st_plain["commands"] == [str(new_py)] and st_plain["ports"] == [8767]

    # Full install with old pythonw -> --if-present refreshes both command path and HTTP hooks.
    hooks_install.install(
        claude_home=home, pythonw=old_py, port=8767, token="hook-tok-1234567890abcdef1234567890",
        include_http=True,
    )
    assert cli.main(["hooks", "install", "--if-present"]) == 0
    st_full = hooks_install.status(claude_home=home)
    assert st_full["installed"] and st_full["http_installed"]
    assert st_full["commands"] == [str(new_py)] and st_full["ports"] == [8767]

    # When hooks are present and bridge stops, --if-present still refuses without --force.
    monkeypatch.setattr(cli, "running_status", lambda _cfg, timeout=3.0: None)
    assert cli.main(["hooks", "install", "--if-present"]) == 2


def _start_fake_status_server(payload: dict[str, Any]) -> tuple[Any, int, Any]:
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    body = json.dumps(payload).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/status":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, thread


def _unused_local_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_refresh_outdated_hooks_self_heals_all_triggers_and_skips_when_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from agent_telegram.tgbridge import hooks_install

    class FakeLog:
        def __init__(self) -> None:
            self.entries: list[tuple[str, str]] = []

        def line(self, text: str, level: str = "INFO") -> None:
            self.entries.append((level, text))

    home = tmp_path / "claude-home"
    home.mkdir(exist_ok=True)
    new_py = _make_fake_pythonw(tmp_path / "new-venv")
    old_py = _make_fake_pythonw(tmp_path / "old-venv")
    hook_tok = "hook-secret-1234567890abcdef1234567890"
    cfg = Config(hook_port=8767)
    monkeypatch.setattr(cli, "claude_home", lambda: home)
    monkeypatch.setattr(hooks_install, "default_pythonw", lambda: new_py)

    # 0) No hooks installed -> touched nothing, logged nothing.
    log = FakeLog()
    cli._refresh_outdated_hooks(cfg, hook_tok, log)
    assert not (home / "settings.json").exists() and log.entries == []

    # 0b) Command-only install with stale path -> rewrites command path while keeping command-only shape.
    hooks_install.install(claude_home=home, pythonw=old_py, port=8767, token=hook_tok, include_http=False)
    log = FakeLog()
    cli._refresh_outdated_hooks(cfg, hook_tok, log)
    st = hooks_install.status(claude_home=home)
    assert st["installed"] is True and st["http_installed"] is False
    assert st["commands"] == [str(new_py)]
    assert len(log.entries) == 1 and log.entries[0][0] == "INFO"
    assert str(old_py) in log.entries[0][1] and str(new_py) in log.entries[0][1]
    assert hook_tok not in log.entries[0][1]
    # Command-only install already current -> untouched, no log.
    before_cmd_only = (home / "settings.json").read_bytes()
    log = FakeLog()
    cli._refresh_outdated_hooks(cfg, hook_tok, log)
    assert (home / "settings.json").read_bytes() == before_cmd_only and log.entries == []

    # 1) Trigger: outdated hook (old PermissionRequest timeout) on our port.
    old_hooks = hooks_install.build_hooks(pythonw=new_py, port=8767, token=hook_tok)
    old_hooks["PermissionRequest"] = [{
        "hooks": [{
            "type": "http",
            "url": "http://127.0.0.1:8767/claude/permission",
            "timeout": 580,
            "headers": {"X-TgBridge-Token": hook_tok},
        }]
    }]
    (home / "settings.json").write_text(json.dumps({"hooks": old_hooks}), encoding="utf-8")
    log = FakeLog()
    cli._refresh_outdated_hooks(cfg, hook_tok, log)
    assert hooks_install.status(claude_home=home)["outdated"] == []
    assert len(log.entries) == 1 and "PermissionRequest" in log.entries[0][1]
    assert hook_tok not in log.entries[0][1]

    # 2) Trigger: same port, moved folder -> rewritten.
    hooks_install.install(claude_home=home, pythonw=old_py, port=8767, token=hook_tok)
    log = FakeLog()
    cli._refresh_outdated_hooks(cfg, hook_tok, log)
    st = hooks_install.status(claude_home=home)
    assert st["commands"] == [str(new_py)]
    assert len(log.entries) == 1 and str(old_py) in log.entries[0][1] and str(new_py) in log.entries[0][1]
    assert hook_tok not in log.entries[0][1]

    # 3) Other live tgbridge owns hooks on another port -> untouched + WARNING naming both ports/dirs, no token.
    other_dir = str(old_py.parent)
    other_server, other_port, other_thread = _start_fake_status_server(
        {"service": "tgbridge", "python_dir": other_dir}
    )
    try:
        other_hooks = hooks_install.build_hooks(pythonw=old_py, port=other_port, token=hook_tok)
        other_hooks["PermissionRequest"][0]["hooks"][0]["timeout"] = 580  # even if outdated, do not steal
        (home / "settings.json").write_text(json.dumps({"hooks": other_hooks}), encoding="utf-8")
        before_other = (home / "settings.json").read_bytes()
        log = FakeLog()
        cli._refresh_outdated_hooks(cfg, hook_tok, log)
        assert (home / "settings.json").read_bytes() == before_other
        assert len(log.entries) == 1 and log.entries[0][0] == "WARNING"
        warning_text = log.entries[0][1]
        assert str(other_port) in warning_text and str(cfg.hook_port) in warning_text
        assert other_dir in warning_text and str(new_py.parent) in warning_text
        assert hook_tok not in warning_text
    finally:
        other_server.shutdown()
        other_server.server_close()
        other_thread.join(timeout=2)

    # 4) Dead other port -> rewritten to our port.
    dead_port = _unused_local_port()
    hooks_install.install(claude_home=home, pythonw=new_py, port=dead_port, token=hook_tok)
    log = FakeLog()
    cli._refresh_outdated_hooks(cfg, hook_tok, log)
    st = hooks_install.status(claude_home=home)
    assert st["ports"] == [8767]
    assert len(log.entries) == 1 and str(dead_port) in log.entries[0][1] and "8767" in log.entries[0][1]
    assert hook_tok not in log.entries[0][1]

    # 5) Nothing differs (including case-only difference on Windows paths) -> no reinstall, no log.
    settings_path = home / "settings.json"
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    for event in hooks_install.COMMAND_EVENTS:
        data["hooks"][event][0]["hooks"][0]["command"] = str(new_py).upper()
    settings_path.write_text(json.dumps(data), encoding="utf-8")
    before = settings_path.read_bytes()
    log = FakeLog()
    cli._refresh_outdated_hooks(cfg, hook_tok, log)
    assert settings_path.read_bytes() == before
    assert log.entries == []


def test_running_status_returns_none_on_non_http_garbage_server() -> None:
    import socket
    import threading

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(2)
    port = int(server.getsockname()[1])
    stop = threading.Event()

    def serve() -> None:
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _addr = server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.recv(1024)
                    conn.sendall(b"NOT-HTTP-GARBAGE \x00\xff\r\n")
                except OSError:
                    pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        assert cli.running_status(Config(hook_port=port), timeout=2.0) is None
        assert cli.running_status_on_port(port, timeout=2.0) is None
    finally:
        stop.set()
        server.close()
        thread.join(timeout=2)


def test_hooks_install_if_present_refuses_other_live_bridge_and_keeps_concurrent_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_telegram.tgbridge import hooks_install

    home = tmp_path / "claude-home"
    home.mkdir(exist_ok=True)
    new_py = _make_fake_pythonw(tmp_path / "new-venv")
    new_python = new_py.with_name("python.exe")
    new_python.write_bytes(b"")
    old_py = _make_fake_pythonw(tmp_path / "old-venv")
    hook_tok = "hook-tok-1234567890abcdef1234567890"
    cfg = Config(hook_port=8767)
    monkeypatch.setattr(Config, "load", classmethod(lambda cls, *a, **k: cfg))
    monkeypatch.setattr(cli, "claude_home", lambda: home)
    monkeypatch.setattr(cli.sys, "executable", str(new_python))
    monkeypatch.setattr(hooks_install, "default_pythonw", lambda: new_py)
    monkeypatch.setattr(config_module, "hook_token", lambda *a, **k: hook_tok)
    monkeypatch.setattr(
        cli,
        "running_status",
        lambda _cfg, timeout=3.0: {"service": "tgbridge", "python_dir": str(new_py.parent)},
    )

    # 1) Another live tgbridge owns hooks on a different port -> --if-present refuses (exit 0, no write).
    other_dir = str(old_py.parent)
    other_server, other_port, other_thread = _start_fake_status_server(
        {"service": "tgbridge", "python_dir": other_dir}
    )
    try:
        hooks_install.install(claude_home=home, pythonw=old_py, port=other_port, token=hook_tok, include_http=True)
        settings_path = home / "settings.json"
        before = settings_path.read_bytes()
        assert cli.main(["hooks", "install", "--if-present"]) == 0
        assert settings_path.read_bytes() == before
        out = capsys.readouterr().out
        assert str(other_port) in out and str(cfg.hook_port) in out and other_dir in out
    finally:
        other_server.shutdown()
        other_server.server_close()
        other_thread.join(timeout=2)

    # 2) Concurrent writer adds HTTP hooks after the initial status read: both --if-present and
    # _refresh_outdated_hooks decide shape inside apply and keep the HTTP hooks.
    for mode in ("if_present", "self_heal"):
        hooks_install.install(claude_home=home, pythonw=old_py, port=8767, token=hook_tok, include_http=False)
        real_status = hooks_install.status
        injected = {"done": False}

        def status_with_race(*, claude_home: Path) -> dict[str, Any]:
            snap = real_status(claude_home=claude_home)
            if not injected["done"]:
                injected["done"] = True
                hooks_install.install(
                    claude_home=claude_home, pythonw=old_py, port=8767, token=hook_tok, include_http=True
                )
            return snap

        monkeypatch.setattr(hooks_install, "status", status_with_race)
        if mode == "if_present":
            assert cli.main(["hooks", "install", "--if-present"]) == 0
            capsys.readouterr()
        else:
            entries: list[tuple[str, str]] = []

            class FakeLog:
                def line(self, text: str, level: str = "INFO") -> None:
                    entries.append((level, text))

            cli._refresh_outdated_hooks(cfg, hook_tok, FakeLog())
            assert len(entries) == 1 and entries[0][0] == "INFO"
        monkeypatch.setattr(hooks_install, "status", real_status)

        st = hooks_install.status(claude_home=home)
        assert st["installed"] is True and st["http_installed"] is True
        assert st["commands"] == [str(new_py)] and st["ports"] == [8767]


def test_hooks_refresh_probe_budget_bounds_time_and_blocks_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    from agent_telegram.tgbridge import hooks_install

    home = tmp_path / "claude-home"
    home.mkdir(exist_ok=True)
    new_py = _make_fake_pythonw(tmp_path / "new-venv")
    new_python = new_py.with_name("python.exe")
    new_python.write_bytes(b"")
    old_py = _make_fake_pythonw(tmp_path / "old-venv")
    hook_tok = "hook-tok-1234567890abcdef1234567890"
    cfg = Config(hook_port=8767)

    # Install hooks referencing 5 distinct foreign ports so probes must share one 3s budget.
    fake_ports = [9101, 9102, 9103, 9104, 9105]
    hooks = hooks_install.build_hooks(pythonw=old_py, port=fake_ports[0], token=hook_tok, include_http=True)
    hooks["PermissionRequest"][0]["hooks"][0]["url"] = f"http://127.0.0.1:{fake_ports[1]}/claude/permission"
    for extra_port in fake_ports[2:]:
        hooks["PreToolUse"].append({
            "hooks": [{
                "type": "http",
                "url": f"http://127.0.0.1:{extra_port}/claude/pretooluse",
                "timeout": 3,
                "headers": {hooks_install.TOKEN_HEADER: hook_tok},
            }]
        })
    settings_path = home / "settings.json"
    settings_path.write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
    before = settings_path.read_bytes()

    monkeypatch.setattr(Config, "load", classmethod(lambda cls, *a, **k: cfg))
    monkeypatch.setattr(cli, "claude_home", lambda: home)
    monkeypatch.setattr(cli.sys, "executable", str(new_python))
    monkeypatch.setattr(hooks_install, "default_pythonw", lambda: new_py)
    monkeypatch.setattr(config_module, "hook_token", lambda *a, **k: hook_tok)
    monkeypatch.setattr(
        cli,
        "running_status",
        lambda _cfg, timeout=3.0: {"service": "tgbridge", "python_dir": str(new_py.parent)},
    )

    # 1) Budget exhaustion across several slow ports: stops once 3s is spent, logs WARNING, no write.
    now = [100.0]
    probes: list[tuple[int, float]] = []

    def slow_probe(port: int, timeout: float = 3.0) -> dict[str, Any] | None:
        probes.append((port, timeout))
        now[0] += min(1.1, timeout)
        return None

    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cli, "running_status_on_port", slow_probe)

    entries: list[tuple[str, str]] = []

    class FakeLog:
        def line(self, text: str, level: str = "INFO") -> None:
            entries.append((level, text))

    cli._refresh_outdated_hooks(cfg, hook_tok, FakeLog())
    assert settings_path.read_bytes() == before
    assert len(probes) == 3  # 1.1 + 1.1 + 0.8 = 3.0s -> ports 9104, 9105 unchecked
    assert probes[0][1] == pytest.approx(3.0)
    assert probes[1][1] == pytest.approx(1.9)
    assert probes[2][1] == pytest.approx(0.8)
    assert (now[0] - 100.0) <= 3.0 + 1e-6
    assert len(entries) == 1 and entries[0][0] == "WARNING"
    assert "9104" in entries[0][1] and "9105" in entries[0][1]

    # 2) Same shared budget rule in `hooks install --if-present`, plus min 0.2s per-port floor.
    now[0] = 200.0
    probes.clear()

    def almost_full_probe(port: int, timeout: float = 3.0) -> dict[str, Any] | None:
        probes.append((port, timeout))
        now[0] += 2.9 if len(probes) == 1 else timeout
        return None

    monkeypatch.setattr(cli, "running_status_on_port", almost_full_probe)
    assert cli.main(["hooks", "install", "--if-present"]) == 0
    assert settings_path.read_bytes() == before
    out = capsys.readouterr().out
    assert len(probes) == 2
    assert probes[0][1] == pytest.approx(3.0)
    assert probes[1][1] == pytest.approx(0.2)  # remaining 0.1s clamped to 0.2s floor
    assert (now[0] - 200.0) <= 3.2 + 1e-6
    assert "9103" in out and "9104" in out and "9105" in out


# --- bind ------------------------------------------------------------------------------------


class FakeBindAPI:
    def __init__(self, batches: list[list[dict[str, Any]]] | None = None) -> None:
        self.me: dict[str, Any] = {"id": 900, "username": "pc1_bot", "is_bot": True}
        self.batches: list[list[dict[str, Any]]] = list(batches or [])
        self.update_calls: list[tuple[Any, dict[str, Any]]] = []
        self.member: dict[str, Any] = {"status": "administrator", "can_manage_topics": True}
        self.api_calls: list[tuple[str, dict[str, Any]]] = []
        self.sent: list[dict[str, Any]] = []

    def get_me(self) -> dict[str, Any]:
        return self.me

    def get_updates(self, offset: Any, **kwargs: Any) -> list[dict[str, Any]]:
        self.update_calls.append((offset, kwargs))
        if offset == -1 and kwargs.get("timeout_s") == 0:
            return [{"update_id": 10}]
        if kwargs.get("timeout_s") == 0:
            return []
        return self.batches.pop(0) if self.batches else []

    def call(self, method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        self.api_calls.append((method, dict(params or {})))
        if method == "getChatMember":
            return self.member
        raise AssertionError(f"Unexpected call: {method}")

    def send_message(self, chat_id: int, text: str, **kwargs: Any) -> dict[str, Any]:
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return {"message_id": 1}


def _bind_update(
    update_id: int,
    text: str,
    *,
    chat_id: int = -100123456,
    chat_type: str = "supergroup",
    is_forum: bool = True,
    user_id: int = 42,
    is_bot: bool = False,
    sender_chat: dict[str, Any] | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "chat": {"id": chat_id, "type": chat_type, "title": "Ops Group", "is_forum": is_forum},
        "from": {"id": user_id, "is_bot": is_bot, "first_name": "Ann", "username": "ann"},
        "text": text,
    }
    if sender_chat is not None:
        msg["sender_chat"] = sender_chat
    return {"update_id": update_id, "message": msg}


def test_bind_refuses_without_token_and_when_bridge_is_running(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    called = {"api": 0}
    monkeypatch.setattr(cli, "_api", lambda _cfg, _tok: called.__setitem__("api", called["api"] + 1))

    # No token -> exit 2 without touching Telegram.
    monkeypatch.setattr(config_module, "load_bot_token", lambda: None)
    monkeypatch.setattr(cli, "running_status", lambda _cfg, timeout=3.0: None)
    assert cli.main(["bind"]) == 2
    assert called["api"] == 0 and capsys.readouterr().out.strip()

    # Token set, bridge already running -> exit 2 without calling getUpdates.
    monkeypatch.setattr(config_module, "load_bot_token", lambda: TOKEN)
    monkeypatch.setattr(cli, "running_status", lambda _cfg, timeout=3.0: {"service": "tgbridge"})
    assert cli.main(["bind"]) == 2
    assert called["api"] == 0 and capsys.readouterr().out.strip()


def test_bind_filters_invalid_senders_chats_and_codes_then_binds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_telegram import i18n

    api = FakeBindAPI([
        [
            _bind_update(11, "/bind@pc1_bot 999999"),  # wrong code
            _bind_update(12, "/bind@other_bot 042315"),  # wrong bot mention
            _bind_update(13, "/bind@pc1_bot 042315", chat_type="group"),  # not a supergroup
            _bind_update(14, "/bind@pc1_bot 042315", is_bot=True),  # bot sender
            _bind_update(15, "/bind@pc1_bot 042315", sender_chat={"id": -100123456}),  # anonymous admin
        ],
        [
            _bind_update(16, "/bind@pc1_bot 042315", chat_id=-100999888, user_id=77),  # valid
        ],
    ])
    monkeypatch.setattr(config_module, "load_bot_token", lambda: TOKEN)
    monkeypatch.setattr(cli, "running_status", lambda _cfg, timeout=3.0: None)
    monkeypatch.setattr(cli, "_api", lambda _cfg, _tok: api)
    monkeypatch.setattr(cli.secrets, "randbelow", lambda _n: 42315)
    monkeypatch.setattr(config_module, "harden_dir", lambda path: path.mkdir(parents=True, exist_ok=True) or True)
    prompts: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt="": prompts.append(prompt) or "y")

    with i18n.use("en"):
        assert cli.cmd_bind(cli.build_parser().parse_args(["bind"])) == 0
    out = capsys.readouterr().out
    assert "not sent in a supergroup" in out
    assert "bot or anonymous administrator" in out
    assert len(prompts) == 1

    saved = Config.load()
    assert saved.chat_id == -100999888
    assert saved.allowed_user_ids == [77]
    assert saved.bot_username == "pc1_bot"
    # Initial drain (-1), 2 poll batches, then ack at update_id + 1 (17, timeout_s=0).
    assert api.update_calls[-1] == (17, {"timeout_s": 0})
    assert api.api_calls == [("getChatMember", {"chat_id": -100999888, "user_id": 900})]
    assert len(api.sent) == 1 and api.sent[0]["chat_id"] == -100999888 and api.sent[0]["silent"] is True


def test_bind_cancel_on_n_saves_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    api = FakeBindAPI([[_bind_update(11, "/bind@pc1_bot 123456", chat_id=-100777, user_id=55)]])
    monkeypatch.setattr(config_module, "load_bot_token", lambda: TOKEN)
    monkeypatch.setattr(cli, "running_status", lambda _cfg, timeout=3.0: None)
    monkeypatch.setattr(cli, "_api", lambda _cfg, _tok: api)
    monkeypatch.setattr(cli.secrets, "randbelow", lambda _n: 123456)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "n")

    assert cli.main(["bind"]) == 1
    assert not config_module.config_path().exists()
    assert api.sent == [] and capsys.readouterr().out.strip()


def test_bind_timeout_after_five_minutes_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_telegram import i18n

    now = [1000.0]

    class AdvancingAPI(FakeBindAPI):
        def get_updates(self, offset: Any, **kwargs: Any) -> list[dict[str, Any]]:
            if kwargs.get("timeout_s", 0) > 0:
                now[0] += 160.0
            return super().get_updates(offset, **kwargs)

    api = AdvancingAPI([])
    monkeypatch.setattr(config_module, "load_bot_token", lambda: TOKEN)
    monkeypatch.setattr(cli, "running_status", lambda _cfg, timeout=3.0: None)
    monkeypatch.setattr(cli, "_api", lambda _cfg, _tok: api)
    monkeypatch.setattr(cli.secrets, "randbelow", lambda _n: 123456)
    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])

    with i18n.use("en"):
        assert cli.cmd_bind(cli.build_parser().parse_args(["bind"])) == 1
    assert not config_module.config_path().exists()
    assert "5 minutes" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("is_forum", "member", "expect_topics_warn", "expect_admin_warn"),
    [
        (False, {"status": "administrator", "can_manage_topics": True}, True, False),
        (True, {"status": "member", "can_manage_topics": False}, False, True),
        (True, {"status": "administrator", "can_manage_topics": False}, False, True),
    ],
)
def test_bind_warns_when_topics_disabled_or_bot_lacks_admin_rights(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    is_forum: bool,
    member: dict[str, Any],
    expect_topics_warn: bool,
    expect_admin_warn: bool,
) -> None:
    from agent_telegram import i18n

    api = FakeBindAPI([[_bind_update(11, "/bind 654321", is_forum=is_forum)]])
    api.member = member
    monkeypatch.setattr(config_module, "load_bot_token", lambda: TOKEN)
    monkeypatch.setattr(cli, "running_status", lambda _cfg, timeout=3.0: None)
    monkeypatch.setattr(cli, "_api", lambda _cfg, _tok: api)
    monkeypatch.setattr(cli.secrets, "randbelow", lambda _n: 654321)
    monkeypatch.setattr(config_module, "harden_dir", lambda path: path.mkdir(parents=True, exist_ok=True) or True)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    with i18n.use("en"):
        assert cli.cmd_bind(cli.build_parser().parse_args(["bind"])) == 0
    out = capsys.readouterr().out
    assert ("topics disabled!" in out) is expect_topics_warn
    assert ("not an administrator with Manage Topics permission" in out) is expect_admin_warn


def test_cmd_run_passes_live_remote_actions_policy_to_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse
    import logging

    from agent_telegram import gate
    from agent_telegram import i18n
    from agent_telegram.tgbridge import bridge as bridge_module
    from agent_telegram.tgbridge import telegram_api as telegram_api_module
    from agent_telegram.tgbridge import winsys as winsys_module

    class _StopBeforeRun(RuntimeError):
        pass

    cfg = Config(
        language="en",
        machine="pc1",
        chat_id=-1001,
        allowed_user_ids=[42],
        proxy="",
        remote_actions=["answer"],
    )
    cfg_path = config_module.config_path()
    cfg.save(cfg_path)

    captured: dict[str, Any] = {}

    def fake_bridge(*args: Any, **kwargs: Any) -> Any:
        captured["args"] = args
        captured["kwargs"] = kwargs
        raise _StopBeforeRun()

    monkeypatch.setattr(gate, "wait_until_open", lambda: None)
    monkeypatch.setattr(
        config_module,
        "ensure_dirs",
        lambda: (
            config_module.tg_dir().mkdir(parents=True, exist_ok=True),
            config_module.log_dir().mkdir(parents=True, exist_ok=True),
        ),
    )
    monkeypatch.setattr(cli.codex_watch, "single_instance_lock", lambda _path: object())
    monkeypatch.setattr(config_module, "load_bot_token", lambda: TOKEN)
    monkeypatch.setattr(config_module, "hook_token", lambda *a, **k: "hook-tok-1234567890abcdef1234567890")
    monkeypatch.setattr(config_module, "resolve_proxy", lambda _cfg: None)
    monkeypatch.setattr(redact, "load_local_secrets", lambda *a, **k: [])
    monkeypatch.setattr(telegram_api_module, "BotAPI", lambda token, proxy=None: object())
    monkeypatch.setattr(winsys_module, "Presence", lambda _idle: object())
    monkeypatch.setattr(cli.logging, "getLogger", lambda _name=None: logging.Logger("test-tgbridge"))
    monkeypatch.setattr(bridge_module, "Bridge", fake_bridge)

    original_lang = i18n.current()
    try:
        with pytest.raises(_StopBeforeRun):
            cli.cmd_run(argparse.Namespace())
    finally:
        i18n.set_language(original_lang)

    source = captured["kwargs"].get("remote_actions_source")
    assert isinstance(source, config_module.RemoteActionsPolicy)
    assert source.path == cfg_path
    assert source.current() == ["answer"]

    # Live updates to config_path() take effect and missing config.json fails closed with a log warning.
    cfg.remote_actions = ["answer", "send"]
    cfg.save(cfg_path)
    assert source.current() == ["answer", "send"]
    cfg_path.unlink()
    with i18n.use("en"):
        assert source.current() == []
    log_text = captured["kwargs"]["log"].text_path.read_text(encoding="utf-8")
    assert "config.json is missing; all remote actions are disabled until it is restored" in log_text


def test_bridge_log_handler_sanitizes_exc_info_caps_message_and_codex_remote_logs_type_only(
    tmp_path: Path,
) -> None:
    import logging

    from agent_telegram.tgbridge.bridge import BridgeLog
    from agent_telegram.tgbridge.codex_remote import RemoteCodex, RemoteThread

    sentinel = "SENSITIVE_EXC_SENTINEL_9941"
    fake_private_path = r"C:\Users\alice\private-vault\credentials.db"

    bridge_log = BridgeLog(tmp_path / "logs", redact.Redactor())
    pkg_logger = logging.getLogger("agent_telegram")
    previous_level = pkg_logger.level
    handler = cli._BridgeLogHandler(bridge_log)
    pkg_logger.addHandler(handler)
    pkg_logger.setLevel(logging.INFO)
    try:
        module_logger = logging.getLogger("agent_telegram.tgbridge.fake_source")

        def _raise_private_failure() -> None:
            raise RuntimeError(f"boom {sentinel} reading {fake_private_path}")

        try:
            _raise_private_failure()
        except RuntimeError:
            module_logger.exception("source poll failed")

        module_logger.warning("Q" * 1500)

        # R4(c): codex_remote logs only type(exc).__name__, never the raw exception message.
        remote = RemoteCodex(
            Config(machine="pc1"),
            lambda _event: None,
            anchor=lambda: "anchor-1",
            open_session=lambda **_kw: (_ for _ in ()).throw(
                ValueError(f"remote boom {sentinel} at {fake_private_path}")
            ),
        )
        thread = RemoteThread(
            id="t-1",
            host_id="remote-ssh-discovered:lab1",
            title="demo",
            cwd="/home/demo",
            status="idle",
            updated=1.0,
        )
        assert remote._check_turns(thread) is None
    finally:
        pkg_logger.removeHandler(handler)
        pkg_logger.setLevel(previous_level)

    log_text = bridge_log.text_path.read_text(encoding="utf-8")
    assert "source poll failed" in log_text
    assert "RuntimeError" in log_text
    assert "test_tgbridge_cli.py:" in log_text
    assert "in _raise_private_failure" in log_text
    assert "ValueError" in log_text
    assert sentinel not in log_text
    assert fake_private_path not in log_text
    assert "private-vault" not in log_text
    assert "Q" * 1000 in log_text
    assert "Q" * 1001 not in log_text


def test_bridge_log_handler_redacts_before_clipping_straddling_secret(
    tmp_path: Path,
) -> None:
    import logging

    from agent_telegram.tgbridge.bridge import BridgeLog

    # Non-pattern registered secret starting at index 990 so it straddles the 1000-char clip boundary.
    registered_secret = "BoundaryHookSecretValue9876543210XYZ"
    pattern_secret = "sk-BoundaryPatternSecret1234567890ABCD"
    redactor = redact.Redactor()
    redactor.add_secret(registered_secret)
    bridge_log = BridgeLog(tmp_path / "logs", redactor)

    pkg_logger = logging.getLogger("agent_telegram")
    previous_level = pkg_logger.level
    handler = cli._BridgeLogHandler(bridge_log)
    pkg_logger.addHandler(handler)
    pkg_logger.setLevel(logging.INFO)
    try:
        module_logger = logging.getLogger("agent_telegram.tgbridge.boundary_test")
        module_logger.warning("A" * 990 + registered_secret + " tail")
        module_logger.warning("B" * 989 + " " + pattern_secret + " tail")
    finally:
        pkg_logger.removeHandler(handler)
        pkg_logger.setLevel(previous_level)

    lines = bridge_log.text_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2

    reg_line, pat_line = lines
    assert "A" * 990 in reg_line
    assert redact.MARK in reg_line
    for offset in range(len(registered_secret) - 7):
        assert registered_secret[offset : offset + 8] not in reg_line

    assert "B" * 989 + " " in pat_line
    assert redact.MARK in pat_line
    for offset in range(len(pattern_secret) - 7):
        assert pattern_secret[offset : offset + 8] not in pat_line


def test_cmd_run_removes_package_log_handler_and_restores_level_across_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse
    import logging

    from agent_telegram import gate
    from agent_telegram import i18n

    pkg_logger = logging.getLogger("agent_telegram")
    original_level = pkg_logger.level
    pkg_logger.setLevel(logging.ERROR)
    before_handlers = list(pkg_logger.handlers)

    monkeypatch.setattr(gate, "wait_until_open", lambda: None)
    monkeypatch.setattr(
        config_module,
        "ensure_dirs",
        lambda: (
            config_module.tg_dir().mkdir(parents=True, exist_ok=True),
            config_module.log_dir().mkdir(parents=True, exist_ok=True),
        ),
    )
    monkeypatch.setattr(cli.codex_watch, "single_instance_lock", lambda _path: object())
    monkeypatch.setattr(config_module, "load_bot_token", lambda: None)
    monkeypatch.setattr(cli, "_drop_hooks_nobody_serves", lambda _log: None)

    original_lang = i18n.current()
    try:
        assert cli.cmd_run(argparse.Namespace()) == 0
        assert cli.cmd_run(argparse.Namespace()) == 0
        assert list(pkg_logger.handlers) == before_handlers
        assert pkg_logger.level == logging.ERROR
    finally:
        pkg_logger.setLevel(original_level)
        i18n.set_language(original_lang)
