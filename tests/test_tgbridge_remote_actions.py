"""Per-action remote_actions gates (creation layer, execution layer, audit, status/help, config)."""

from __future__ import annotations

import json
import shlex
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agent_telegram import distribution
from agent_telegram import i18n
from agent_telegram.tgbridge import bridge as bridge_module
from agent_telegram.tgbridge import cli, config as tg_config, doctor, headless
from agent_telegram.tgbridge.bridge import Bridge, BridgeLog, OWNER_LOCK
from agent_telegram.tgbridge.config import REMOTE_ACTIONS, Config, RemoteActionsPolicy
from agent_telegram.tgbridge.model import (
    CLAUDE,
    CODEX,
    ApprovalEvent,
    AttentionEvent,
    ProgressEvent,
    Question,
    QuestionEvent,
    TurnEvent,
    session_key,
)
from agent_telegram.tgbridge.state import BridgeState
from agent_telegram.tgbridge.telegram_api import TelegramError
from test_tgbridge_bridge import (
    BOT_ID,
    CHAT,
    OWNER,
    SESSION,
    THREAD,
    FakeAPI,
    FakeClaude,
    FakeCodex,
    FakePresence,
    _card_nonce,
    _drain,
    _message,
    _run_threads,
)

ASK_INPUT = {
    "questions": [
        {
            "question": "Which option SECRET?",
            "header": "Choice",
            "options": [{"label": "Alpha", "description": "First"}, {"label": "Beta", "description": "Second"}],
            "multiSelect": False,
        }
    ]
}
PLAN_INPUT = {"plan": "1. Update SECRET module\n2. Run tests"}
CODEX_QUESTIONS = [Question("0", "Pick SECRET mode?", "Mode", [("Fast", "Quick"), ("Safe", "Careful")])]


class FullFakeCodex(FakeCodex):
    def __init__(self) -> None:
        super().__init__()
        self.created: list[tuple[str, str | None, str | None]] = []

    def list_projects(self) -> list[dict[str, Any]]:
        return [{"projectId": "p1", "name": "Demo"}]

    def create_thread(self, prompt: str, *, project_id: str | None, title: str | None) -> dict[str, Any]:
        self.created.append((prompt, project_id, title))
        return {"thread_id": "new-thread-1"}


@pytest.fixture(autouse=True)
def fast_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge_module, "PERMISSION_POLL_S", 0.01)
    monkeypatch.setattr(bridge_module, "ATTENTION_CARD_WAIT_STEPS", 1)


def _make_bridge(tmp_path: Path, actions: list[str] | tuple[str, ...] = REMOTE_ACTIONS):
    cfg = Config(
        machine="pc1",
        chat_id=CHAT,
        allowed_user_ids=[OWNER],
        roots=[str(tmp_path)],
        remote_actions=list(actions),
    )
    state = BridgeState(tmp_path / "state.json")
    api = FakeAPI()
    presence = FakePresence(False)
    log = BridgeLog(tmp_path / "logs")
    now = [1_790_800_000.0]
    bridge = Bridge(
        cfg,
        state,
        api,
        redact=lambda text: text.replace("SECRET", "‹redacted›"),
        presence=presence,
        log=log,
        clock=lambda: now[0],
        synchronous=True,
    )
    bridge.me = api.get_me()
    codex = FullFakeCodex()
    claude = FakeClaude()
    bridge.attach_sources(codex=codex, claude=claude)
    return bridge, api, state, codex, claude, presence, now


def _audits(bridge: Bridge) -> list[dict[str, Any]]:
    if not bridge.log.audit_path.is_file():
        return []
    return [json.loads(line) for line in bridge.log.audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _callback(data: str, message_id: int, *, user: int = OWNER, thread_id: int | None = None) -> dict[str, Any]:
    msg: dict[str, Any] = {"message_id": message_id, "chat": {"id": CHAT}, "from": {"id": BOT_ID}}
    if thread_id is not None:
        msg.update(message_thread_id=thread_id, is_topic_message=True)
    return {"id": "cb", "data": data, "from": {"id": user, "is_bot": False}, "message": msg}


def _without(action: str) -> list[str]:
    return [item for item in REMOTE_ACTIONS if item != action]


# --- config & status/help -------------------------------------------------------------------


def test_config_validation_and_distribution_default(tmp_path: Path) -> None:
    assert Config().remote_actions == list(distribution.REMOTE_ACTIONS)
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"remote_actions": ["new", "answer", "new", "send"]}), encoding="utf-8")
    cfg = Config.load(path)
    assert cfg.remote_actions == ["answer", "send", "new"] and cfg.warnings == []

    for invalid in ("answer", 42, None, ["answer", 9], ["answer", "delete"]):
        path.write_text(json.dumps({"remote_actions": invalid}), encoding="utf-8")
        with i18n.use("en"):
            loaded = Config.load(path)
        assert loaded.remote_actions == []
        assert loaded.warnings and "all remote actions are disabled until fixed" in loaded.warnings[0]


def test_status_help_and_http_status_reflect_live_remote_actions(tmp_path: Path) -> None:
    bridge, api, *_ = _make_bridge(tmp_path, actions=["stop", "answer"])
    assert bridge.status()["remote_actions"] == ["answer", "stop"]

    with i18n.use("en"):
        bridge.handle_update({"update_id": 1, "message": _message("/status")})
        status_text = api.sent()[-1]["text"]
        assert "Remote actions: answer, stop" in status_text

        bridge.handle_update({"update_id": 2, "message": _message("/help")})
        help_text = api.sent()[-1]["text"]
        assert "Remote actions enabled on this machine: answer, stop" in help_text

        bridge.cfg.remote_actions = []
        assert bridge.status()["remote_actions"] == []
        bridge.handle_update({"update_id": 3, "message": _message("/status")})
        assert "Remote actions: none" in api.sent()[-1]["text"]
        bridge.handle_update({"update_id": 4, "message": _message("/help")})
        assert "Remote actions enabled on this machine: none" in api.sent()[-1]["text"]


# --- send (typed messages + Codex implement plan) -------------------------------------------


def test_send_off_refuses_typed_messages_and_on_allows(tmp_path: Path) -> None:
    bridge, api, state, codex, claude, *_ = _make_bridge(tmp_path, actions=_without("send"))
    state.set_topic(session_key(CODEX, THREAD), 501, "codex")
    state.set_topic(session_key(CLAUDE, SESSION), 502, "claude")

    with i18n.use("en"):
        bridge.handle_update({"update_id": 1, "message": _message("top secret body", thread_id=501)})
        assert not bridge.pending and not codex.sent
        reply = api.sent()[-1]["text"]
        assert "send is turned off on pc1" in reply and "config set remote_actions" in reply

        bridge.handle_update({"update_id": 2, "message": _message("claude secret body", thread_id=502)})
        assert not bridge.pending and not claude.delivered
        assert "send is turned off on pc1" in api.sent()[-1]["text"]

    disabled = [rec for rec in _audits(bridge) if rec["event"] == "remote_action_disabled"]
    assert len(disabled) == 2 and all(rec["action"] == "send" for rec in disabled)
    assert "secret body" not in json.dumps(disabled)

    # Turning send back on restores confirmation + delivery.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.handle_update({"update_id": 3, "message": _message("run check", thread_id=501)})
    assert len(bridge.pending) == 1
    card = api.sent()[-1]
    nonce = _card_nonce(api)
    bridge.handle_update({"update_id": 4, "callback_query": _callback(f"ok:{nonce}", card["message_id"])})
    _run_threads()
    assert len(codex.sent) == 1


@pytest.mark.parametrize("choice", ["ok", "now"])
def test_send_toggled_off_while_card_open_refuses_at_execution_layer(tmp_path: Path, choice: str) -> None:
    bridge, api, state, codex, *_ = _make_bridge(tmp_path, actions=REMOTE_ACTIONS)
    codex.busy_value = True
    state.set_topic(session_key(CODEX, THREAD), 501, "codex")
    bridge.handle_update({"update_id": 1, "message": _message("sensitive prompt", thread_id=501)})
    card = api.sent()[-1]
    nonce = _card_nonce(api)

    bridge.cfg.remote_actions = _without("send")
    with i18n.use("en"):
        bridge.handle_update({"update_id": 2, "callback_query": _callback(f"{choice}:{nonce}", card["message_id"])})
    _run_threads()
    assert not codex.sent and not bridge.pending
    assert "send is turned off on pc1" in api.sent("answer_callback")[-1]["text"]
    edit = api.sent("edit_message")[-1]
    assert "send is turned off on pc1" in edit["text"] and not edit.get("buttons")
    disabled = [rec for rec in _audits(bridge) if rec["event"] == "remote_action_disabled"]
    assert len(disabled) == 1 and disabled[0]["action"] == "send"
    assert "sensitive prompt" not in json.dumps(disabled)


def test_send_off_hides_and_refuses_codex_implement_plan_and_on_allows(tmp_path: Path) -> None:
    bridge, api, _state, codex, *_ = _make_bridge(tmp_path, actions=_without("send"))
    bridge.on_event(TurnEvent(CODEX, THREAD, "Plan", r"C:\proj\demo", "completed",
                              final_text="Step 1", plan=True, turn_id="t1"))
    _drain(bridge)
    assert not bridge.plan_offers
    buttons = api.sent()[-1].get("buttons") or []
    assert not any(data.startswith("pl:") for row in buttons for _, data in row)

    # With send on, the offer button appears; toggling send off before tapping pl: refuses creation.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.on_event(TurnEvent(CODEX, THREAD, "Plan", r"C:\proj\demo", "completed",
                              final_text="Step 1", plan=True, turn_id="t2"))
    _drain(bridge)
    assert len(bridge.plan_offers) == 1
    pl_nonce = next(iter(bridge.plan_offers))
    push_msg = api.sent()[-1]

    bridge.cfg.remote_actions = _without("send")
    before_msgs = len(api.sent())
    with i18n.use("en"):
        bridge.handle_update({
            "update_id": 1,
            "callback_query": _callback(f"pl:{pl_nonce}", push_msg["message_id"], thread_id=push_msg.get("thread_id")),
        })
    assert not bridge.pending and not codex.implemented
    assert "send is turned off on pc1" in api.sent("answer_callback")[-1]["text"]
    assert len(api.sent()) == before_msgs  # callback alert only, no duplicate topic reply

    # Toggling send off after the confirmation card is created refuses at execution layer.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.handle_update({
        "update_id": 2,
        "callback_query": _callback(f"pl:{pl_nonce}", push_msg["message_id"], thread_id=push_msg.get("thread_id")),
    })
    assert len(bridge.pending) == 1
    confirm_msg = api.sent()[-1]
    confirm_nonce = _card_nonce(api)
    bridge.cfg.remote_actions = _without("send")
    with i18n.use("en"):
        bridge.handle_update({"update_id": 3, "callback_query": _callback(f"ok:{confirm_nonce}", confirm_msg["message_id"])})
    _run_threads()
    assert not codex.implemented
    assert "send is turned off on pc1" in api.sent("answer_callback")[-1]["text"]

    # Direct _execute defense-in-depth check.
    pending = bridge_module.Pending("n-direct", "implement", session_key(CODEX, THREAD), OWNER, 1.0,
                                    message_id=confirm_msg["message_id"], extra={"turn_id": "t2"})
    bridge._execute(pending, "ok")
    assert not codex.implemented

    # With send on, confirming executes implement_plan.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.handle_update({
        "update_id": 4,
        "callback_query": _callback(f"pl:{pl_nonce}", push_msg["message_id"], thread_id=push_msg.get("thread_id")),
    })
    confirm_msg2 = api.sent()[-1]
    confirm_nonce2 = _card_nonce(api)
    bridge.handle_update({"update_id": 5, "callback_query": _callback(f"ok:{confirm_nonce2}", confirm_msg2["message_id"])})
    _run_threads()
    assert len(codex.implemented) == 1


# --- stop -----------------------------------------------------------------------------------


def test_stop_off_on_and_execution_toggle(tmp_path: Path) -> None:
    bridge, api, state, *_ = _make_bridge(tmp_path, actions=_without("stop"))
    state.set_topic(session_key(CLAUDE, SESSION), 502, "claude")

    with i18n.use("en"):
        bridge.handle_update({"update_id": 1, "message": _message("/stop", thread_id=502)})
    assert not bridge.pending and not bridge.stop_flags
    assert "stop is turned off on pc1" in api.sent()[-1]["text"]
    assert any(rec["event"] == "remote_action_disabled" and rec["action"] == "stop" for rec in _audits(bridge))

    # On -> creates confirmation card; toggling off before confirm refuses at execution layer.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.handle_update({"update_id": 2, "message": _message("/stop", thread_id=502)})
    card = api.sent()[-1]
    nonce = _card_nonce(api)
    bridge.cfg.remote_actions = _without("stop")
    with i18n.use("en"):
        bridge.handle_update({"update_id": 3, "callback_query": _callback(f"ok:{nonce}", card["message_id"])})
    _run_threads()
    assert not bridge.stop_flags
    assert "stop is turned off on pc1" in api.sent("answer_callback")[-1]["text"]
    assert not api.sent("edit_message")[-1].get("buttons")

    # Direct _execute defense in depth.
    pending = bridge_module.Pending("n-stop", "stop", session_key(CLAUDE, SESSION), OWNER, 1.0,
                                    message_id=card["message_id"])
    bridge._execute(pending, "ok")
    assert not bridge.stop_flags

    # On -> confirm sets stop_flag.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.handle_update({"update_id": 4, "message": _message("/stop", thread_id=502)})
    card2 = api.sent()[-1]
    nonce2 = _card_nonce(api)
    bridge.handle_update({"update_id": 5, "callback_query": _callback(f"ok:{nonce2}", card2["message_id"])})
    _run_threads()
    assert SESSION in bridge.stop_flags


# --- new ------------------------------------------------------------------------------------


def test_new_off_general_notice_targeted_refused_and_on_creates(tmp_path: Path) -> None:
    bridge, api, state, codex, *_ = _make_bridge(tmp_path, actions=_without("new"))
    state.set_topic(session_key(CODEX, THREAD), 501, "codex")

    # Plain /new in General replies once with a button-free, silent, machine-specific enable hint.
    with i18n.use("en"):
        bridge.handle_update({"update_id": 1, "message": _message("/new")})
    assert not bridge.wizards and len(api.sent()) == 1
    general_reply = api.sent()[-1]
    assert not general_reply.get("buttons") and general_reply["silent"] is True
    assert "[pc1] new is turned off; enable:" in general_reply["text"]
    assert 'config set remote_actions "answer,approve,send,stop,new"' in general_reply["text"]
    assert "…" not in general_reply["text"]

    # /new@thisbot in General gets the refusal.
    with i18n.use("en"):
        bridge.handle_update({"update_id": 2, "message": _message("/new@pc1_bot")})
    assert not bridge.wizards and len(api.sent()) == 2
    assert "new is turned off on pc1" in api.sent()[-1]["text"]
    assert 'config set remote_actions "answer,approve,send,stop,new"' in api.sent()[-1]["text"]

    # /new inside a topic gets the refusal.
    with i18n.use("en"):
        bridge.handle_update({"update_id": 3, "message": _message("/new", thread_id=501)})
    assert not bridge.wizards and "new is turned off on pc1" in api.sent()[-1]["text"]

    disabled = [rec for rec in _audits(bridge) if rec["event"] == "remote_action_disabled"]
    assert len(disabled) == 3 and all(rec["action"] == "new" for rec in disabled)

    # On -> plain /new offers mach:new, wizard completes and creates Codex thread.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.handle_update({"update_id": 4, "message": _message("/new")})
    mach_msg = api.sent()[-1]
    assert mach_msg["buttons"][0][0][1] == "mach:new"
    bridge.handle_update({"update_id": 5, "callback_query": _callback("mach:new", mach_msg["message_id"])})
    agent_msg = api.sent()[-1]
    codex_btn = agent_msg["buttons"][0][0][1]
    bridge.handle_update({"update_id": 6, "callback_query": _callback(codex_btn, agent_msg["message_id"])})
    proj_msg = api.sent()[-1]
    proj_btn = proj_msg["buttons"][0][0][1]
    bridge.handle_update({"update_id": 7, "callback_query": _callback(proj_btn, proj_msg["message_id"])})
    prompt_msg = api.sent()[-1]
    bridge.handle_update({
        "update_id": 8,
        "message": _message(
            "build feature",
            reply_to_message={"message_id": prompt_msg["message_id"], "from": {"id": BOT_ID}},
        ),
    })
    confirm_msg = api.sent()[-1]
    nonce = _card_nonce(api)
    bridge.handle_update({"update_id": 9, "callback_query": _callback(f"ok:{nonce}", confirm_msg["message_id"])})
    _run_threads()
    assert len(codex.created) == 1 and codex.created[0][0] == "build feature"


def test_new_claude_off_refused_and_on_starts_headless(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge, api, *_ = _make_bridge(tmp_path, actions=_without("new"))
    fake_exe = tmp_path / "claude.exe"
    fake_exe.write_bytes(b"")
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(headless, "find_claude_exe", lambda _cfg: fake_exe)
    monkeypatch.setattr(headless, "auth_status", lambda _exe: {"loggedIn": True})
    monkeypatch.setattr(headless, "run_alive", lambda _run: False)

    def fake_start(**kwargs: Any) -> Any:
        started.append(kwargs)
        return headless.HeadlessRun(
            session_id=kwargs["session_id"], pid=99999, created_at=0.0,
            cwd=str(kwargs["cwd"]), log_path=kwargs["log_path"], log_offset=0,
        )

    monkeypatch.setattr(headless, "start_run", fake_start)

    with i18n.use("en"):
        bridge.handle_update({"update_id": 1, "message": _message("/new@pc1_bot claude")})
    assert not bridge.wizards and not started
    assert "new is turned off on pc1" in api.sent()[-1]["text"]

    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.handle_update({"update_id": 2, "message": _message("/new@pc1_bot claude")})
    dir_msg = api.sent()[-1]
    bridge.handle_update({"update_id": 3, "callback_query": _callback(dir_msg["buttons"][0][0][1], dir_msg["message_id"])})
    prompt_msg = api.sent()[-1]
    bridge.handle_update({
        "update_id": 4,
        "message": _message(
            "audit code",
            reply_to_message={"message_id": prompt_msg["message_id"], "from": {"id": BOT_ID}},
        ),
    })
    confirm_msg = api.sent()[-1]
    nonce = _card_nonce(api)
    bridge.handle_update({"update_id": 5, "callback_query": _callback(f"ok:{nonce}", confirm_msg["message_id"])})
    _run_threads()
    assert len(started) == 1 and started[0]["prompt"] == "audit code"


def test_new_toggled_off_mid_wizard_and_at_confirmation_refuses(tmp_path: Path) -> None:
    bridge, api, _state, codex, *_ = _make_bridge(tmp_path, actions=REMOTE_ACTIONS)

    # 1) Toggled off after mach:new button appeared.
    bridge.handle_update({"update_id": 1, "message": _message("/new")})
    mach_msg = api.sent()[-1]
    bridge.cfg.remote_actions = _without("new")
    with i18n.use("en"):
        bridge.handle_update({"update_id": 2, "callback_query": _callback("mach:new", mach_msg["message_id"])})
    assert not bridge.wizards
    assert "new is turned off on pc1" in api.sent("answer_callback")[-1]["text"]

    # 2) Toggled off while wizard choice is open.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.handle_update({"update_id": 3, "message": _message("/new@pc1_bot")})
    agent_msg = api.sent()[-1]
    agent_btn = agent_msg["buttons"][0][0][1]
    bridge.cfg.remote_actions = _without("new")
    with i18n.use("en"):
        bridge.handle_update({"update_id": 4, "callback_query": _callback(agent_btn, agent_msg["message_id"])})
    assert not bridge.wizards
    assert "new is turned off on pc1" in api.sent("answer_callback")[-1]["text"]

    # 3) Toggled off while prompt reply is expected.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.handle_update({"update_id": 5, "message": _message("/new@pc1_bot codex")})
    proj_msg = api.sent()[-1]
    bridge.handle_update({"update_id": 6, "callback_query": _callback(proj_msg["buttons"][0][0][1], proj_msg["message_id"])})
    prompt_msg = api.sent()[-1]
    bridge.cfg.remote_actions = _without("new")
    with i18n.use("en"):
        bridge.handle_update({
            "update_id": 7,
            "message": _message(
                "secret task",
                reply_to_message={"message_id": prompt_msg["message_id"], "from": {"id": BOT_ID}},
            ),
        })
    assert not bridge.pending and "new is turned off on pc1" in api.sent()[-1]["text"]

    # 4) Toggled off after confirmation card is open.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.handle_update({"update_id": 8, "message": _message("/new@pc1_bot codex")})
    proj_msg2 = api.sent()[-1]
    bridge.handle_update({"update_id": 9, "callback_query": _callback(proj_msg2["buttons"][0][0][1], proj_msg2["message_id"])})
    prompt_msg2 = api.sent()[-1]
    bridge.handle_update({
        "update_id": 10,
        "message": _message(
            "secret task 2",
            reply_to_message={"message_id": prompt_msg2["message_id"], "from": {"id": BOT_ID}},
        ),
    })
    confirm_msg = api.sent()[-1]
    nonce = _card_nonce(api)
    bridge.cfg.remote_actions = _without("new")
    with i18n.use("en"):
        bridge.handle_update({"update_id": 11, "callback_query": _callback(f"ok:{nonce}", confirm_msg["message_id"])})
    _run_threads()
    assert not codex.created
    assert "new is turned off on pc1" in api.sent("answer_callback")[-1]["text"]
    assert not api.sent("edit_message")[-1].get("buttons")

    # Direct _execute defense in depth.
    pending = bridge_module.Pending(
        "n-new", "new", session_key(CODEX, ""), OWNER, 1.0, text="x",
        message_id=confirm_msg["message_id"], extra={"agent": CODEX, "target": ""},
    )
    bridge._execute(pending, "ok")
    assert not codex.created


# --- approve (Claude permission + Codex approval) -------------------------------------------


def test_approve_off_claude_hook_returns_empty_sends_plain_notice_and_honors_rules(tmp_path: Path) -> None:
    bridge, api, state, _codex, _claude, presence, now = _make_bridge(tmp_path, actions=_without("approve"))
    # Even an existing in-memory allow_all grant must not auto-allow when approve is off.
    bridge.allow_all[SESSION] = bridge_module.AllowAll(
        SESSION, session_key(CLAUDE, SESSION), OWNER, now[0], now[0] + 3600
    )

    with i18n.use("en"):
        res = bridge.claude_permission({
            "session_id": SESSION,
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf SECRET"},
            "cwd": r"C:\proj\code",
        })
        assert res == {} and not bridge.permissions
        _drain(bridge)

    assert len(api.sent()) == 1
    notice = api.sent()[-1]
    assert not notice.get("buttons") and notice["silent"] is False
    assert "approve is turned off on pc1" in notice["text"]
    assert "rm -rf" not in notice["text"] and "SECRET" not in notice["text"]

    # Immediate follow-up quiet AttentionEvent from source polling is deduplicated.
    bridge.on_event(AttentionEvent(CLAUDE, SESSION, "Task", r"C:\proj\code", "permission prompt", loud=False))
    _drain(bridge)
    assert len(api.sent()) == 1

    # Audits record both card_skipped(remote_action_disabled) and remote_action_disabled(approve), no input.
    audits = _audits(bridge)
    skipped = [rec for rec in audits if rec["event"] == "card_skipped"]
    disabled = [rec for rec in audits if rec["event"] == "remote_action_disabled"]
    assert len(skipped) == 1 and skipped[0]["reason"] == "remote_action_disabled"
    assert len(disabled) == 1 and disabled[0]["action"] == "approve"
    assert "rm -rf" not in json.dumps(audits) and "SECRET" not in json.dumps(audits)

    # Presence: at_pc -> silent notice.
    presence.value = True
    now[0] += 60
    with i18n.use("en"):
        assert bridge.claude_permission({"session_id": SESSION, "tool_name": "Bash", "tool_input": {}}) == {}
        _drain(bridge)
    assert len(api.sent()) == 2 and api.sent()[-1]["silent"] is True

    # Mute: muted session skips quiet plain alert.
    state.set_muted(session_key(CLAUDE, SESSION), True)
    now[0] += 60
    assert bridge.claude_permission({"session_id": SESSION, "tool_name": "Bash", "tool_input": {}}) == {}
    _drain(bridge)
    assert len(api.sent()) == 2

    # Content exclude: plain alert names content_exclude.
    state.set_muted(session_key(CLAUDE, SESSION), False)
    bridge.cfg.content_exclude = [r"C:\proj\secret"]
    now[0] += 60
    with i18n.use("en"):
        assert bridge.claude_permission({
            "session_id": SESSION, "tool_name": "Bash", "tool_input": {}, "cwd": r"C:\proj\secret\sub",
        }) == {}
        _drain(bridge)
    assert len(api.sent()) == 3 and "content_exclude" in api.sent()[-1]["text"]

    # Locked: skips with locked reason and queues no notice.
    state.set_locked(True, OWNER_LOCK)
    assert bridge.claude_permission({"session_id": SESSION, "tool_name": "Bash", "tool_input": {}}) == {}
    _drain(bridge)
    assert len(api.sent()) == 3


def test_approve_on_claude_and_toggled_off_while_card_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge, api, *_ = _make_bridge(tmp_path, actions=REMOTE_ACTIONS)
    monkeypatch.setattr(bridge_module, "PERMISSION_POLL_S", 5.0)

    # On -> card appears and Allow returns allow.
    result_on: dict[str, Any] = {}
    t1 = threading.Thread(
        target=lambda: result_on.update(
            bridge.claude_permission({"session_id": SESSION, "tool_name": "Bash", "tool_input": {"command": "echo hi"}})
        )
    )
    t1.start()
    assert _wait_for(lambda: bridge.permissions and api.sent())
    nonce1 = next(iter(bridge.permissions))
    card1 = api.sent()[-1]
    bridge.handle_update({"update_id": 1, "callback_query": _callback(f"perm:a:{nonce1}", card1["message_id"])})
    t1.join(timeout=5)
    _drain(bridge)
    assert result_on["hookSpecificOutput"]["decision"]["behavior"] == "allow"

    # Toggled off while card open -> tap refused, card closed as handled on PC, hook returns {}.
    result_off: dict[str, Any] = {"sentinel": True}

    def run_perm() -> None:
        result_off.clear()
        result_off.update(
            bridge.claude_permission({"session_id": SESSION, "tool_name": "Bash", "tool_input": {"command": "echo SECRET"}})
        )

    t2 = threading.Thread(target=run_perm)
    t2.start()
    assert _wait_for(lambda: any(w.message_id is not None for w in bridge.permissions.values()))
    nonce2 = next(iter(bridge.permissions))
    card2 = api.sent()[-1]
    bridge.cfg.remote_actions = _without("approve")
    with i18n.use("en"):
        bridge.handle_update({"update_id": 2, "callback_query": _callback(f"perm:a:{nonce2}", card2["message_id"])})
    t2.join(timeout=5)
    _drain(bridge)
    assert result_off == {}
    assert "approve is turned off on pc1" in api.sent("answer_callback")[-1]["text"]
    edit = next(item for item in reversed(api.sent("edit_message")) if item["message_id"] == card2["message_id"])
    assert "Handled on the PC" in edit["text"] and not edit.get("buttons")
    disabled = [rec for rec in _audits(bridge) if rec["event"] == "remote_action_disabled"]
    assert len(disabled) == 1 and disabled[0]["action"] == "approve"
    assert "SECRET" not in json.dumps(disabled)


def test_approve_codex_off_on_and_toggled_off_while_open(tmp_path: Path) -> None:
    bridge, api, _state, codex, *_ = _make_bridge(tmp_path, actions=_without("approve"))
    event = ApprovalEvent(
        CODEX, THREAD, "Build", r"C:\proj\demo", 17,
        "item/commandExecution/requestApproval", "item-1", "t1", None, "digest-1", "command",
        command="rm -rf SECRET", reason="cleanup",
    )

    with i18n.use("en"):
        bridge.on_event(event)
        _drain(bridge)
    assert not bridge.codex_approvals and len(api.sent()) == 1
    assert not api.sent()[-1].get("buttons")
    assert "waiting for approval" in api.sent()[-1]["text"]
    assert "approve is turned off on pc1" in api.sent()[-1]["text"]
    assert "rm -rf" not in api.sent()[-1]["text"] and "SECRET" not in api.sent()[-1]["text"]

    # On -> card with buttons; toggling off while open refuses tap and closes card.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.on_event(event)
    _drain(bridge)
    assert len(bridge.codex_approvals) == 1
    nonce = next(iter(bridge.codex_approvals))
    card_msg = api.sent()[-1]
    assert card_msg.get("buttons")

    bridge.cfg.remote_actions = _without("approve")
    with i18n.use("en"):
        bridge.handle_update({"update_id": 1, "callback_query": _callback(f"ca:a.0:{nonce}", card_msg["message_id"])})
    _run_threads()
    assert not codex.approvals and not bridge.codex_approvals
    assert "approve is turned off on pc1" in api.sent("answer_callback")[-1]["text"]
    edit = api.sent("edit_message")[-1]
    assert "Handled on the PC" in edit["text"] and not edit.get("buttons")

    # Direct _deliver_codex_approval defense in depth.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.on_event(event)
    _drain(bridge)
    card = next(iter(bridge.codex_approvals.values()))
    bridge.cfg.remote_actions = _without("approve")
    bridge._deliver_codex_approval(card, "accept")
    _drain(bridge)
    assert not codex.approvals and not bridge.codex_approvals

    # On -> View full text (command had SECRET redacted), then Allow delivers accept decision to Codex.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.on_event(event)
    _drain(bridge)
    nonce2 = next(iter(bridge.codex_approvals))
    card_msg2 = api.sent()[-1]
    bridge.handle_update({"update_id": 2, "callback_query": _callback(f"ca:v.0:{nonce2}", card_msg2["message_id"])})
    bridge.handle_update({"update_id": 3, "callback_query": _callback(f"ca:a.1:{nonce2}", card_msg2["message_id"])})
    _run_threads()
    assert len(codex.approvals) == 1 and codex.approvals[0]["decision"] == "accept"


# --- answer (Claude AskUserQuestion / ExitPlanMode + Codex blocking / async) ----------------


@pytest.mark.parametrize(("tool_name", "tool_input"), [("AskUserQuestion", ASK_INPUT), ("ExitPlanMode", PLAN_INPUT)])
def test_answer_off_claude_question_and_plan_return_empty_with_plain_notice(
    tmp_path: Path, tool_name: str, tool_input: dict[str, Any]
) -> None:
    bridge, api, _state, _codex, claude, *_ = _make_bridge(tmp_path, actions=_without("answer"))
    with i18n.use("en"):
        res = bridge.claude_permission({
            "session_id": SESSION, "tool_name": tool_name, "tool_input": tool_input, "cwd": r"C:\proj\code",
        })
        assert res == {} and not bridge.questions and not bridge.permissions
        _drain(bridge)

    assert len(api.sent()) == 1
    notice = api.sent()[-1]
    assert not notice.get("buttons")
    assert "answer is turned off on pc1" in notice["text"]
    assert "SECRET" not in notice["text"]

    # Replying to that plain notice is NOT sent to the session even though send is ON.
    with i18n.use("en"):
        bridge.handle_update({
            "update_id": 1,
            "message": _message(
                "my typed answer",
                thread_id=notice["thread_id"],
                reply_to_message={"message_id": notice["message_id"], "from": {"id": BOT_ID}},
            ),
        })
    assert not bridge.pending and not claude.delivered
    assert "your reply was not sent" in api.sent()[-1]["text"]

    audits = _audits(bridge)
    assert any(rec["event"] == "card_skipped" and rec["reason"] == "remote_action_disabled" for rec in audits)
    assert any(rec["event"] == "remote_action_disabled" and rec["action"] == "answer" for rec in audits)
    assert "SECRET" not in json.dumps(audits) and "my typed answer" not in json.dumps(audits)


@pytest.mark.parametrize("mode", ["blocking", "async"])
def test_answer_codex_off_plain_notice_blocks_reply_and_on_answers(tmp_path: Path, mode: str) -> None:
    bridge, api, _state, codex, *_ = _make_bridge(tmp_path, actions=_without("answer"))
    event = QuestionEvent(CODEX, THREAD, "Spec", r"C:\proj\demo", "call-1", "t1",
                          questions=list(CODEX_QUESTIONS), mode=mode)

    with i18n.use("en"):
        bridge.on_event(event)
        _drain(bridge)
    assert not bridge.questions and len(api.sent()) == 1
    notice = api.sent()[-1]
    assert not notice.get("buttons") and "answer is turned off on pc1" in notice["text"]

    # Replying to the plain notice must NOT trigger _request_send even with send ON.
    with i18n.use("en"):
        bridge.handle_update({
            "update_id": 1,
            "message": _message(
                "Fast",
                thread_id=notice["thread_id"],
                reply_to_message={"message_id": notice["message_id"], "from": {"id": BOT_ID}},
            ),
        })
    assert not bridge.pending and not codex.sent and not codex.answered and not codex.async_answered
    assert "your reply was not sent" in api.sent()[-1]["text"]

    # On -> card appears, selecting option + Send answers delivers to Codex.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.on_event(event)
    _drain(bridge)
    assert len(bridge.questions) == 1
    card = next(iter(bridge.questions.values()))
    bridge.handle_update({"update_id": 2, "callback_query": _callback(f"q:o0.0:{card.nonce}", card.message_id)})
    bridge.handle_update({"update_id": 3, "callback_query": _callback(f"q:s.1:{card.nonce}", card.message_id)})
    _run_threads()
    if mode == "blocking":
        assert len(codex.answered) == 1
    else:
        assert len(codex.async_answered) == 1


def test_answer_toggled_off_while_cards_open_refuses_choice_typed_submit_and_deliver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge, api, _state, codex, *_ = _make_bridge(tmp_path, actions=REMOTE_ACTIONS)
    monkeypatch.setattr(bridge_module, "PERMISSION_POLL_S", 5.0)

    # 1) Claude AskUserQuestion card open -> toggle answer off -> tap refused & hook returns {}.
    ask_res: dict[str, Any] = {"sentinel": True}

    def run_ask() -> None:
        ask_res.clear()
        ask_res.update(bridge.claude_permission({
            "session_id": SESSION, "tool_name": "AskUserQuestion", "tool_input": ASK_INPUT,
        }))

    t_ask = threading.Thread(target=run_ask)
    t_ask.start()
    assert _wait_for(lambda: bridge.questions)
    ask_card = next(iter(bridge.questions.values()))
    bridge.cfg.remote_actions = _without("answer")
    with i18n.use("en"):
        bridge.handle_update({"update_id": 1, "callback_query": _callback(f"q:o0.0:{ask_card.nonce}", ask_card.message_id)})
    t_ask.join(timeout=5)
    assert ask_res == {} and not bridge.questions
    assert "answer is turned off on pc1" in api.sent("answer_callback")[-1]["text"]
    assert "Handled on the PC" in api.sent("edit_message")[-1]["text"]

    # 2) Claude ExitPlanMode card open -> toggle answer off -> typed reply refused & card closed.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    plan_res: dict[str, Any] = {"sentinel": True}

    def run_plan() -> None:
        plan_res.clear()
        plan_res.update(bridge.claude_permission({
            "session_id": SESSION, "tool_name": "ExitPlanMode", "tool_input": PLAN_INPUT,
        }))

    t_plan = threading.Thread(target=run_plan)
    t_plan.start()
    assert _wait_for(lambda: bridge.questions)
    plan_card = next(iter(bridge.questions.values()))
    bridge.cfg.remote_actions = _without("answer")
    with i18n.use("en"):
        bridge.handle_update({
            "update_id": 2,
            "message": _message(
                "change step 2 SECRET",
                thread_id=plan_card.thread_id,
                reply_to_message={"message_id": plan_card.message_id, "from": {"id": BOT_ID}},
            ),
        })
    t_plan.join(timeout=5)
    assert plan_res == {} and not bridge.questions
    assert "answer is turned off on pc1" in api.sent()[-1]["text"]

    # 3) Codex blocking + async cards: _on_question_choice, _question_typed, _question_submit, _deliver_codex_answer.
    for mode, call_id in (("blocking", "c-block"), ("async", "c-async")):
        # Tap on open Codex card after toggling answer off -> refused + closed.
        bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
        bridge.on_event(QuestionEvent(CODEX, THREAD, "Spec", r"C:\proj\demo", call_id + "-tap", "t1",
                                      questions=list(CODEX_QUESTIONS), mode=mode))
        _drain(bridge)
        tap_card = next(iter(bridge.questions.values()))
        bridge.cfg.remote_actions = _without("answer")
        with i18n.use("en"):
            bridge.handle_update({"update_id": 10, "callback_query": _callback(f"q:o0.0:{tap_card.nonce}", tap_card.message_id)})
        assert not bridge.questions and not codex.answered and not codex.async_answered
        assert "answer is turned off on pc1" in api.sent("answer_callback")[-1]["text"]
        assert "Handled on the PC" in api.sent("edit_message")[-1]["text"]

        # Typed reply on open Codex card after toggling answer off -> refused + closed.
        bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
        bridge.on_event(QuestionEvent(CODEX, THREAD, "Spec", r"C:\proj\demo", call_id + "-typed", "t1",
                                      questions=list(CODEX_QUESTIONS), mode=mode))
        _drain(bridge)
        typed_card = next(iter(bridge.questions.values()))
        bridge.cfg.remote_actions = _without("answer")
        with i18n.use("en"):
            bridge.handle_update({
                "update_id": 11,
                "message": _message(
                    "Fast SECRET",
                    thread_id=typed_card.thread_id,
                    reply_to_message={"message_id": typed_card.message_id, "from": {"id": BOT_ID}},
                ),
            })
        assert not bridge.questions and not codex.sent and not codex.answered and not codex.async_answered
        assert "answer is turned off on pc1" in api.sent()[-1]["text"]

        # Direct _question_submit and _deliver_codex_answer defense in depth.
        bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
        bridge.on_event(QuestionEvent(CODEX, THREAD, "Spec", r"C:\proj\demo", call_id, "t1",
                                      questions=list(CODEX_QUESTIONS), mode=mode))
        _drain(bridge)
        card = next(iter(bridge.questions.values()))
        bridge.cfg.remote_actions = _without("answer")
        with i18n.use("en"):
            note, deliver = bridge._question_submit(card, "s")
            _drain(bridge)
        assert not deliver and "answer is turned off on pc1" in note
        assert not bridge.questions and card.closed
        assert "Handled on the PC" in api.sent("edit_message")[-1]["text"]

        # Direct _deliver_codex_answer defense in depth on a fresh open card.
        bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
        bridge.on_event(QuestionEvent(CODEX, THREAD, "Spec", r"C:\proj\demo", call_id + "-deliver", "t1",
                                      questions=list(CODEX_QUESTIONS), mode=mode))
        _drain(bridge)
        card2 = next(iter(bridge.questions.values()))
        bridge.cfg.remote_actions = _without("answer")
        with i18n.use("en"):
            bridge._deliver_codex_answer(card2)
        _drain(bridge)
        assert not codex.answered and not codex.async_answered and not bridge.questions

    # 4) Claude AskUserQuestion and ExitPlanMode work normally when answer is ON.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    plan_ok: dict[str, Any] = {}
    t_ok = threading.Thread(
        target=lambda: plan_ok.update(
            bridge.claude_permission({"session_id": SESSION, "tool_name": "ExitPlanMode", "tool_input": PLAN_INPUT})
        )
    )
    t_ok.start()
    assert _wait_for(lambda: bridge.questions)
    ok_card = next(iter(bridge.questions.values()))
    bridge.handle_update({"update_id": 12, "callback_query": _callback(f"q:a.0:{ok_card.nonce}", ok_card.message_id)})
    t_ok.join(timeout=5)
    assert plan_ok["hookSpecificOutput"]["decision"]["behavior"] == "allow"

    audits = _audits(bridge)
    disabled = [rec for rec in audits if rec["event"] == "remote_action_disabled" and rec["action"] == "answer"]
    assert len(disabled) >= 8
    assert "change step 2" not in json.dumps(disabled) and "SECRET" not in json.dumps(disabled)


# --- unaffected commands & pushes -----------------------------------------------------------


def test_unaffected_commands_and_pushes_still_work_when_all_remote_actions_off(tmp_path: Path) -> None:
    bridge, api, state, _codex, _claude, *_ = _make_bridge(tmp_path, actions=[])
    key = session_key(CLAUDE, SESSION)
    state.set_topic(key, 502, "claude")

    # Pushes and progress still work.
    bridge.on_event(ProgressEvent(CLAUDE, SESSION, "Task", r"C:\proj\code", ["Working..."]))
    bridge.on_event(TurnEvent(CLAUDE, SESSION, "Task", r"C:\proj\code", "completed", final_text="All done"))
    _drain(bridge)
    assert len(api.sent()) == 2

    # /list, /status, /help, /read, /full, /mute, /unmute, /ask, /lang, /lock, /unlock all still work.
    for idx, (cmd, tid) in enumerate([
        ("/list", None),
        ("/status", None),
        ("/help", None),
        ("/read", 502),
        ("/full", 502),
        ("/mute", 502),
        ("/unmute", 502),
        ("/ask", 502),
        ("/lang", None),
        ("/lock", None),
    ], 1):
        before = len(api.sent())
        bridge.handle_update({"update_id": idx, "message": _message(cmd, thread_id=tid)})
        assert len(api.sent()) > before, cmd
    assert state.locked

    # /unlock still creates confirmation card and unlocks even with remote_actions=[].
    bridge.handle_update({"update_id": 20, "message": _message("/unlock@pc1_bot")})
    unlock_card = api.sent()[-1]
    nonce = _card_nonce(api)
    bridge.handle_update({"update_id": 21, "callback_query": _callback(f"ok:{nonce}", unlock_card["message_id"])})
    _run_threads()
    assert not state.locked


# --- R1: live policy via CLI without restart ------------------------------------------------


def test_live_policy_cli_revokes_reenables_and_fails_closed_without_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = Config(
        language="en",
        machine="pc1",
        chat_id=CHAT,
        allowed_user_ids=[OWNER],
        roots=[str(tmp_path)],
        remote_actions=list(REMOTE_ACTIONS),
    )
    cfg_path = tg_config.config_path()
    cfg.save(cfg_path)

    state = BridgeState(tmp_path / "state.json")
    api = FakeAPI()
    log = BridgeLog(tmp_path / "logs")
    policy = RemoteActionsPolicy(cfg_path)
    bridge = Bridge(
        cfg,
        state,
        api,
        redact=lambda text: text,
        presence=FakePresence(False),
        log=log,
        clock=lambda: 1_790_800_000.0,
        synchronous=True,
        remote_actions_source=policy,
    )
    bridge.me = api.get_me()
    monkeypatch.setattr(cli, "running_status", lambda _cfg, timeout=3.0: bridge.status())
    codex = FullFakeCodex()
    bridge.attach_sources(codex=codex, claude=FakeClaude())
    state.set_topic(session_key(CODEX, THREAD), 501, "codex")

    # Open a send confirmation card while send is enabled.
    bridge.handle_update({"update_id": 1, "message": _message("run build", thread_id=501)})
    card = api.sent()[-1]
    nonce = _card_nonce(api)

    # Revoke send through the real CLI entry point without restarting the bridge.
    original_lang = i18n.current()
    try:
        with i18n.use("en"):
            assert cli.main(["config", "set", "remote_actions", "answer"]) == 0
        cli_out = capsys.readouterr().out
        assert "no restart needed" in cli_out

        # Tapping confirm on the open card is refused, audited, and sends nothing.
        with i18n.use("en"):
            bridge.handle_update({"update_id": 2, "callback_query": _callback(f"ok:{nonce}", card["message_id"])})
        _run_threads()
        assert codex.sent == [] and not bridge.pending
        assert "send is turned off on pc1" in api.sent("answer_callback")[-1]["text"]
        assert any(rec["event"] == "remote_action_disabled" and rec["action"] == "send" for rec in _audits(bridge))

        # Re-enabling send through CLI takes effect immediately without restart.
        assert cli.main(["config", "set", "remote_actions", "answer,send"]) == 0
    finally:
        i18n.set_language(original_lang)
    capsys.readouterr()
    assert bridge.status()["remote_actions"] == ["answer", "send"]
    bridge.handle_update({"update_id": 3, "message": _message("run again", thread_id=501)})
    card2 = api.sent()[-1]
    nonce2 = _card_nonce(api)
    bridge.handle_update({"update_id": 4, "callback_query": _callback(f"ok:{nonce2}", card2["message_id"])})
    _run_threads()
    assert len(codex.sent) == 1
    assert codex.sent_remote_actions == ["send"]

    # Corrupt config.json fails closed ([]) and logs one warning per change (not per call).
    cfg_path.write_text("{corrupt", encoding="utf-8")
    assert bridge.status()["remote_actions"] == []
    assert bridge.status()["remote_actions"] == []
    bridge.handle_update({"update_id": 5, "message": _message("blocked", thread_id=501)})
    assert len(codex.sent) == 1 and not bridge.pending
    log_lines = [line for line in log.text_path.read_text(encoding="utf-8").splitlines() if "WARNING" in line]
    assert len(log_lines) == 1


# --- R2(a): CodexSource propagates remote_action to deferred codex_send jobs ----------------


def test_codex_source_passes_remote_action_to_deferred_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_telegram import codex_app_client, codex_threads
    from agent_telegram import jobs
    from agent_telegram.tgbridge import codex_source

    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text("", encoding="utf-8")
    info = codex_threads.ThreadInfo(
        id=THREAD, name="Demo", title="Demo", cwd=str(tmp_path), rollout_path=str(rollout),
        updated_at="2026-12-04T00:00:00Z", archived=False, source="vscode", first_user_message="",
    )
    monkeypatch.setattr(codex_threads, "resolve_thread", lambda _tid: info)
    monkeypatch.setattr(codex_app_client, "availability", lambda: {"node": "node", "app_tools_server": "s", "pipes": 1})
    monkeypatch.setattr(jobs, "spawn_worker", lambda _jid: 12345)

    source = codex_source.CodexSource(
        Config(machine="pc1"),
        lambda _ev: None,
        load_threads=lambda: [info],
        main_pid=lambda: 999,
        remote=None,
    )

    # Default (no remote_action) omits the param so non-Telegram callers are unchanged.
    jid_plain = source.submit_send(THREAD, "plain", nonce="[tg:111111]")
    assert "remote_action" not in jobs.load_request(jid_plain)["params"]
    jobs.update_state(jid_plain, status="succeeded", phase="done")

    # Bridge send passes remote_action="send".
    jid_send = source.submit_send(THREAD, "hello", nonce="[tg:222222]", remote_action="send")
    assert jobs.load_request(jid_send)["params"]["remote_action"] == "send"
    jobs.update_state(jid_send, status="succeeded", phase="done")

    # Async-question fallback job passes remote_action="answer".
    monkeypatch.setattr(
        source,
        "async_question_state",
        lambda _tid, _cid: {
            "turn_id": "t1", "turn_running": False, "turn_last": True,
            "thread_busy": False, "answered": {}, "answer_sources": {}, "waiting": True,
        },
    )
    res = source.answer_async_question(
        THREAD, "call-1", "t1", {0: ("Mode?", "Fast")}, client_id="cid-1", marker="[tg:333333]"
    )
    assert res["via"] == "app_tools"
    assert jobs.load_request(res["job_id"])["params"]["remote_action"] == "answer"
    jobs.update_state(res["job_id"], status="succeeded", phase="done")

    # implement_plan job passes remote_action="send".
    monkeypatch.setattr(source, "busy", lambda _tid: False)

    class _FakeIpc:
        @staticmethod
        def prepare_plan_implementation(_tid: str, *, turn_id: str, check: Any) -> str:
            check("# plan")
            return "# plan"

    source.ipc = _FakeIpc
    jid_plan = source.implement_plan(THREAD, "t1", nonce="[tg:444444]")
    assert jobs.load_request(jid_plan)["params"]["remote_action"] == "send"


# --- R2(c): /stop pretooluse recheck --------------------------------------------------------


def test_stop_pretooluse_drops_flag_and_audits_when_revoked(tmp_path: Path) -> None:
    bridge, _api, _state, *_ = _make_bridge(tmp_path, actions=REMOTE_ACTIONS)
    now = bridge.clock()
    bridge.stop_flags[SESSION] = now
    bridge.stop_hits[SESSION] = now

    # Revoke stop before PreToolUse fires.
    bridge.cfg.remote_actions = _without("stop")
    assert bridge.claude_pretooluse({"session_id": SESSION, "tool_name": "Bash"}) == {}
    assert SESSION not in bridge.stop_flags
    assert SESSION not in bridge.stop_hits

    disabled = [rec for rec in _audits(bridge) if rec["event"] == "remote_action_disabled"]
    assert len(disabled) == 1
    assert disabled[0]["action"] == "stop"
    assert disabled[0]["phase"] == "execute"
    assert disabled[0]["source"] == "pretooluse"

    # Subsequent PreToolUse with no stop flag does not audit again.
    assert bridge.claude_pretooluse({"session_id": SESSION, "tool_name": "Bash"}) == {}
    assert len([rec for rec in _audits(bridge) if rec["event"] == "remote_action_disabled"]) == 1


# --- R4: Claude card retries and open waits stop when revoked -------------------------------


@pytest.mark.parametrize(
    ("action", "tool_name", "tool_input"),
    [
        ("approve", "Bash", {"command": "echo hi"}),
        ("answer", "AskUserQuestion", ASK_INPUT),
        ("answer", "ExitPlanMode", PLAN_INPUT),
    ],
)
def test_claude_card_retry_and_open_wait_stop_when_revoked(
    tmp_path: Path, action: str, tool_name: str, tool_input: dict[str, Any]
) -> None:
    # 1) First send fails transiently -> revoke before retry -> no interactive card sent, hook returns {}.
    bridge, api, _state, _codex, _claude, _presence, now = _make_bridge(tmp_path, actions=REMOTE_ACTIONS)
    real_send = api.send_message
    fail_first = {"active": True}

    def flaky_send(chat_id: int, text: str, **options: Any) -> dict[str, Any]:
        if fail_first["active"] and options.get("buttons"):
            fail_first["active"] = False
            raise TelegramError("transient timeout", code=None)
        return real_send(chat_id, text, **options)

    api.send_message = flaky_send  # type: ignore[method-assign]
    result: dict[str, Any] = {"sentinel": True}

    def run_hook() -> None:
        result.clear()
        result.update(
            bridge.claude_permission({
                "session_id": SESSION, "tool_name": tool_name, "tool_input": tool_input, "cwd": r"C:\proj\code",
            })
        )

    t = threading.Thread(target=run_hook)
    t.start()
    assert _wait_for(lambda: any(w.card_failed for w in bridge.permissions.values()))

    # Revoke action and advance clock past retry backoff.
    bridge.cfg.remote_actions = _without(action)
    now[0] += 60.0
    t.join(timeout=5)
    assert not t.is_alive()
    with i18n.use("en"):
        _drain(bridge)

    assert result == {}
    # No interactive card (with buttons) was ever sent; one plain reminder was queued.
    assert not any(msg.get("buttons") for msg in api.sent())
    assert len(api.sent()) == 1
    assert f"{action} is turned off on pc1" in api.sent()[-1]["text"]
    assert any(rec["event"] == "remote_action_disabled" and rec["action"] == action for rec in _audits(bridge))

    # 2) Already-published card revoked mid-wait -> settles locally, closes card as Handled on PC, queues reminder once.
    bridge2, api2, *_ = _make_bridge(tmp_path / "open", actions=REMOTE_ACTIONS)
    res2: dict[str, Any] = {"sentinel": True}

    def run_hook2() -> None:
        res2.clear()
        res2.update(
            bridge2.claude_permission({
                "session_id": SESSION, "tool_name": tool_name, "tool_input": tool_input, "cwd": r"C:\proj\code",
            })
        )

    t2 = threading.Thread(target=run_hook2)
    t2.start()
    assert _wait_for(lambda: any(w.message_id is not None for w in bridge2.permissions.values()))
    card_id = api2.sent()[-1]["message_id"]
    with i18n.use("en"):
        bridge2.cfg.remote_actions = _without(action)
        t2.join(timeout=5)
        assert not t2.is_alive()
        _drain(bridge2)
    assert res2 == {}
    edits = [item for item in api2.sent("edit_message") if item["message_id"] == card_id]
    assert edits and "Handled on the PC" in edits[-1]["text"] and not edits[-1].get("buttons")
    plain_reminders = [msg for msg in api2.sent() if not msg.get("buttons")]
    assert len(plain_reminders) == 1 and f"{action} is turned off on pc1" in plain_reminders[0]["text"]


@pytest.mark.parametrize(
    ("action", "tool_name", "tool_input"),
    [
        ("approve", "Bash", {"command": "echo hi"}),
        ("answer", "AskUserQuestion", ASK_INPUT),
        ("answer", "ExitPlanMode", PLAN_INPUT),
    ],
)
def test_send_claude_card_inner_checks_stop_retry_and_post_topic_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, tool_name: str, tool_input: dict[str, Any]
) -> None:
    # 1) Revoke from INSIDE the fake API's first (failing) card send, then invoke _send_claude_card
    # directly as the retry (bypassing the outer _await_permission loop check).
    bridge, api, *_ = _make_bridge(tmp_path / "retry", actions=REMOTE_ACTIONS)
    real_send = api.send_message
    card_send_calls = 0

    def revoke_on_first_card_send(chat_id: int, text: str, **options: Any) -> dict[str, Any]:
        nonlocal card_send_calls
        if options.get("buttons"):
            card_send_calls += 1
            if card_send_calls == 1:
                bridge.cfg.remote_actions = _without(action)
                raise TelegramError("transient timeout", code=None)
        return real_send(chat_id, text, **options)

    api.send_message = revoke_on_first_card_send  # type: ignore[method-assign]
    retry_attempts: list[int] = []

    def direct_retry_only(wait: Any, gone: Any = None, card: Any = None) -> None:
        assert wait.card_failed and not wait.event.is_set()
        bridge._send_claude_card(wait, card)
        retry_attempts.append(wait.attempts)
        if not wait.event.is_set():
            bridge._settle(wait, "local", why="test_fallback")

    monkeypatch.setattr(bridge, "_await_permission", direct_retry_only)
    with i18n.use("en"):
        res = bridge.claude_permission({
            "session_id": SESSION, "tool_name": tool_name, "tool_input": tool_input, "cwd": r"C:\proj\code",
        })
        _drain(bridge)

    assert res == {}
    assert card_send_calls == 1
    assert retry_attempts == [1]
    assert not any(msg.get("buttons") for msg in api.sent())
    assert len(api.sent()) == 1 and f"{action} is turned off on pc1" in api.sent()[-1]["text"]
    assert any(
        rec["event"] == "remote_action_disabled" and rec["action"] == action and rec["source"] == "send_card"
        for rec in _audits(bridge)
    )

    # 2) Revoke mid-_send_claude_card during topic creation (after entry check, before send_message):
    # the post-topic inner check must stop before any interactive card send.
    bridge2, api2, *_ = _make_bridge(tmp_path / "post_topic", actions=REMOTE_ACTIONS)
    real_create_topic = api2.create_topic
    real_send2 = api2.send_message
    card_send_calls2 = 0

    def revoke_during_topic(chat_id: int, name: str) -> int:
        thread_id = real_create_topic(chat_id, name)
        bridge2.cfg.remote_actions = _without(action)
        return thread_id

    def count_send2(chat_id: int, text: str, **options: Any) -> dict[str, Any]:
        nonlocal card_send_calls2
        if options.get("buttons"):
            card_send_calls2 += 1
        return real_send2(chat_id, text, **options)

    api2.create_topic = revoke_during_topic  # type: ignore[method-assign]
    api2.send_message = count_send2  # type: ignore[method-assign]

    with i18n.use("en"):
        res2 = bridge2.claude_permission({
            "session_id": SESSION, "tool_name": tool_name, "tool_input": tool_input, "cwd": r"C:\proj\code",
        })
        _drain(bridge2)

    assert res2 == {}
    assert card_send_calls2 == 0
    assert not any(msg.get("buttons") for msg in api2.sent())
    assert len(api2.sent()) == 1 and f"{action} is turned off on pc1" in api2.sent()[-1]["text"]
    assert any(
        rec["event"] == "remote_action_disabled" and rec["action"] == action and rec["source"] == "send_card"
        for rec in _audits(bridge2)
    )


# --- R5: narrowed question-notice reply interception ----------------------------------------


def test_question_notice_reply_narrowed_to_disabled_answer_only(tmp_path: Path) -> None:
    # 1) All actions enabled, card send fails permanently -> plain fallback notice -> replying triggers normal send.
    bridge, api, _state, _codex, *_ = _make_bridge(tmp_path / "enabled", actions=REMOTE_ACTIONS)
    real_send = api.send_message

    def fail_card_only(chat_id: int, text: str, **options: Any) -> dict[str, Any]:
        if options.get("buttons"):
            raise TelegramError("Bad Request: message too long", code=400)
        return real_send(chat_id, text, **options)

    api.send_message = fail_card_only  # type: ignore[method-assign]
    event = QuestionEvent(CODEX, THREAD, "Spec", r"C:\proj\demo", "call-fallback", "t1",
                          questions=list(CODEX_QUESTIONS), mode="blocking")
    bridge.on_event(event)
    _drain(bridge)
    assert not bridge.questions and len(api.sent()) == 1
    fallback_msg = api.sent()[-1]
    assert fallback_msg["message_id"] not in bridge._question_notices

    # Restore send_message so confirmation card can be sent on reply (HEAD behavior).
    api.send_message = real_send  # type: ignore[method-assign]
    bridge.handle_update({
        "update_id": 1,
        "message": _message(
            "Fast",
            thread_id=fallback_msg["thread_id"],
            reply_to_message={"message_id": fallback_msg["message_id"], "from": {"id": BOT_ID}},
        ),
    })
    assert len(bridge.pending) == 1
    assert next(iter(bridge.pending.values())).action == "send"

    # Also verify excluded-folder notice while answer is ON is not recorded in _question_notices.
    excl_event = QuestionEvent(CODEX, THREAD, "Private", r"C:\proj\secret", "call-excl", "t2",
                               questions=list(CODEX_QUESTIONS), mode="blocking", excluded=True)
    bridge.on_event(excl_event)
    _drain(bridge)
    assert api.sent()[-1]["message_id"] not in bridge._question_notices

    # 2) Disabled answer -> plain notice IS recorded and replies are intercepted (not sent).
    bridge2, api2, _state2, codex2, *_ = _make_bridge(tmp_path / "disabled", actions=_without("answer"))
    with i18n.use("en"):
        bridge2.on_event(event)
        _drain(bridge2)
    notice = api2.sent()[-1]
    assert notice["message_id"] in bridge2._question_notices
    with i18n.use("en"):
        bridge2.handle_update({
            "update_id": 2,
            "message": _message(
                "Fast",
                thread_id=notice["thread_id"],
                reply_to_message={"message_id": notice["message_id"], "from": {"id": BOT_ID}},
            ),
        })
    assert not bridge2.pending and not codex2.sent
    assert "your reply was not sent" in api2.sent()[-1]["text"]


# --- R6: single-use 30 s dedupe stamp -------------------------------------------------------


def test_disabled_notice_dedupe_is_single_use_within_30s(tmp_path: Path) -> None:
    bridge, api, _state, _codex, _claude, _presence, now = _make_bridge(tmp_path, actions=_without("approve"))

    # Wait #1 arrives via hook -> plain notice pushed and single-use stamp recorded.
    assert bridge.claude_permission({
        "session_id": SESSION, "tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": r"C:\proj\code",
    }) == {}
    _drain(bridge)
    assert len(api.sent()) == 1

    # Duplicate registry report of wait #1 within 30 s -> suppressed and pops the stamp.
    now[0] += 5.0
    bridge.on_event(AttentionEvent(CLAUDE, SESSION, "Task", r"C:\proj\code", "permission prompt", loud=False))
    _drain(bridge)
    assert len(api.sent()) == 1

    # Distinct wait #2 in the same session still within 30 s -> pushed normally (stamp already popped).
    now[0] += 5.0
    bridge.on_event(AttentionEvent(CLAUDE, SESSION, "Task", r"C:\proj\code", "permission prompt", loud=False))
    _drain(bridge)
    assert len(api.sent()) == 2

    # ExitPlanMode with answer off (approve still ON): registry reports "permission prompt",
    # so the first matching permission-prompt alert is deduplicated and a distinct second one pushes.
    bridge2, api2, _s2, _c2, _cl2, _p2, now2 = _make_bridge(tmp_path / "plan", actions=_without("answer"))
    assert bridge2.claude_permission({
        "session_id": SESSION, "tool_name": "ExitPlanMode", "tool_input": PLAN_INPUT, "cwd": r"C:\proj\code",
    }) == {}
    _drain(bridge2)
    assert len(api2.sent()) == 1
    now2[0] += 5.0
    bridge2.on_event(AttentionEvent(CLAUDE, SESSION, "Task", r"C:\proj\code", "permission prompt", loud=False))
    _drain(bridge2)
    assert len(api2.sent()) == 1  # duplicate registry alert for the same ExitPlanMode wait suppressed
    now2[0] += 5.0
    bridge2.on_event(AttentionEvent(CLAUDE, SESSION, "Task", r"C:\proj\code", "permission prompt", loud=False))
    _drain(bridge2)
    assert len(api2.sent()) == 2  # distinct subsequent wait within 30 s pushed normally


# --- R7: runnable command parsing through CLI -----------------------------------------------


def _extract_cli_args(text: str) -> list[str]:
    marker = "config set remote_actions "
    idx = text.index(marker)
    rest = text[idx:]
    # Stop at end of line or trailing punctuation outside the quotes.
    line = rest.splitlines()[0].rstrip(".")
    return shlex.split(line)


def test_refusal_and_doctor_commands_parse_and_save_via_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "running_status", lambda _cfg, timeout=3.0: None)
    bridge, api, state, *_ = _make_bridge(tmp_path, actions=["answer", "stop"])
    state.set_topic(session_key(CODEX, THREAD), 501, "codex")

    # 1) Refusal notice for send preserves existing actions (answer, stop) and adds send in canonical order.
    with i18n.use("en"):
        bridge.handle_update({"update_id": 1, "message": _message("hi", thread_id=501)})
    notice = api.sent()[-1]["text"]
    assert "…" not in notice
    assert 'config set remote_actions "answer,send,stop"' in notice
    argv = _extract_cli_args(notice)
    assert argv == ["config", "set", "remote_actions", "answer,send,stop"]
    assert cli._parse_value("remote_actions", "list[str]", argv[3]) == ["answer", "send", "stop"]
    assert cli.main(argv) == 0
    capsys.readouterr()
    assert Config.load().remote_actions == ["answer", "send", "stop"]

    # 2) Plain /new in General with standalone-like actions renders runnable command adding new.
    bridge.cfg.remote_actions = ["answer", "approve", "send", "stop"]
    with i18n.use("en"):
        bridge.handle_update({"update_id": 2, "message": _message("/new")})
    new_reply = api.sent()[-1]["text"]
    assert "[pc1] new is turned off; enable:" in new_reply
    new_argv = _extract_cli_args(new_reply)
    assert cli.main(new_argv) == 0
    capsys.readouterr()
    assert Config.load().remote_actions == ["answer", "approve", "send", "stop", "new"]

    # 3) doctor's remote_actions fix hint uses the same quoted comma format and saves cleanly via CLI.
    cfg = Config(machine="pc1", remote_actions=["answer", "approve", "send", "stop", "new"], claude_enabled=True)
    with i18n.use("en"):
        doc_item = doctor._check_remote_actions(cfg, lambda _exe: None)
    assert doc_item["level"] == "warn"
    doc_argv = _extract_cli_args(doc_item["fix"])
    assert doc_argv == ["config", "set", "remote_actions", "answer,approve,send,stop"]
    assert cli.main(doc_argv) == 0
    capsys.readouterr()
    assert Config.load().remote_actions == ["answer", "approve", "send", "stop"]


# --- R8(a): audit hygiene & R8(b): wizard tap ordering --------------------------------------


def test_audit_hygiene_rejects_malformed_callback_sentinel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = "SENTINEL_RAW_CB_999"
    bridge, api, *_ = _make_bridge(tmp_path, actions=REMOTE_ACTIONS)
    monkeypatch.setattr(bridge_module, "PERMISSION_POLL_S", 5.0)

    # 1) Malformed perm callback when approve is disabled.
    t = threading.Thread(
        target=lambda: bridge.claude_permission({
            "session_id": SESSION, "tool_name": "Bash", "tool_input": {"command": "echo ok"},
        })
    )
    t.start()
    assert _wait_for(lambda: any(w.message_id is not None for w in bridge.permissions.values()))
    perm_nonce = next(iter(bridge.permissions))
    perm_msg_id = api.sent()[-1]["message_id"]
    bridge.cfg.remote_actions = _without("approve")
    bridge.handle_update({"update_id": 1, "callback_query": _callback(f"perm:{sentinel}:{perm_nonce}", perm_msg_id)})
    t.join(timeout=5)

    # 2) Malformed Codex approval callback when approve is disabled.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.on_event(ApprovalEvent(
        CODEX, THREAD, "Build", r"C:\proj\demo", 19,
        "item/commandExecution/requestApproval", "item-19", "t1", None, "digest-19", "command",
        command="echo ok", reason="test",
    ))
    _drain(bridge)
    ca_nonce = next(iter(bridge.codex_approvals))
    ca_msg_id = api.sent()[-1]["message_id"]
    bridge.cfg.remote_actions = _without("approve")
    bridge.handle_update({"update_id": 2, "callback_query": _callback(f"ca:{sentinel}.0:{ca_nonce}", ca_msg_id)})

    # 3) Malformed question callback when answer is disabled.
    bridge.cfg.remote_actions = list(REMOTE_ACTIONS)
    bridge.on_event(QuestionEvent(CODEX, THREAD, "Spec", r"C:\proj\demo", "call-hygiene", "t1",
                                  questions=list(CODEX_QUESTIONS), mode="blocking"))
    _drain(bridge)
    q_nonce = next(iter(bridge.questions))
    q_msg_id = api.sent()[-1]["message_id"]
    bridge.cfg.remote_actions = _without("answer")
    bridge.handle_update({"update_id": 3, "callback_query": _callback(f"q:{sentinel}.0:{q_nonce}", q_msg_id)})

    # 4) Malformed unknown top-level callback action.
    bridge.handle_update({"update_id": 4, "callback_query": _callback(f"{sentinel}:payload", q_msg_id)})

    raw_audit = bridge.log.audit_path.read_text(encoding="utf-8")
    assert sentinel not in raw_audit
    disabled = [rec for rec in _audits(bridge) if rec["event"] == "remote_action_disabled"]
    assert len(disabled) == 3
    assert all(rec["choice"] == "invalid" for rec in disabled)
    assert {rec["source"] for rec in disabled} == {"permission_choice", "codex_approval_choice", "question_choice"}


def test_wizard_nw_callback_checks_gate_and_answers_before_slow_lookup(tmp_path: Path) -> None:
    bridge, api, _state, codex, *_ = _make_bridge(tmp_path, actions=REMOTE_ACTIONS)
    answered_before_lookup: list[bool] = []
    lookup_calls = 0

    def slow_list_projects() -> list[dict[str, Any]]:
        nonlocal lookup_calls
        lookup_calls += 1
        answered_before_lookup.append(len(api.sent("answer_callback")) > 0)
        return [{"projectId": "p1", "name": "Demo"}]

    codex.list_projects = slow_list_projects  # type: ignore[method-assign]

    # Enabled: _answer(query) MUST run before _wizard_choice / list_projects.
    bridge.handle_update({"update_id": 1, "message": _message("/new@pc1_bot")})
    agent_msg = api.sent()[-1]
    codex_btn = agent_msg["buttons"][0][0][1]
    bridge.handle_update({"update_id": 2, "callback_query": _callback(codex_btn, agent_msg["message_id"])})
    assert lookup_calls == 1
    assert answered_before_lookup == [True]

    # Disabled: gate checked first, list_projects never runs, answered with notice.
    bridge.handle_update({"update_id": 3, "message": _message("/new@pc1_bot")})
    agent_msg2 = api.sent()[-1]
    codex_btn2 = agent_msg2["buttons"][0][0][1]
    bridge.cfg.remote_actions = _without("new")
    with i18n.use("en"):
        bridge.handle_update({"update_id": 4, "callback_query": _callback(codex_btn2, agent_msg2["message_id"])})
    assert lookup_calls == 1  # never called when disabled
    assert "new is turned off on pc1" in api.sent("answer_callback")[-1]["text"]
    assert any(rec["event"] == "remote_action_disabled" and rec["source"] == "wizard_choice"
               for rec in _audits(bridge))
