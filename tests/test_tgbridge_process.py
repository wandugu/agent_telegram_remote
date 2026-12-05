"""Subprocess lifecycle and failure-recovery tests for tgbridge against FakeTelegramServer.

Every test runs the real bridge CLI (`python -B -m agent_telegram.tgbridge run`) as a
child process completely isolated to ``tmp_path``, talking only to the local loopback
``FakeTelegramServer`` via ``TGBRIDGE_API_BASE``. No test ever touches real Telegram,
real agent homes, or the real var directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, IO

import pytest

from agent_telegram import settings
from agent_telegram.tgbridge import bridge as bridge_module
from agent_telegram.tgbridge import cli, hooks_install
from agent_telegram.tgbridge import config as config_module
from agent_telegram.tgbridge.config import Config
from fake_telegram import FakeTelegramServer

pytestmark = [
    pytest.mark.process,
    pytest.mark.skipif(sys.platform != "win32", reason="DPAPI and Windows hook-server process tests require Windows"),
]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SRC_ROOT = Path(config_module.__file__).resolve().parents[2]

FAKE_TOKEN = "900001:AAFakeTestTokenForProcessSuite0123456789"
CHAT_ID = -1001234567890
OWNER_ID = 42001
MACHINE_NAME = "proc-test"

_PROXY_ENV_VARS = (
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
    "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
)
_STRIP_ENV_PREFIXES = ("AGENT_TG_", "AGENT_TG_", "TGBRIDGE_", "CODEX_WATCH_")
_STRIP_ENV_EXACT = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "PI_SESSION_ID", "DSH_SESSION_ID")


def _default_var_dir_without_override() -> Path:
    saved = os.environ.pop("AGENT_TG_VAR_DIR", None)
    try:
        return settings.var_dir()
    finally:
        if saved is not None:
            os.environ["AGENT_TG_VAR_DIR"] = saved


# Captured at import time, before conftest.py's function-scoped isolated_var runs.
_REAL_GUARD_PATHS: tuple[Path, ...] = tuple(
    dict.fromkeys(
        (
            Path.home() / ".claude" / "settings.json",
            config_module.claude_home() / "settings.json",
            config_module.config_path(),
            _default_var_dir_without_override() / "tgbridge" / config_module.CONFIG_FILE,
        )
    )
)


def _file_digest(path: Path) -> tuple[bool, str | None]:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return False, None
    return True, hashlib.sha256(data).hexdigest()


@pytest.fixture(scope="module", autouse=True)
def _guard_real_files():
    """Read-only guard: real ~/.claude/settings.json and real tgbridge config.json must never change."""

    before = {path: _file_digest(path) for path in _REAL_GUARD_PATHS}
    yield
    after = {path: _file_digest(path) for path in _REAL_GUARD_PATHS}
    for path in _REAL_GUARD_PATHS:
        assert after[path] == before[path], f"Real file changed during process tests: {path}"


def _free_port(exclude: set[int] | None = None) -> int:
    blocked = exclude or set()
    held: list[socket.socket] = []
    try:
        for _ in range(10):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
            if port not in blocked:
                sock.close()
                return port
            held.append(sock)
        raise RuntimeError(f"Could not allocate a free port outside {sorted(blocked)}")
    finally:
        for sock in held:
            sock.close()


def _wait_port_free(port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(("127.0.0.1", port))
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Port 127.0.0.1:{port} did not become free within {timeout}s") from None
            time.sleep(0.05)
        finally:
            sock.close()


@dataclass
class _IsolatedEnv:
    root: Path
    var_dir: Path
    log_dir: Path
    claude_dir: Path
    codex_dir: Path
    hook_port: int
    env: dict[str, str]
    cfg: Config

    @property
    def state_path(self) -> Path:
        return self.var_dir / "tgbridge" / "state.json"

    @property
    def bridge_log_path(self) -> Path:
        return self.log_dir / "bridge.log"

    def read_state(self) -> dict[str, Any] | None:
        raw = config_module._read_bytes(self.state_path)
        if raw is None:
            return None
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def diagnostics(self, stdio_path: Path | None = None) -> str:
        parts: list[str] = []
        if stdio_path is not None and stdio_path.is_file():
            text = stdio_path.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                parts.append(f"stdio:\n{text[-2000:]}")
        if self.bridge_log_path.is_file():
            text = self.bridge_log_path.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                parts.append(f"bridge.log:\n{text[-2000:]}")
        return "\n".join(parts) or "(no logs)"


def _setup_isolated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    api_base: str,
    hook_port: int | None = None,
    with_token: bool = True,
    bound: bool = True,
) -> _IsolatedEnv:
    var_dir = tmp_path / "var"
    log_dir = tmp_path / "logs"
    home_dir = tmp_path / "home"
    appdata_dir = tmp_path / "appdata"
    localappdata_dir = tmp_path / "localappdata"
    claude_dir = tmp_path / "claude"
    codex_dir = tmp_path / "codex"
    gemini_dir = tmp_path / "gemini"
    pi_dir = tmp_path / "pi"
    dsh_dir = tmp_path / "dsh"
    codex_watch_logs = tmp_path / "codex-watch-logs"

    for directory in (
        var_dir, log_dir, home_dir, appdata_dir, localappdata_dir,
        claude_dir, codex_dir, gemini_dir, pi_dir, dsh_dir, codex_watch_logs,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    port = _free_port() if hook_port is None else hook_port
    dead_proxy_port = _free_port(exclude={port})

    # Seed var dir with the existing config helpers under monkeypatched env.
    monkeypatch.setenv("AGENT_TG_VAR_DIR", str(var_dir))
    monkeypatch.setenv("TGBRIDGE_LOG_DIR", str(log_dir))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    config_module.ensure_dirs()
    if with_token:
        config_module.save_bot_token(FAKE_TOKEN)
    cfg = Config(
        machine=MACHINE_NAME,
        chat_id=CHAT_ID if bound else None,
        allowed_user_ids=[OWNER_ID] if bound else [],
        bot_username="fake_test_bot",
        # Independent network guard: explicit proxy is used as-is by resolve_proxy (no probing).
        # With R1, an accepted loopback TGBRIDGE_API_BASE ignores this proxy and connects directly
        # to FakeTelegramServer; if the override were ever ignored, the child would hit this closed
        # loopback port instead of contacting api.telegram.org.
        proxy=f"http://127.0.0.1:{dead_proxy_port}",
        hook_port=port,
        codex_enabled=False,
        codex_remote_enabled=False,
        claude_enabled=False,
        antigravity_enabled=False,
        antigravity_home=str(gemini_dir),
        pi_enabled=False,
        pi_home=str(pi_dir),
        dsh_enabled=False,
        dsh_home=str(dsh_dir),
        quota_enabled=False,
        roots=[str(tmp_path)],
    )
    cfg.save()

    env = dict(os.environ)
    for name in _PROXY_ENV_VARS:
        env.pop(name, None)
    for name in tuple(env):
        if name.startswith(_STRIP_ENV_PREFIXES) or name in _STRIP_ENV_EXACT:
            env.pop(name, None)
    existing_pythonpath = env.get("PYTHONPATH", "")
    pythonpath_parts = [str(_SRC_ROOT)] + ([existing_pythonpath] if existing_pythonpath else [])
    env.update(
        {
            "AGENT_TG_VAR_DIR": str(var_dir),
            "TGBRIDGE_LOG_DIR": str(log_dir),
            "CODEX_WATCH_LOG_DIR": str(codex_watch_logs),
            "TGBRIDGE_API_BASE": api_base,
            "USERPROFILE": str(home_dir),
            "HOME": str(home_dir),
            "APPDATA": str(appdata_dir),
            "LOCALAPPDATA": str(localappdata_dir),
            "CLAUDE_CONFIG_DIR": str(claude_dir),
            "CODEX_HOME": str(codex_dir),
            "AGENT_TG_ANTIGRAVITY_HOME": str(gemini_dir),
            "AGENT_CONTEXT_CLAUDE_HOME": str(claude_dir),
            "AGENT_CONTEXT_CODEX_HOME": str(codex_dir),
            "AGENT_CONTEXT_GEMINI_HOME": str(gemini_dir),
            "AGENT_CONTEXT_PI_HOME": str(pi_dir),
            "AGENT_CONTEXT_DSH_HOME": str(dsh_dir),
            "PI_CODING_AGENT_DIR": str(pi_dir),
            "PI_CONFIG_DIR": str(pi_dir),
            "DSH_HOME": str(dsh_dir),
            "DSH_CONFIG_DIR": str(dsh_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONPATH": os.pathsep.join(pythonpath_parts),
        }
    )
    return _IsolatedEnv(
        root=tmp_path,
        var_dir=var_dir,
        log_dir=log_dir,
        claude_dir=claude_dir,
        codex_dir=codex_dir,
        hook_port=port,
        env=env,
        cfg=cfg,
    )


class _BridgeProcess:
    """Managed tgbridge subprocess that always terminates and frees its port on close."""

    def __init__(self, iso: _IsolatedEnv, *, label: str = "run", wait_port: bool = True) -> None:
        self.iso = iso
        self.stdio_path = iso.root / f"bridge-{label}.stdio.log"
        self._wait_port = wait_port
        self._stdio: IO[str] | None = None
        self.proc: subprocess.Popen[str] | None = None

    def start(self) -> _BridgeProcess:
        self._stdio = self.stdio_path.open("w", encoding="utf-8", errors="replace")
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "agent_telegram.tgbridge", "run"],
            cwd=str(self.iso.root),
            env=self.iso.env,
            stdin=subprocess.DEVNULL,
            stdout=self._stdio,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_NO_WINDOW,
        )
        return self

    def kill(self) -> None:
        proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10.0)

    def close(self) -> None:
        try:
            self.kill()
        finally:
            if self._stdio is not None:
                self._stdio.close()
                self._stdio = None
            if self._wait_port:
                _wait_port_free(self.iso.hook_port)

    def __enter__(self) -> _BridgeProcess:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 15.0,
    interval: float = 0.05,
    description: str = "condition",
    proc: _BridgeProcess | None = None,
) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if proc is not None and proc.proc is not None and proc.proc.poll() is not None:
            raise AssertionError(
                f"Bridge exited prematurely (code {proc.proc.returncode}) while waiting for {description}.\n"
                + proc.iso.diagnostics(proc.stdio_path)
            )
        if time.monotonic() >= deadline:
            diag = proc.iso.diagnostics(proc.stdio_path) if proc is not None else ""
            raise TimeoutError(f"Timed out after {timeout}s waiting for {description}.\n{diag}")
        time.sleep(interval)


def _seed_foreign_settings(iso: _IsolatedEnv) -> dict[str, Any]:
    """Write settings.json with an unrelated top-level setting and a foreign hook on another event."""

    expected: dict[str, Any] = {
        "theme": "dark",
        "customPreference": {"nested": [1, 2, 3]},
        "hooks": {
            "Notification": [
                {
                    "matcher": "idle_prompt",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "echo foreign-hook-preserved",
                            "timeout": 10,
                        }
                    ],
                }
            ]
        },
    }
    hooks_install.settings_path(iso.claude_dir).write_text(
        json.dumps(expected, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return expected


def _install_dummy_hooks(iso: _IsolatedEnv, *, pythonw_dir_name: str = "old-venv") -> Path:
    old_dir = iso.root / pythonw_dir_name / "Scripts"
    old_dir.mkdir(parents=True, exist_ok=True)
    old_pythonw = old_dir / "pythonw.exe"
    old_pythonw.write_bytes(b"")
    hooks_install.install(
        claude_home=iso.claude_dir,
        pythonw=old_pythonw,
        port=iso.hook_port,
        token="preinstalled-hook-token-0123456789abcdef",
        include_http=True,
    )
    return old_pythonw


# -- Scenario a: Normal start + hook self-heal + dead-proxy bypass ------------------------


def test_process_normal_start_serves_status_rewrites_hooks_and_polls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with FakeTelegramServer(chat_id=CHAT_ID, owner_id=OWNER_ID) as server:
        iso = _setup_isolated(tmp_path, monkeypatch, api_base=server.url)
        old_pythonw = _install_dummy_hooks(iso)
        before_hooks = hooks_install.status(claude_home=iso.claude_dir)
        assert before_hooks["commands"] == [str(old_pythonw)]

        with _BridgeProcess(iso) as child:
            status = _wait_until(
                lambda: cli.running_status_on_port(iso.hook_port, timeout=1.0),
                timeout=15.0,
                description="GET /status on hook port",
                proc=child,
            )
            assert status["service"] == "tgbridge"
            assert status["version"] == bridge_module.VERSION
            assert hooks_install.same_path(status["python_dir"], Path(sys.executable).parent)
            assert status["remote_actions"] == list(iso.cfg.remote_actions)
            assert status["proxy"] == iso.cfg.proxy

            expected_pythonw = hooks_install.default_pythonw()

            def hooks_rewritten() -> dict[str, Any] | None:
                snap = hooks_install.status(claude_home=iso.claude_dir)
                cmds = snap.get("commands") or []
                if len(cmds) == 1 and hooks_install.same_path(cmds[0], expected_pythonw):
                    return snap
                return None

            after_hooks = _wait_until(
                hooks_rewritten,
                timeout=15.0,
                description="hooks rewritten to current pythonw",
                proc=child,
            )
            assert after_hooks["installed"] is True
            assert after_hooks["http_installed"] is True
            assert after_hooks["ports"] == [iso.hook_port]

            # Reaching FakeTelegramServer despite the dead proxy proves R1 in a real process.
            get_me_calls = server.wait_for_call("getMe", timeout=15.0)
            assert len(get_me_calls) >= 1
            server.wait_for_call("getUpdates", timeout=15.0)

        if iso.bridge_log_path.is_file():
            log_text = iso.bridge_log_path.read_text(encoding="utf-8", errors="replace")
            assert FAKE_TOKEN not in log_text
            assert FAKE_TOKEN.split(":", 1)[1] not in log_text


# -- Scenario b: Hook port already taken --------------------------------------------------


def test_process_exits_1_and_removes_hooks_when_hook_port_taken(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(5)
        taken_port = int(blocker.getsockname()[1])

        iso = _setup_isolated(tmp_path, monkeypatch, api_base="http://127.0.0.1:1", hook_port=taken_port)
        expected_settings = _seed_foreign_settings(iso)
        _install_dummy_hooks(iso)
        before_hooks = hooks_install.status(claude_home=iso.claude_dir)
        assert before_hooks["ours"]
        assert before_hooks["foreign"] == {"Notification": 1}

        with _BridgeProcess(iso, wait_port=False) as child:
            assert child.proc is not None
            rc = child.proc.wait(timeout=15.0)
            assert rc == 1, iso.diagnostics(child.stdio_path)

        settings_file = hooks_install.settings_path(iso.claude_dir)
        assert settings_file.is_file()
        assert json.loads(settings_file.read_text(encoding="utf-8")) == expected_settings
        after_hooks = hooks_install.status(claude_home=iso.claude_dir)
        assert after_hooks["ours"] == {}
        assert after_hooks["foreign"] == {"Notification": 1}
    finally:
        blocker.close()


# -- Scenario c: No token, or not bound ---------------------------------------------------


@pytest.mark.parametrize(
    ("with_token", "bound"),
    [
        pytest.param(False, True, id="no-token"),
        pytest.param(True, False, id="not-bound"),
    ],
)
def test_process_exits_0_and_removes_hooks_without_token_or_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_token: bool,
    bound: bool,
):
    iso = _setup_isolated(
        tmp_path,
        monkeypatch,
        api_base="http://127.0.0.1:1",
        with_token=with_token,
        bound=bound,
    )
    expected_settings = _seed_foreign_settings(iso)
    _install_dummy_hooks(iso)
    before_hooks = hooks_install.status(claude_home=iso.claude_dir)
    assert before_hooks["ours"]
    assert before_hooks["foreign"] == {"Notification": 1}

    with _BridgeProcess(iso, wait_port=False) as child:
        assert child.proc is not None
        rc = child.proc.wait(timeout=15.0)
        assert rc == 0, iso.diagnostics(child.stdio_path)

    settings_file = hooks_install.settings_path(iso.claude_dir)
    assert settings_file.is_file()
    assert json.loads(settings_file.read_text(encoding="utf-8")) == expected_settings
    after_hooks = hooks_install.status(claude_home=iso.claude_dir)
    assert after_hooks["ours"] == {}
    assert after_hooks["foreign"] == {"Notification": 1}


# -- Scenario d: Telegram down (dropped connections), then back ---------------------------


def test_process_survives_telegram_outage_and_replies_when_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with FakeTelegramServer(chat_id=CHAT_ID, owner_id=OWNER_ID) as server:
        # Keep the fake server bound and listening while dropping connections without a response,
        # exercising BotAPI's transport-error path without releasing the port.
        server.set_drop_connections(True)
        _uid, status_msg_id = server.queue_message("/status", update_id=200, message_id=401)
        iso = _setup_isolated(tmp_path, monkeypatch, api_base=server.url)

        with _BridgeProcess(iso) as child:
            # HookServer starts before bridge.run(), so /status answers while getMe retries.
            status = _wait_until(
                lambda: cli.running_status_on_port(iso.hook_port, timeout=1.0),
                timeout=15.0,
                description="GET /status while Telegram drops connections",
                proc=child,
            )
            assert status["bot"] is None

            dropped = server.wait_for_call(
                "getMe",
                predicate=lambda call: call.dropped,
                timeout=15.0,
            )
            assert len(dropped) >= 1
            assert child.proc is not None and child.proc.poll() is None, iso.diagnostics(child.stdio_path)
            still_down = cli.running_status_on_port(iso.hook_port, timeout=1.0)
            assert still_down is not None and still_down["bot"] is None

            # End the outage while keeping the exact same listening socket.
            server.set_drop_connections(False)

            replies = server.wait_for_call(
                "sendMessage",
                predicate=lambda call: (call.params.get("reply_parameters") or {}).get("message_id") == status_msg_id,
                timeout=25.0,
            )
            assert MACHINE_NAME in str(replies[0].params.get("text") or "")

            recovered = _wait_until(
                lambda: (
                    snap
                    if (snap := cli.running_status_on_port(iso.hook_port, timeout=1.0))
                    and snap.get("bot") == server.bot_username
                    and snap.get("last_poll_ok_at") is not None
                    else None
                ),
                timeout=15.0,
                description="recovered GET /status with bot username and poll timestamp",
                proc=child,
            )
            assert recovered["bot"] == server.bot_username


# -- Scenario e: Kill and restart without duplicate handling ------------------------------


def test_process_kill_and_restart_releases_lock_and_deduplicates_updates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    with FakeTelegramServer(chat_id=CHAT_ID, owner_id=OWNER_ID) as first_server:
        iso = _setup_isolated(tmp_path, monkeypatch, api_base=first_server.url)
        _uid1, msg_n = first_server.queue_message("/status", update_id=300, message_id=501)

        with _BridgeProcess(iso, label="first") as first:
            first_server.wait_for_call(
                "sendMessage",
                predicate=lambda call: (call.params.get("reply_parameters") or {}).get("message_id") == msg_n,
                timeout=15.0,
            )
            state_after_first = _wait_until(
                lambda: (
                    data
                    if (data := iso.read_state())
                    and data.get("update_offset", 0) >= 301
                    and 300 in (data.get("seen_updates") or [])
                    else None
                ),
                timeout=10.0,
                description="state.json recording update 300",
                proc=first,
            )
            assert state_after_first["update_offset"] == 301
            # Hard-kill simulates an abrupt crash while holding bridge.lock.
            first.kill()
            # Stop and close the old server right after #1 is killed.
            first_server.stop()

    replies_n_first = [
        call for call in first_server.sent_messages()
        if (call.params.get("reply_parameters") or {}).get("message_id") == msg_n
    ]
    assert len(replies_n_first) == 1

    # Give process #2 a fresh FakeTelegramServer on a new port while keeping the exact same var dir,
    # log dir, and hook port so no lingering request from process #1 can touch its calls or queue.
    fresh_server = FakeTelegramServer(chat_id=CHAT_ID, owner_id=OWNER_ID).start()
    if fresh_server.port == first_server.port:
        replacement = FakeTelegramServer(chat_id=CHAT_ID, owner_id=OWNER_ID).start()
        fresh_server.stop()
        fresh_server = replacement

    with fresh_server:
        assert fresh_server.port != first_server.port
        # Re-deliver update 300 (force_once tests seen_updates even past offset) alongside update 301.
        fresh_server.queue_message("/status", update_id=300, message_id=501, force_once=True)
        _uid2, msg_n1 = fresh_server.queue_message("/status", update_id=301, message_id=502)

        iso_restarted = _IsolatedEnv(
            root=iso.root,
            var_dir=iso.var_dir,
            log_dir=iso.log_dir,
            claude_dir=iso.claude_dir,
            codex_dir=iso.codex_dir,
            hook_port=iso.hook_port,
            env={**iso.env, "TGBRIDGE_API_BASE": fresh_server.url},
            cfg=iso.cfg,
        )

        with _BridgeProcess(iso_restarted, label="second") as second:
            # Starting and answering /status proves the single-instance lock was released.
            status = _wait_until(
                lambda: cli.running_status_on_port(iso_restarted.hook_port, timeout=1.0),
                timeout=15.0,
                description="restarted bridge GET /status",
                proc=second,
            )
            assert status["service"] == "tgbridge"

            replies_301 = fresh_server.wait_for_call(
                "sendMessage",
                predicate=lambda call: (call.params.get("reply_parameters") or {}).get("message_id") == msg_n1,
                timeout=15.0,
            )
            reply_301_at = replies_301[0].started_at

            # Wait for a later getUpdates call that started AFTER the reply to 301 (offset 302)
            # AND an extra 2 s grace so any wrongly re-dispatched 300 handler on the 4-worker
            # executor has time to land before counting.
            fresh_server.wait_for_call(
                "getUpdates",
                predicate=lambda call: call.params.get("offset") == 302 and call.started_at > reply_301_at,
                timeout=15.0,
            )
            time.sleep(2.0)

            fresh_polls = fresh_server.calls_for("getUpdates")
            assert fresh_polls
            assert fresh_polls[0].params.get("offset") == 301
            assert fresh_polls[0].returned_update_ids == (300, 301)

            replies_n_fresh = [
                call for call in fresh_server.sent_messages()
                if (call.params.get("reply_parameters") or {}).get("message_id") == msg_n
            ]
            replies_n1_fresh = [
                call for call in fresh_server.sent_messages()
                if (call.params.get("reply_parameters") or {}).get("message_id") == msg_n1
            ]
            assert len(replies_n_fresh) == 0
            assert len(replies_n_first) + len(replies_n_fresh) == 1
            assert len(replies_n1_fresh) == 1

            final_state = iso_restarted.read_state()
            assert final_state is not None
            assert final_state["update_offset"] == 302
            assert 300 in final_state["seen_updates"]
            assert 301 in final_state["seen_updates"]


# -- Scenario f: Two 409 Conflicts within 10 minutes lock writes --------------------------


def test_process_two_409_conflicts_lock_writes_in_state_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with FakeTelegramServer(chat_id=CHAT_ID, owner_id=OWNER_ID) as server:
        # Inject ONE conflict first so we can assert the unlocked intermediate state unconditionally.
        server.inject_conflict(1)
        iso = _setup_isolated(tmp_path, monkeypatch, api_base=server.url)

        with _BridgeProcess(iso) as child:
            server.wait_for_call("getUpdates", count=1, timeout=15.0)
            server.wait_for_call(
                "sendMessage",
                predicate=lambda call: "409" in str(call.params.get("text") or ""),
                timeout=15.0,
            )

            first_status = cli.running_status_on_port(iso.hook_port, timeout=2.0)
            assert first_status is not None
            assert first_status["locked"] is False
            first_state = iso.read_state()
            assert first_state is not None
            assert first_state["locked"] is False

            # Only now inject the second 409 within CONFLICT_CONFIRM_S (10 min) and assert locking.
            server.inject_conflict(1)

            locked_state = _wait_until(
                lambda: data if (data := iso.read_state()) and data.get("locked") is True else None,
                timeout=30.0,
                description="state.json locked=True after second 409 Conflict",
                proc=child,
            )
            assert locked_state["locked"] is True
            assert "409" in str(locked_state.get("locked_reason") or "")
            assert len(server.calls_for("getUpdates")) >= 2

            status = cli.running_status_on_port(iso.hook_port, timeout=2.0)
            assert status is not None and status["locked"] is True
