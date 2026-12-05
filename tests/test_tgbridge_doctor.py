from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_telegram import distribution
from agent_telegram import i18n
from agent_telegram.tgbridge import bridge as bridge_module
from agent_telegram.tgbridge import cli, doctor, hooks_install
from agent_telegram.tgbridge import config as config_module
from agent_telegram.tgbridge.config import Config
from agent_telegram.tgbridge.state import BridgeState
from agent_telegram.tgbridge.telegram_api import TelegramError

TOKEN = "123456789:" + "AbC-d_" * 6
EXPECTED_IDS = [
    "python",
    "token",
    "proxy",
    "telegram",
    "binding",
    "group",
    "bot_rights",
    "members",
    "webhook",
    "task",
    "bridge",
    "hooks",
    "agents",
    "remote_actions",
]


def _task_xml(command: str, *, with_utf16_decl: bool = True) -> str:
    decl = '<?xml version="1.0" encoding="UTF-16"?>\n' if with_utf16_decl else ""
    return (
        f"{decl}"
        '<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{command}</Command>\n"
        "      <Arguments>-m agent_telegram.tgbridge run</Arguments>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


class FakeDoctorAPI:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.me: dict[str, Any] | Exception = {"id": 900, "username": "pc1_bot", "is_bot": True}
        self.chat: dict[str, Any] | Exception = {
            "id": -1001,
            "type": "supergroup",
            "title": "Dev Group",
            "is_forum": True,
        }
        self.member: dict[str, Any] | Exception = {
            "status": "administrator",
            "can_manage_topics": True,
        }
        self.members: int | Exception = 2
        self.webhook: dict[str, Any] | Exception = {"url": ""}
        self.send_error: Exception | None = None
        self.sent: list[dict[str, Any]] = []

    def get_me(self) -> dict[str, Any]:
        self.calls.append(("getMe", None))
        if isinstance(self.me, Exception):
            raise self.me
        return self.me

    def get_chat(self, chat_id: int) -> dict[str, Any]:
        self.calls.append(("getChat", chat_id))
        if isinstance(self.chat, Exception):
            raise self.chat
        return self.chat

    def call(self, method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        if method == "getUpdates":
            raise AssertionError("doctor must never call getUpdates")
        self.calls.append((method, params))
        if method == "getChatMember":
            if isinstance(self.member, Exception):
                raise self.member
            return self.member
        raise AssertionError(f"Unexpected Bot API call: {method}")

    def member_count(self, chat_id: int) -> int:
        self.calls.append(("getChatMemberCount", chat_id))
        if isinstance(self.members, Exception):
            raise self.members
        return self.members

    def webhook_info(self) -> dict[str, Any]:
        self.calls.append(("getWebhookInfo", None))
        if isinstance(self.webhook, Exception):
            raise self.webhook
        return self.webhook

    def send_message(self, chat_id: int, text: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("sendMessage", {"chat_id": chat_id, "text": text, **kwargs}))
        if self.send_error is not None:
            raise self.send_error
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return {"message_id": 1}

    def get_updates(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(("getUpdates", None))
        raise AssertionError("doctor must never call getUpdates")


@pytest.fixture
def env(tmp_path: Path) -> dict[str, Any]:
    scripts = tmp_path / "venv" / "Scripts"
    scripts.mkdir(parents=True)
    python_exe = scripts / "python.exe"
    pythonw_exe = scripts / "pythonw.exe"
    python_exe.write_bytes(b"")
    pythonw_exe.write_bytes(b"")

    claude_dir = tmp_path / "claude-home"
    claude_dir.mkdir(exist_ok=True)
    codex_dir = tmp_path / "codex-home"
    codex_dir.mkdir(exist_ok=True)
    claude_bin = tmp_path / "bin" / "claude.exe"
    claude_bin.parent.mkdir(parents=True)
    claude_bin.write_bytes(b"")

    cfg = Config(
        machine="pc1",
        chat_id=-1001,
        allowed_user_ids=[42],
        bot_username="pc1_bot",
        proxy=None,
        hook_port=8767,
        expected_bots=2,
        claude_enabled=True,
        codex_enabled=True,
    )
    hooks_install.install(
        claude_home=claude_dir,
        pythonw=pythonw_exe,
        port=cfg.hook_port,
        token="hook-token-1234567890abcdef1234567890",
    )
    api = FakeDoctorAPI()
    now = [1_800_000_000.0]
    bridge_status: dict[str, Any] = {
        "service": "tgbridge",
        "version": bridge_module.VERSION,
        "machine": "pc1",
        "bot": "pc1_bot",
        "locked": False,
        "started_at": now[0] - 600.0,
        "python_dir": str(scripts),
        "last_poll_ok_at": now[0] - 5.0,
        "remote_actions": list(cfg.remote_actions),
    }
    kwargs: dict[str, Any] = {
        "cfg": cfg,
        "load_token": lambda: TOKEN,
        "api_factory": lambda _cfg, _tok: api,
        "running_status_fn": lambda _cfg: bridge_status,
        "port_listening_fn": lambda _host, _port: False,
        "proxy_listening_fn": lambda _url: True,
        "resolve_proxy_fn": lambda _cfg: None,
        "task_query_fn": lambda _name: _task_xml(str(pythonw_exe)),
        "hooks_status_fn": lambda home: hooks_install.status(claude_home=home),
        "claude_exe_fn": lambda _configured: claude_bin,
        "codex_home_fn": lambda: codex_dir,
        "claude_home_fn": lambda: claude_dir,
        "executable": python_exe,
        "python_version": (3, 13, 2),
        "clock": lambda: now[0],
    }
    return {
        "kwargs": kwargs,
        "cfg": cfg,
        "api": api,
        "scripts": scripts,
        "python_exe": python_exe,
        "pythonw_exe": pythonw_exe,
        "claude_dir": claude_dir,
        "codex_dir": codex_dir,
        "bridge_status": bridge_status,
        "now": now,
    }


def _by_id(results: list[dict[str, str]]) -> dict[str, dict[str, str]]:
    return {item["id"]: item for item in results}


def test_all_checks_ok_and_never_calls_get_updates(env: dict[str, Any]) -> None:
    results = doctor.run_checks(**env["kwargs"])
    assert [item["id"] for item in results] == EXPECTED_IDS
    assert all(set(item) == {"id", "level", "message", "fix"} for item in results)
    assert all(item["level"] == "ok" and item["fix"] == "" for item in results)
    assert doctor.exit_code(results) == doctor.EXIT_OK
    called_methods = [name for name, _ in env["api"].calls]
    assert called_methods == ["getMe", "getChat", "getChatMember", "getChatMemberCount", "getWebhookInfo"]
    assert "getUpdates" not in called_methods
    assert str(env["scripts"]) in _by_id(results)["python"]["message"]
    assert TOKEN not in json.dumps(results)


def test_push_ok_and_fail_and_no_get_updates(env: dict[str, Any]) -> None:
    results = doctor.run_checks(push=True, **env["kwargs"])
    assert [item["id"] for item in results] == [*EXPECTED_IDS, "push"]
    assert _by_id(results)["push"]["level"] == "ok"
    assert doctor.exit_code(results) == doctor.EXIT_OK
    assert len(env["api"].sent) == 1
    assert env["api"].sent[0]["chat_id"] == -1001 and env["api"].sent[0]["silent"] is True
    assert "getUpdates" not in [name for name, _ in env["api"].calls]

    env["api"].send_error = TelegramError("Forbidden: bot was kicked", code=403)
    failed = doctor.run_checks(push=True, **env["kwargs"])
    assert _by_id(failed)["push"]["level"] == "error"
    assert _by_id(failed)["push"]["fix"]
    assert doctor.exit_code(failed) == doctor.EXIT_ERROR


def test_python_version_below_311_errors(env: dict[str, Any]) -> None:
    env["kwargs"]["python_version"] = (3, 10, 12)
    results = doctor.run_checks(**env["kwargs"])
    py = _by_id(results)["python"]
    assert py["level"] == "error" and "3.10.12" in py["message"] and str(env["scripts"]) in py["message"]
    assert py["fix"]
    assert doctor.exit_code(results) == doctor.EXIT_ERROR


def test_missing_and_corrupt_token_skips_telegram_chain(env: dict[str, Any]) -> None:
    env["kwargs"]["load_token"] = lambda: None
    results = doctor.run_checks(push=True, **env["kwargs"])
    by_id = _by_id(results)
    assert by_id["token"]["level"] == "error" and "set-token" in by_id["token"]["fix"]
    for skipped in ("telegram", "group", "bot_rights", "members", "webhook", "push"):
        assert by_id[skipped]["level"] == "skip", skipped
    assert by_id["binding"]["level"] == "ok"
    assert by_id["task"]["level"] == "ok"
    assert by_id["bridge"]["level"] == "ok"
    assert env["api"].calls == []
    assert doctor.exit_code(results) == doctor.EXIT_ERROR

    # Existing undecryptable token file gives a distinct error without leaking anything.
    token_file = config_module.tg_dir() / config_module.BOT_TOKEN_FILE
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_bytes(b"corrupt-dpapi-blob")
    corrupt = _by_id(doctor.run_checks(**env["kwargs"]))
    assert corrupt["token"]["level"] == "error"
    assert corrupt["token"]["message"] != by_id["token"]["message"]


def test_token_never_leaks_even_when_error_contains_it(env: dict[str, Any]) -> None:
    env["api"].me = TelegramError(f"POST https://api.telegram.org/bot{TOKEN}/getMe failed: {TOKEN}")
    results = doctor.run_checks(push=True, **env["kwargs"])
    dumped = json.dumps(results, ensure_ascii=False)
    assert TOKEN not in dumped
    assert TOKEN.split(":")[1] not in dumped
    by_id = _by_id(results)
    assert by_id["telegram"]["level"] == "error"
    for skipped in ("group", "bot_rights", "members", "webhook", "push"):
        assert by_id[skipped]["level"] == "skip", skipped


def test_proxy_modes_and_unlistening_configured_proxy_warns(env: dict[str, Any]) -> None:
    # Auto detected proxy
    env["cfg"].proxy = None
    env["kwargs"]["resolve_proxy_fn"] = lambda _cfg: "http://127.0.0.1:7897"
    assert _by_id(doctor.run_checks(**env["kwargs"]))["proxy"]["level"] == "ok"

    # Explicit direct
    env["cfg"].proxy = ""
    env["kwargs"]["resolve_proxy_fn"] = lambda _cfg: None
    assert _by_id(doctor.run_checks(**env["kwargs"]))["proxy"]["level"] == "ok"

    # Explicit proxy URL listening -> ok
    env["cfg"].proxy = "http://127.0.0.1:7897"
    env["kwargs"]["resolve_proxy_fn"] = lambda _cfg: "http://127.0.0.1:7897"
    env["kwargs"]["proxy_listening_fn"] = lambda _url: True
    assert _by_id(doctor.run_checks(**env["kwargs"]))["proxy"]["level"] == "ok"

    # Explicit proxy URL NOT listening -> warn (exit code 3)
    env["kwargs"]["proxy_listening_fn"] = lambda _url: False
    results = doctor.run_checks(**env["kwargs"])
    item = _by_id(results)["proxy"]
    assert item["level"] == "warn" and "127.0.0.1:7897" in item["message"] and item["fix"]
    assert doctor.exit_code(results) == doctor.EXIT_WARN


def test_doctor_hides_proxy_credentials(env: dict[str, Any]) -> None:
    proxy = "http://user:secret@127.0.0.1:7897"
    env["cfg"].proxy = proxy
    env["kwargs"]["resolve_proxy_fn"] = lambda _cfg: proxy
    results = doctor.run_checks(**env["kwargs"])
    assert "http://127.0.0.1:7897" in _by_id(results)["proxy"]["message"]
    assert "user:secret" not in json.dumps(results)


def test_unbound_config_skips_group_checks_but_keeps_webhook(env: dict[str, Any]) -> None:
    env["cfg"].chat_id = None
    env["cfg"].allowed_user_ids = []
    results = doctor.run_checks(push=True, **env["kwargs"])
    by_id = _by_id(results)
    assert by_id["binding"]["level"] == "error" and "bind" in by_id["binding"]["fix"]
    for skipped in ("group", "bot_rights", "members", "push"):
        assert by_id[skipped]["level"] == "skip", skipped
    assert by_id["webhook"]["level"] == "ok"
    assert doctor.exit_code(results) == doctor.EXIT_ERROR


@pytest.mark.parametrize("chat", [
    TelegramError("Bad Request: chat not found", code=400),
    {"id": -1001, "type": "group", "title": "Plain", "is_forum": False},
    {"id": -1001, "type": "supergroup", "title": "NoTopics", "is_forum": False},
])
def test_group_failures_skip_bot_rights_members_and_push(env: dict[str, Any], chat: Any) -> None:
    env["api"].chat = chat
    results = doctor.run_checks(push=True, **env["kwargs"])
    by_id = _by_id(results)
    assert by_id["group"]["level"] == "error" and by_id["group"]["fix"]
    assert by_id["bot_rights"]["level"] == "skip"
    assert by_id["members"]["level"] == "skip"
    assert by_id["push"]["level"] == "skip"
    assert by_id["webhook"]["level"] == "ok"


@pytest.mark.parametrize("member", [
    TelegramError("Forbidden", code=403),
    {"status": "member", "can_manage_topics": False},
    {"status": "administrator", "can_manage_topics": False},
])
def test_bot_rights_failures(env: dict[str, Any], member: Any) -> None:
    env["api"].member = member
    results = doctor.run_checks(**env["kwargs"])
    item = _by_id(results)["bot_rights"]
    assert item["level"] == "error" and item["fix"]
    assert doctor.exit_code(results) == doctor.EXIT_ERROR


def test_members_warning_mentions_expected_bots(env: dict[str, Any]) -> None:
    env["api"].members = 4  # allowed (1) + expected_bots (2) = 3
    results = doctor.run_checks(**env["kwargs"])
    item = _by_id(results)["members"]
    assert item["level"] == "warn"
    assert "expected_bots" in item["message"] and "expected_bots" in item["fix"]
    assert doctor.exit_code(results) == doctor.EXIT_WARN

    env["api"].members = TelegramError("network")
    assert _by_id(doctor.run_checks(**env["kwargs"]))["members"]["level"] == "error"


def test_webhook_set_is_error(env: dict[str, Any]) -> None:
    env["api"].webhook = {"url": "https://example.com/tg-hook"}
    results = doctor.run_checks(**env["kwargs"])
    item = _by_id(results)["webhook"]
    assert item["level"] == "error" and "example.com" in item["message"] and item["fix"]
    assert doctor.exit_code(results) == doctor.EXIT_ERROR


def test_task_xml_case_insensitive_quoted_missing_and_moved_folder(env: dict[str, Any]) -> None:
    # Case-insensitive match and surrounding quotes -> ok
    quoted_upper = f'"{str(env["pythonw_exe"]).upper()}"'
    env["kwargs"]["task_query_fn"] = lambda _name: _task_xml(quoted_upper)
    assert _by_id(doctor.run_checks(**env["kwargs"]))["task"]["level"] == "ok"

    # Moved folder mismatch -> error with install command
    old_exe = r"C:\proj\old-location\.venv\Scripts\pythonw.exe"
    env["kwargs"]["task_query_fn"] = lambda _name: _task_xml(old_exe)
    moved = _by_id(doctor.run_checks(**env["kwargs"]))["task"]
    assert moved["level"] == "error" and old_exe in moved["message"]
    assert moved["fix"] == doctor._install_command()

    # Missing task -> error with install command
    env["kwargs"]["task_query_fn"] = lambda _name: None
    missing = _by_id(doctor.run_checks(**env["kwargs"]))["task"]
    assert missing["level"] == "error" and missing["fix"] == doctor._install_command()

    # Malformed XML -> error
    env["kwargs"]["task_query_fn"] = lambda _name: "<Task><broken"
    assert _by_id(doctor.run_checks(**env["kwargs"]))["task"]["level"] == "error"

    # Subprocess error -> error
    def boom(_name: str) -> str:
        raise OSError("schtasks unavailable")

    env["kwargs"]["task_query_fn"] = boom
    assert _by_id(doctor.run_checks(**env["kwargs"]))["task"]["level"] == "error"


def test_query_scheduled_task_uses_no_window_and_decodes_utf16(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    sample = _task_xml(r"C:\proj\.venv\Scripts\pythonw.exe")

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout=sample.encode("utf-16"))

    monkeypatch.setattr(subprocess, "run", fake_run)
    xml_out = doctor.query_scheduled_task()
    assert xml_out is not None
    assert doctor.parse_task_command(xml_out) == r"C:\proj\.venv\Scripts\pythonw.exe"
    assert captured["cmd"] == ["schtasks", "/Query", "/TN", doctor.TASK_NAME, "/XML"]
    assert captured["kwargs"]["creationflags"] == doctor._NO_WINDOW
    assert captured["kwargs"]["timeout"] == doctor.SCHTASKS_TIMEOUT_S

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout=b""))
    assert doctor.query_scheduled_task() is None


def test_bridge_not_running_port_taken_mismatch_stale_poll_and_locked(env: dict[str, Any]) -> None:
    # Not running, port free -> error
    env["kwargs"]["running_status_fn"] = lambda _cfg: None
    env["kwargs"]["port_listening_fn"] = lambda _host, _port: False
    stopped = _by_id(doctor.run_checks(**env["kwargs"]))["bridge"]
    assert stopped["level"] == "error" and stopped["fix"] == doctor._install_command()

    # Not running, port taken -> error mentioning hook_port
    env["kwargs"]["port_listening_fn"] = lambda _host, _port: True
    taken = _by_id(doctor.run_checks(**env["kwargs"]))["bridge"]
    assert taken["level"] == "error" and "8767" in taken["message"] and "hook_port" in taken["fix"]

    # Running with case-variant python_dir -> ok
    env["kwargs"]["running_status_fn"] = lambda _cfg: env["bridge_status"]
    env["bridge_status"]["python_dir"] = str(env["scripts"]).upper()
    assert _by_id(doctor.run_checks(**env["kwargs"]))["bridge"]["level"] == "ok"

    # Running right after startup (last_poll_ok_at None, started 10s ago) -> ok
    env["bridge_status"]["python_dir"] = str(env["scripts"])
    env["bridge_status"]["last_poll_ok_at"] = None
    env["bridge_status"]["started_at"] = env["now"][0] - 10.0
    assert _by_id(doctor.run_checks(**env["kwargs"]))["bridge"]["level"] == "ok"

    # Never polled for > 120s since start -> warn
    env["bridge_status"]["started_at"] = env["now"][0] - 200.0
    never_polled = doctor.run_checks(**env["kwargs"])
    assert _by_id(never_polled)["bridge"]["level"] == "warn"
    assert doctor.exit_code(never_polled) == doctor.EXIT_WARN

    # last_poll_ok_at older than 120s -> warn
    env["bridge_status"]["last_poll_ok_at"] = env["now"][0] - 180.0
    stale = doctor.run_checks(**env["kwargs"])
    assert _by_id(stale)["bridge"]["level"] == "warn" and "180" in _by_id(stale)["bridge"]["message"]
    assert doctor.exit_code(stale) == doctor.EXIT_WARN

    # Locked -> warn with reason read from state.json
    env["bridge_status"]["last_poll_ok_at"] = env["now"][0] - 5.0
    env["bridge_status"]["locked"] = True
    BridgeState().set_locked(True, "repeated 409")
    locked = doctor.run_checks(**env["kwargs"])
    assert _by_id(locked)["bridge"]["level"] == "warn"
    assert "repeated 409" in _by_id(locked)["bridge"]["message"]
    assert "/unlock@pc1_bot" in _by_id(locked)["bridge"]["fix"]
    assert doctor.exit_code(locked) == doctor.EXIT_WARN

    # Wrong Scripts dir -> error
    env["bridge_status"]["locked"] = False
    env["bridge_status"]["python_dir"] = r"C:\proj\old\.venv\Scripts"
    wrong_dir = _by_id(doctor.run_checks(**env["kwargs"]))["bridge"]
    assert wrong_dir["level"] == "error" and wrong_dir["fix"] == doctor._install_command()

    # Wrong version -> error
    env["bridge_status"]["python_dir"] = str(env["scripts"])
    env["bridge_status"]["version"] = "0"
    wrong_ver = _by_id(doctor.run_checks(**env["kwargs"]))["bridge"]
    assert wrong_ver["level"] == "error" and distribution.RESTART_COMMAND in wrong_ver["fix"]


def test_hooks_absent_warns_and_broken_hooks_error(env: dict[str, Any], tmp_path: Path) -> None:
    # No hooks installed -> warn (not error), mentions Codex-only & hooks install
    hooks_install.remove(claude_home=env["claude_dir"])
    with i18n.use("en"):
        results = doctor.run_checks(**env["kwargs"])
    item = _by_id(results)["hooks"]
    assert item["level"] == "warn"
    assert "Codex-only" in item["message"] and "hooks install" in item["message"]
    assert doctor.exit_code(results) == doctor.EXIT_WARN

    # Wrong port -> error
    hooks_install.install(
        claude_home=env["claude_dir"],
        pythonw=env["pythonw_exe"],
        port=9001,
        token="hook-token-1234567890abcdef1234567890",
    )
    assert _by_id(doctor.run_checks(**env["kwargs"]))["hooks"]["level"] == "error"

    # Command path in another Scripts dir -> error
    other_py = tmp_path / "other" / "Scripts" / "pythonw.exe"
    other_py.parent.mkdir(parents=True)
    other_py.write_bytes(b"")
    hooks_install.install(
        claude_home=env["claude_dir"],
        pythonw=other_py,
        port=8767,
        token="hook-token-1234567890abcdef1234567890",
    )
    assert _by_id(doctor.run_checks(**env["kwargs"]))["hooks"]["level"] == "error"

    # Missing command executable -> error
    other_py.unlink()
    assert _by_id(doctor.run_checks(**env["kwargs"]))["hooks"]["level"] == "error"

    # Outdated hook -> error
    old = hooks_install.build_hooks(
        pythonw=env["pythonw_exe"],
        port=8767,
        token="hook-token-1234567890abcdef1234567890",
    )
    old["PermissionRequest"] = [{
        "hooks": [{
            "type": "http",
            "url": "http://127.0.0.1:8767/claude/permission",
            "timeout": 580,
            "headers": {"X-TgBridge-Token": "hook-token-1234567890abcdef1234567890"},
        }]
    }]
    (env["claude_dir"] / "settings.json").write_text(json.dumps({"hooks": old}), encoding="utf-8")
    assert _by_id(doctor.run_checks(**env["kwargs"]))["hooks"]["level"] == "error"

    # disableAllHooks: true -> error
    hooks_install.install(
        claude_home=env["claude_dir"],
        pythonw=env["pythonw_exe"],
        port=8767,
        token="hook-token-1234567890abcdef1234567890",
    )
    settings_file = env["claude_dir"] / "settings.json"
    data = json.loads(settings_file.read_text(encoding="utf-8"))
    data["disableAllHooks"] = True
    settings_file.write_text(json.dumps(data), encoding="utf-8")
    disabled = _by_id(doctor.run_checks(**env["kwargs"]))["hooks"]
    assert disabled["level"] == "error" and "disableAllHooks" in disabled["message"]

    # Corrupt settings.json -> error
    settings_file.write_text("{broken", encoding="utf-8")
    assert _by_id(doctor.run_checks(**env["kwargs"]))["hooks"]["level"] == "error"


def test_agents_check_warns_when_enabled_agent_missing(env: dict[str, Any], tmp_path: Path) -> None:
    # Missing Claude CLI while claude_enabled -> warn
    env["kwargs"]["claude_exe_fn"] = lambda _configured: None
    with i18n.use("en"):
        res = doctor.run_checks(**env["kwargs"])
    item = _by_id(res)["agents"]
    assert item["level"] == "warn" and "/new" in item["message"] and "resume" in item["message"]
    assert doctor.exit_code(res) == doctor.EXIT_WARN

    # Missing Codex home while codex_enabled -> warn
    env["kwargs"]["claude_exe_fn"] = lambda _configured: tmp_path / "claude.exe"
    env["kwargs"]["codex_home_fn"] = lambda: tmp_path / "missing-codex"
    res2 = doctor.run_checks(**env["kwargs"])
    assert _by_id(res2)["agents"]["level"] == "warn"
    assert doctor.exit_code(res2) == doctor.EXIT_WARN

    # Both disabled -> ok
    env["cfg"].claude_enabled = False
    env["cfg"].codex_enabled = False
    assert _by_id(doctor.run_checks(**env["kwargs"]))["agents"]["level"] == "ok"


def test_cli_doctor_text_json_and_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sample_ok = [
        {"id": "python", "level": "ok", "message": "Python 3.13", "fix": ""},
        {"id": "group", "level": "skip", "message": "Skipped", "fix": ""},
    ]
    sample_warn = [
        {"id": "python", "level": "ok", "message": "Python 3.13", "fix": ""},
        {"id": "hooks", "level": "warn", "message": "No hooks", "fix": "hooks install"},
    ]
    sample_err = [
        {"id": "token", "level": "error", "message": "No token", "fix": "set-token"},
        {"id": "hooks", "level": "warn", "message": "No hooks", "fix": "hooks install"},
    ]
    received_push: list[bool] = []

    def fake_run(results: list[dict[str, str]]) -> Any:
        def _inner(*, push: bool = False, **kwargs: Any) -> list[dict[str, str]]:
            received_push.append(push)
            return results
        return _inner

    monkeypatch.setattr(doctor, "run_checks", fake_run(sample_ok))
    assert cli.main(["doctor"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("✅ python:") and lines[1].startswith("⏭ group:")
    assert received_push == [False]

    monkeypatch.setattr(doctor, "run_checks", fake_run(sample_warn))
    assert cli.main(["doctor"]) == 3
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[1].startswith("⚠️ hooks:") and "hooks install" in lines[1]

    monkeypatch.setattr(doctor, "run_checks", fake_run(sample_err))
    assert cli.main(["doctor", "--push", "--json"]) == 1
    assert received_push[-1] is True
    parsed = json.loads(capsys.readouterr().out)
    assert parsed == sample_err
    assert all(set(entry) == {"id", "level", "message", "fix"} for entry in parsed)


def test_credentials_never_appear_in_text_or_json_output(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hook_tok = "hook-secret-abcdef1234567890abcdef123456"
    proxy_url = "http://user:s3cr3tpass@127.0.0.1:7890/sub?auth=1"
    webhook_url = "https://x.example/hook/abc?key=zzz"

    env["cfg"].proxy = proxy_url
    env["kwargs"]["resolve_proxy_fn"] = lambda _cfg: proxy_url
    env["kwargs"]["proxy_listening_fn"] = lambda _url: True
    env["kwargs"]["load_hook_token"] = lambda: hook_tok
    env["api"].webhook = {"url": webhook_url}
    env["api"].chat = {
        "id": -1001,
        "type": "supergroup",
        "title": f"Dev {TOKEN} {hook_tok} Room",
        "is_forum": True,
    }

    real_run = doctor.run_checks
    monkeypatch.setattr(
        doctor,
        "run_checks",
        lambda *, push=False, task_name=doctor.TASK_NAME: real_run(push=push, task_name=task_name, **env["kwargs"]),
    )

    # Text output
    assert cli.main(["doctor"]) == doctor.EXIT_ERROR
    text_out = capsys.readouterr().out
    # JSON output
    assert cli.main(["doctor", "--json"]) == doctor.EXIT_ERROR
    json_out = capsys.readouterr().out
    parsed = json.loads(json_out)
    by_id = _by_id(parsed)

    assert by_id["proxy"]["level"] == "ok"
    assert "http://127.0.0.1:7890" in by_id["proxy"]["message"]
    assert by_id["webhook"]["level"] == "error"
    assert "https://x.example" in by_id["webhook"]["message"]
    assert by_id["group"]["level"] == "ok"

    for output in (text_out, json_out):
        for forbidden in (
            "s3cr3tpass",
            "user:s3cr3tpass",
            "http://user:",
            "hook/abc",
            "key=zzz",
            "zzz",
            TOKEN,
            TOKEN.split(":")[1],
            hook_tok,
        ):
            assert forbidden not in output, forbidden

    # Also verify non-listening configured proxy and auto-detected proxy hide credentials.
    env["kwargs"]["proxy_listening_fn"] = lambda _url: False
    warn_res = _by_id(real_run(**env["kwargs"]))
    assert "http://127.0.0.1:7890" in warn_res["proxy"]["message"]
    assert "s3cr3tpass" not in warn_res["proxy"]["message"] and "user:" not in warn_res["proxy"]["message"]

    env["cfg"].proxy = None
    auto_res = _by_id(real_run(**env["kwargs"]))
    assert "http://127.0.0.1:7890" in auto_res["proxy"]["message"]
    assert "s3cr3tpass" not in auto_res["proxy"]["message"] and "user:" not in auto_res["proxy"]["message"]

    # Ensure fix hint text like "verify the token: python ..." is not mangled by scrubbing,
    # and bare proxy user:password (>=8-char password) does not leak the username either.
    env["api"].me = TelegramError(f"connect via {proxy_url} (auth user:s3cr3tpass) failed with {TOKEN}")
    with i18n.use("en"):
        err_res = _by_id(real_run(**env["kwargs"]))
    assert "set-token" in err_res["telegram"]["fix"]
    assert "verify the token:" in err_res["telegram"]["fix"]
    assert "python" in err_res["telegram"]["fix"]
    assert "s3cr3tpass" not in err_res["telegram"]["message"]
    assert "user:" not in err_res["telegram"]["message"]
    assert TOKEN not in err_res["telegram"]["message"]

    # Non-ASCII punctuation before an @mention after a URL must not be eaten as URI userinfo.
    env["api"].me = {"id": 900, "username": "pc1_bot", "is_bot": True}
    env["api"].chat = {
        "id": -1001,
        "type": "supergroup",
        "title": "Team http://example.com\uff08@alice\uff09",
        "is_forum": True,
    }
    res_mention = _by_id(real_run(**env["kwargs"]))
    assert "http://example.com\uff08@alice\uff09" in res_mention["group"]["message"]


def test_path_comparison_alias_and_pip_exe_rejection(env: dict[str, Any], tmp_path: Path) -> None:
    import os

    pip_exe = env["scripts"] / "pip.exe"
    pip_exe.write_bytes(b"")

    # pip.exe in the SAME Scripts dir must fail both task and hooks checks.
    env["kwargs"]["task_query_fn"] = lambda _name: _task_xml(str(pip_exe))
    hooks_install.install(
        claude_home=env["claude_dir"],
        pythonw=pip_exe,
        port=env["cfg"].hook_port,
        token="hook-token-1234567890abcdef1234567890",
    )
    bad = _by_id(doctor.run_checks(**env["kwargs"]))
    assert bad["task"]["level"] == "error"
    assert bad["hooks"]["level"] == "error"

    # Existing-path alias (Windows junction + case/trailing separator) must pass task, bridge, hooks.
    alias_scripts = env["scripts"]
    if os.name == "nt":
        import _winapi

        junction = tmp_path / "scripts-junction"
        _winapi.CreateJunction(str(env["scripts"]), str(junction))
        alias_scripts = junction

    alias_pythonw = alias_scripts / "pythonw.exe"
    env["kwargs"]["task_query_fn"] = lambda _name: _task_xml(str(alias_pythonw).upper())
    env["bridge_status"]["python_dir"] = str(alias_scripts) + os.sep
    hooks_install.install(
        claude_home=env["claude_dir"],
        pythonw=alias_pythonw,
        port=env["cfg"].hook_port,
        token="hook-token-1234567890abcdef1234567890",
    )
    good = _by_id(doctor.run_checks(**env["kwargs"]))
    assert good["task"]["level"] == "ok"
    assert good["bridge"]["level"] == "ok"
    assert good["hooks"]["level"] == "ok"


def test_bridge_probe_reports_port_taken_on_non_http_listener(env: dict[str, Any]) -> None:
    import socket
    import threading

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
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
                    conn.sendall(b"GARBAGE-NON-HTTP-REPLY\r\n")
                except OSError:
                    pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        env["cfg"].hook_port = port
        env["kwargs"]["running_status_fn"] = lambda c: cli.running_status(c, timeout=2.0)
        env["kwargs"]["port_listening_fn"] = doctor._port_listening
        res = _by_id(doctor.run_checks(**env["kwargs"]))
        assert res["bridge"]["level"] == "error"
        assert str(port) in res["bridge"]["message"]
        assert "hook_port" in res["bridge"]["fix"]
    finally:
        stop.set()
        server.close()
        thread.join(timeout=2)


def test_custom_task_name_query_and_fix_hints(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    queried: list[str] = []

    def query(name: str) -> str | None:
        queried.append(name)
        return None

    env["kwargs"]["task_query_fn"] = query
    env["kwargs"]["running_status_fn"] = lambda _cfg: None
    results = _by_id(doctor.run_checks(task_name="Custom-Bridge", **env["kwargs"]))
    assert queried == ["Custom-Bridge"]
    assert results["task"]["level"] == "error"
    assert "Custom-Bridge" in results["task"]["message"]
    assert "Custom-Bridge" in results["task"]["fix"]
    assert "Custom-Bridge" in results["bridge"]["fix"]

    # Standalone distribution command appends -TaskName NAME (quoted when needed).
    monkeypatch.setattr(
        distribution,
        "RESTART_COMMAND",
        r"powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Action Install",
    )
    res_standalone = _by_id(doctor.run_checks(task_name="Custom-Bridge", **env["kwargs"]))
    assert "-TaskName Custom-Bridge" in res_standalone["task"]["fix"]
    assert "-TaskName Custom-Bridge" in res_standalone["bridge"]["fix"]

    res_spaced = _by_id(doctor.run_checks(task_name="My Bridge", **env["kwargs"]))
    assert "-TaskName 'My Bridge'" in res_spaced["task"]["fix"]

    # CLI flag --task-name forwards to doctor.run_checks.
    seen: list[str] = []

    def fake_run(*, push: bool = False, task_name: str = doctor.TASK_NAME) -> list[dict[str, str]]:
        seen.append(task_name)
        return [{"id": "task", "level": "ok", "message": task_name, "fix": ""}]

    monkeypatch.setattr(doctor, "run_checks", fake_run)
    assert cli.main(["doctor", "--task-name", "Alt-Task", "--json"]) == 0
    assert seen == ["Alt-Task"]
    assert json.loads(capsys.readouterr().out)[0]["message"] == "Alt-Task"


def test_claude_cli_uses_find_claude_exe_not_shutil_which(
    env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    shim_dir = tmp_path / "shim-bin"
    shim_dir.mkdir()
    shim = shim_dir / "claude.cmd"
    shim.write_text("@echo off\r\n", encoding="utf-8")

    monkeypatch.setenv("PATH", str(shim_dir))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty-local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty-roaming"))
    assert shutil.which("claude") is not None

    kwargs = dict(env["kwargs"])
    kwargs.pop("claude_exe_fn")

    # Default doctor detection ignores claude.cmd shim (matches /new -> headless.find_claude_exe).
    res = _by_id(doctor.run_checks(**kwargs))
    assert res["agents"]["level"] == "warn"

    # Explicit claude_exe pointing to .cmd shim also warns.
    env["cfg"].claude_exe = str(shim)
    assert _by_id(doctor.run_checks(**kwargs))["agents"]["level"] == "warn"

    # Explicit claude_exe pointing to a real .exe passes.
    real_exe = tmp_path / "real" / "claude.exe"
    real_exe.parent.mkdir()
    real_exe.write_bytes(b"MZ")
    env["cfg"].claude_exe = str(real_exe)
    assert _by_id(doctor.run_checks(**kwargs))["agents"]["level"] == "ok"


@pytest.mark.parametrize("bad_webhook", [None, [], "ok", 123, {"url": 999}])
def test_non_dict_webhook_warns(env: dict[str, Any], bad_webhook: Any) -> None:
    env["api"].webhook = bad_webhook
    results = doctor.run_checks(**env["kwargs"])
    assert _by_id(results)["webhook"]["level"] == "warn"
    assert doctor.exit_code(results) == doctor.EXIT_WARN


@pytest.mark.parametrize("bad_poll", ["not-a-number", True, False, [], {}, float("nan"), float("inf")])
def test_non_numeric_last_poll_ok_at_warns(env: dict[str, Any], bad_poll: Any) -> None:
    env["bridge_status"]["last_poll_ok_at"] = bad_poll
    results = doctor.run_checks(**env["kwargs"])
    assert _by_id(results)["bridge"]["level"] == "warn"
    assert doctor.exit_code(results) == doctor.EXIT_WARN


def test_config_and_state_oserror_produce_error_items_and_complete_json(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1) Config.load raising PermissionError -> error item, full report and --json still complete.
    def deny_config(*_a: Any, **_k: Any) -> Config:
        raise PermissionError("access denied to config.json")

    monkeypatch.setattr(Config, "load", classmethod(deny_config))
    base_kwargs = {k: v for k, v in env["kwargs"].items() if k != "cfg"}
    real_run = doctor.run_checks
    monkeypatch.setattr(
        doctor,
        "run_checks",
        lambda *, push=False, task_name=doctor.TASK_NAME: real_run(push=push, task_name=task_name, **base_kwargs),
    )
    assert cli.main(["doctor", "--json"]) == doctor.EXIT_ERROR
    parsed_cfg = json.loads(capsys.readouterr().out)
    cfg_by_id = _by_id(parsed_cfg)
    assert cfg_by_id["config"]["level"] == "error"
    assert cfg_by_id["config"]["fix"]
    assert "python" in cfg_by_id and "agents" in cfg_by_id

    # 2) state.json raising PermissionError -> error item, full report and --json still complete.
    monkeypatch.setattr(Config, "load", classmethod(lambda cls, *a, **k: env["cfg"]))

    def deny_state() -> dict[str, Any] | None:
        raise PermissionError("access denied to state.json")

    state_kwargs = dict(env["kwargs"], state_reader_fn=deny_state)
    monkeypatch.setattr(
        doctor,
        "run_checks",
        lambda *, push=False, task_name=doctor.TASK_NAME: real_run(push=push, task_name=task_name, **state_kwargs),
    )
    assert cli.main(["doctor", "--json"]) == doctor.EXIT_ERROR
    parsed_state = json.loads(capsys.readouterr().out)
    state_by_id = _by_id(parsed_state)
    assert state_by_id["state"]["level"] == "error"
    assert state_by_id["state"]["fix"]
    assert "bridge" in state_by_id and "agents" in state_by_id


def test_dynamic_scrub_short_encoded_proxy_and_intact_fix_commands(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_run = doctor.run_checks

    # 1) Short percent-encoded proxy password (4 decoded chars) + lock reason with both raw and encoded forms.
    proxy_url = "http://qa:p%40ss@127.0.0.1:7890"
    env["cfg"].proxy = proxy_url
    env["kwargs"]["resolve_proxy_fn"] = lambda _cfg: proxy_url
    env["kwargs"]["proxy_listening_fn"] = lambda _url: True
    env["bridge_status"]["locked"] = True
    env["bridge_status"]["locked_reason"] = (
        "auth failed: password=p@ss and password=p%40ss; raw p@ss / p%40ss for qa (extra password=other99)"
    )

    monkeypatch.setattr(
        doctor,
        "run_checks",
        lambda *, push=False, task_name=doctor.TASK_NAME: real_run(push=push, task_name=task_name, **env["kwargs"]),
    )
    assert cli.main(["doctor"]) == doctor.EXIT_WARN
    text_out = capsys.readouterr().out
    assert cli.main(["doctor", "--json"]) == doctor.EXIT_WARN
    json_out = capsys.readouterr().out
    parsed = _by_id(json.loads(json_out))

    assert parsed["bridge"]["level"] == "warn"
    for output in (text_out, json_out):
        for forbidden in ("p@ss", "p%40ss", "qa:p%40ss", "qa:p@ss", "other99"):
            assert forbidden not in output, forbidden
    assert "qa" not in parsed["bridge"]["message"]

    # 2) Proxy password matching module name ("tgbridge") or subcommand ("set-token") must never mangle
    # fixed command templates in fix hints, while still scrubbing dynamic values like lock reason.
    for pwd in ("tgbridge", "set-token"):
        pw_proxy = f"http://qa:{pwd}@127.0.0.1:7890"
        env["cfg"].proxy = pw_proxy
        env["kwargs"]["resolve_proxy_fn"] = lambda _cfg, u=pw_proxy: u
        env["bridge_status"]["locked"] = True
        env["bridge_status"]["locked_reason"] = f"leak {pwd} in dynamic reason"
        env["kwargs"]["load_token"] = lambda: None

        with i18n.use("en"):
            res_missing_tok = _by_id(real_run(**env["kwargs"]))
        assert res_missing_tok["token"]["level"] == "error"
        assert res_missing_tok["token"]["fix"] == ".\\.venv\\Scripts\\python.exe -m agent_telegram set-token"
        assert pwd not in res_missing_tok["bridge"]["message"]

        env["kwargs"]["load_token"] = lambda: TOKEN
        env["api"].me = TelegramError(f"proxy error with {pwd}")
        with i18n.use("en"):
            res_tg_err = _by_id(real_run(**env["kwargs"]))
        assert res_tg_err["telegram"]["level"] == "error"
        assert ".\\.venv\\Scripts\\python.exe -m agent_telegram set-token" in res_tg_err["telegram"]["fix"]
        assert pwd not in res_tg_err["telegram"]["message"]

    # 3) Single-character proxy password is scrubbed from dynamic values without touching fixed prose.
    one_char_proxy = "http://u:x@127.0.0.1:7890"
    env["cfg"].proxy = one_char_proxy
    env["kwargs"]["resolve_proxy_fn"] = lambda _cfg: one_char_proxy
    env["kwargs"]["proxy_listening_fn"] = lambda _url: False
    env["api"].me = {"id": 900, "username": "pc1_bot", "is_bot": True}
    env["bridge_status"]["locked"] = True
    env["bridge_status"]["locked_reason"] = "secret x leaked"
    with i18n.use("en"):
        res_one = _by_id(real_run(**env["kwargs"]))
    assert "x" not in res_one["bridge"]["message"]
    assert "proxy" in res_one["proxy"]["message"]
    assert "proxy" in res_one["proxy"]["fix"]


def test_bridge_missing_python_dir_reports_only_older_version_warn(env: dict[str, Any]) -> None:
    env["bridge_status"].pop("python_dir", None)
    env["bridge_status"].pop("last_poll_ok_at", None)
    env["bridge_status"]["started_at"] = env["now"][0] - 3600.0

    with i18n.use("en"):
        results = doctor.run_checks(**env["kwargs"])
    item = _by_id(results)["bridge"]
    assert item["level"] == "warn"
    assert item["message"] == "older bridge version running; restart to load this version"
    assert "no successful getUpdates since start" not in item["message"]
    assert item["fix"] == doctor._restart_command()
    assert doctor.exit_code(results) == doctor.EXIT_WARN


def test_bridge_deduplicates_shared_restart_command_across_subproblems(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Wrong version (need_restart) + stale poll -> restart command appears only once.
    env["bridge_status"]["version"] = "0"
    env["bridge_status"]["last_poll_ok_at"] = env["now"][0] - 300.0
    restart_cmd = doctor._restart_command()
    with i18n.use("en"):
        item = _by_id(doctor.run_checks(**env["kwargs"]))["bridge"]
    assert item["level"] == "error"
    assert item["fix"].count(restart_cmd) == 1
    assert "bridge.log" in item["fix"]

    # Standalone command where install_cmd == restart_cmd: wrong dir + stale poll -> command appears once.
    standalone_cmd = r"powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Action Install"
    monkeypatch.setattr(distribution, "RESTART_COMMAND", standalone_cmd)
    env["bridge_status"]["version"] = bridge_module.VERSION
    env["bridge_status"]["python_dir"] = r"C:\proj\old\.venv\Scripts"
    with i18n.use("en"):
        item_standalone = _by_id(doctor.run_checks(**env["kwargs"]))["bridge"]
    assert item_standalone["level"] == "error"
    assert item_standalone["fix"].count(standalone_cmd) == 1
    assert "bridge.log" in item_standalone["fix"]


def test_remote_actions_doctor_check_lists_enabled_and_warns_when_new_lacks_claude_cli(
    env: dict[str, Any]
) -> None:
    env["cfg"].remote_actions = ["answer", "approve", "send", "stop", "new"]
    env["bridge_status"]["remote_actions"] = list(env["cfg"].remote_actions)
    with i18n.use("en"):
        ok_item = _by_id(doctor.run_checks(**env["kwargs"]))["remote_actions"]
    assert ok_item["level"] == "ok" and ok_item["fix"] == ""
    assert "answer, approve, send, stop, new" in ok_item["message"]

    # Empty remote_actions still reports ok with "none" when the running bridge matches.
    env["cfg"].remote_actions = []
    env["bridge_status"]["remote_actions"] = []
    with i18n.use("en"):
        empty_item = _by_id(doctor.run_checks(**env["kwargs"]))["remote_actions"]
    assert empty_item["level"] == "ok" and "none" in empty_item["message"]

    # new enabled + claude_enabled=True + Claude CLI missing -> warn with fix.
    env["cfg"].remote_actions = ["answer", "approve", "send", "stop", "new"]
    env["bridge_status"]["remote_actions"] = list(env["cfg"].remote_actions)
    env["kwargs"]["claude_exe_fn"] = lambda _configured: None
    with i18n.use("en"):
        warn_res = doctor.run_checks(**env["kwargs"])
    warn_item = _by_id(warn_res)["remote_actions"]
    assert warn_item["level"] == "warn"
    assert "new" in warn_item["message"] and "Claude CLI" in warn_item["message"]
    assert 'config set remote_actions "answer,approve,send,stop"' in warn_item["fix"]
    assert "[" not in warn_item["fix"] and "]" not in warn_item["fix"]
    assert doctor.exit_code(warn_res) == doctor.EXIT_WARN

    # new disabled + claude_enabled=True + Claude CLI missing -> remote_actions stays ok.
    env["cfg"].remote_actions = ["answer", "approve", "send", "stop"]
    env["bridge_status"]["remote_actions"] = list(env["cfg"].remote_actions)
    with i18n.use("en"):
        no_new_item = _by_id(doctor.run_checks(**env["kwargs"]))["remote_actions"]
    assert no_new_item["level"] == "ok" and "new" not in no_new_item["message"]

    # new enabled + claude_enabled=False + Claude CLI missing -> remote_actions stays ok.
    env["cfg"].remote_actions = ["answer", "new"]
    env["bridge_status"]["remote_actions"] = list(env["cfg"].remote_actions)
    env["cfg"].claude_enabled = False
    with i18n.use("en"):
        claude_off_item = _by_id(doctor.run_checks(**env["kwargs"]))["remote_actions"]
    assert claude_off_item["level"] == "ok"


def test_remote_actions_doctor_warns_on_running_bridge_mismatch(env: dict[str, Any]) -> None:
    env["cfg"].remote_actions = ["answer", "approve"]
    env["bridge_status"]["remote_actions"] = ["answer", "approve", "send", "stop", "new"]
    with i18n.use("en"):
        res = doctor.run_checks(**env["kwargs"])
    item = _by_id(res)["remote_actions"]
    assert item["level"] == "warn"
    assert "Enabled: answer, approve" in item["message"]
    assert "running bridge uses answer, approve, send, stop, new; saved config says answer, approve" in item["message"]
    assert doctor._restart_command() in item["fix"]
    assert doctor.exit_code(res) == doctor.EXIT_WARN

    # Running bridge matching saved config -> ok.
    env["bridge_status"]["remote_actions"] = ["approve", "answer"]
    with i18n.use("en"):
        ok_res = _by_id(doctor.run_checks(**env["kwargs"]))["remote_actions"]
    assert ok_res["level"] == "ok" and ok_res["fix"] == ""

    # Running bridge reporting empty list while saved config enables answer -> warns with none.
    env["cfg"].remote_actions = ["answer"]
    env["bridge_status"]["remote_actions"] = []
    with i18n.use("en"):
        empty_res = _by_id(doctor.run_checks(**env["kwargs"]))["remote_actions"]
    assert empty_res["level"] == "warn"
    assert "running bridge uses none; saved config says answer" in empty_res["message"]

    # Running bridge predating live remote_actions (no key in GET /status) -> warns with restart command.
    env["bridge_status"].pop("remote_actions", None)
    with i18n.use("en"):
        older_res = doctor.run_checks(**env["kwargs"])
    older_item = _by_id(older_res)["remote_actions"]
    restart_cmd = doctor._restart_command()
    assert older_item["level"] == "warn"
    assert (
        f"running bridge does not apply remote_actions changes live (older version); restart: {restart_cmd}"
        in older_item["message"]
    )
    assert restart_cmd in older_item["fix"]
    assert doctor.exit_code(older_res) == doctor.EXIT_WARN

    # Custom task name is forwarded into the older-bridge restart command.
    with i18n.use("en"):
        custom_older = doctor._check_remote_actions(
            env["cfg"], lambda _exe: Path("claude.exe"), env["bridge_status"], task_name="Custom-Bridge"
        )
        custom_cmd = doctor._restart_command("Custom-Bridge")
    assert custom_older["level"] == "warn"
    assert custom_cmd in custom_older["message"] and custom_cmd in custom_older["fix"]

    # When no bridge is running (status is None), remote_actions reports ok.
    env["kwargs"]["running_status_fn"] = lambda _cfg: None
    with i18n.use("en"):
        stopped_item = _by_id(doctor.run_checks(**env["kwargs"]))["remote_actions"]
    assert stopped_item["level"] == "ok" and stopped_item["fix"] == ""
