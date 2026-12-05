"""Opt-in live Telegram Bot API smoke test against a dedicated TEST bot and group.

How to run (only against a dedicated test bot/group prepared with set-token and bind):

    TGBRIDGE_LIVE_VAR_DIR=C:\\path\\to\\test-var TGBRIDGE_LIVE_CHAT_ID=-1001234567890 pytest -m live -k live_telegram

Safety guards:
- Skipped whenever ``TGBRIDGE_LIVE_VAR_DIR`` is unset.
- Protects BOTH the default var dir (without ``AGENT_TG_VAR_DIR``) AND the effective
  var dir captured from the environment when pytest started. Refuses to run (fails clearly,
  before any network call) if ``TGBRIDGE_LIVE_VAR_DIR``, its ``tgbridge/config.json``, or its
  ``tgbridge/bot_token.dpapi`` resolves to either root (including hardlinks, symlinks, and
  junctions), if its ``chat_id`` matches any production ``config.json`` found in those roots,
  or if any present production ``config.json`` is unreadable.
- Always requires an independent ``TGBRIDGE_LIVE_CHAT_ID`` environment variable that parses
  as an integer equal to the live config's ``chat_id``.
- Builds the snapshot ``tgbridge/config.json`` directly from the validated config dict (never
  re-reading ``config.json`` from disk, with ``hook_port`` set to a free port and ``chat_id``
  asserted before any network call) and copies ``tgbridge/bot_token.dpapi`` only after confirming
  distinct file identity from both protected roots, with profile and agent home env vars pointed
  at temp dirs while keeping outer proxy env vars.
- Never calls ``getUpdates`` and never sends to any chat other than the bound test chat.
"""

from __future__ import annotations

import copy
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from agent_telegram import paths, settings
from agent_telegram.tgbridge import config as config_module
from agent_telegram.tgbridge import hooks_install
from agent_telegram.tgbridge.config import Config
from agent_telegram.tgbridge.telegram_api import BotAPI

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SRC_ROOT = Path(config_module.__file__).resolve().parents[2]
VAR_DIR_ENV = "AGENT_TG_VAR_DIR"
LIVE_VAR_DIR_ENV = "TGBRIDGE_LIVE_VAR_DIR"
LIVE_CHAT_ID_ENV = "TGBRIDGE_LIVE_CHAT_ID"
_PROXY_ENV_NAMES = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY")

# Captured at import time, before conftest.py's function-scoped isolated_var runs.
_OUTER_ENV: dict[str, str] = dict(os.environ)
_OUTER_HOME = Path.home()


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


def _expand_path(value: str | Path, *, home: Path | None = None) -> Path:
    """Expand a leading ``~`` against ``home`` (defaults to import-time ``_OUTER_HOME``)."""

    base_home = _OUTER_HOME if home is None else home
    text = os.fspath(value)
    if text == "~":
        return base_home
    if text.startswith(("~/", "~\\")):
        return base_home / text[2:]
    return Path(text)


def _lookup_env_ci(env: Mapping[str, str], name: str) -> str | None:
    """Return the first value for ``name`` in ``env`` matching case-insensitively."""

    if name in env:
        return env[name]
    lower = name.lower()
    if lower in env:
        return env[lower]
    target = name.upper()
    for key, value in env.items():
        if key.upper() == target:
            return value
    return None


def _restore_outer_proxy_env(
    monkeypatch: pytest.MonkeyPatch,
    outer_env: Mapping[str, str] | None = None,
) -> None:
    """Apply outer proxy env vars onto ``os.environ`` once per canonical uppercased name.

    On Windows ``os.environ`` is case-insensitive while ``_OUTER_ENV`` is a plain dict, so
    visiting ``HTTPS_PROXY`` and then ``https_proxy`` would delete the variable just set.
    """

    source_env = _OUTER_ENV if outer_env is None else outer_env
    for name in _PROXY_ENV_NAMES:
        value = _lookup_env_ci(source_env, name)
        if value is not None:
            monkeypatch.setenv(name, value)
            if os.name != "nt":
                monkeypatch.setenv(name.lower(), value)
        else:
            monkeypatch.delenv(name, raising=False)
            if os.name != "nt":
                monkeypatch.delenv(name.lower(), raising=False)


def _same_location(left: str | Path, right: str | Path, *, home: Path | None = None) -> bool:
    left_resolved = _expand_path(left, home=home).resolve(strict=False)
    right_resolved = _expand_path(right, home=home).resolve(strict=False)
    return hooks_install.same_path(left_resolved, right_resolved)


def _same_file_identity(left: Path, right: Path, *, home: Path | None = None) -> bool:
    """Return True if ``left`` and ``right`` identify the same file (links, junctions, hardlinks).

    Never reads or hashes file contents; compares only resolved paths and filesystem identity
    (``os.path.samefile`` / ``st_ino`` + ``st_dev``). Returns False when ``right`` does not exist,
    and fails closed with ``ValueError`` if ``right`` exists but cannot be stat'd.
    """

    left_expanded = _expand_path(left, home=home)
    right_expanded = _expand_path(right, home=home)
    left_resolved = left_expanded.resolve(strict=False)
    right_resolved = right_expanded.resolve(strict=False)
    if hooks_install.same_path(left_resolved, right_resolved):
        return True
    try:
        right_stat = os.stat(right_resolved)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        raise ValueError(
            f"Refusing live Telegram test: cannot inspect file identity of {right_resolved} ({type(exc).__name__})."
        ) from exc
    try:
        left_stat = os.stat(left_resolved)
    except OSError as exc:
        raise ValueError(
            f"Refusing live Telegram test: cannot inspect file identity of {left_resolved} ({type(exc).__name__})."
        ) from exc
    if left_stat.st_ino and right_stat.st_ino and os.path.samestat(left_stat, right_stat):
        return True
    try:
        if os.path.samefile(left_expanded, right_expanded):
            return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        raise ValueError(
            f"Refusing live Telegram test: cannot compare file identity of {left_expanded} and "
            f"{right_expanded} ({type(exc).__name__})."
        ) from exc
    return False


def _refuse_protected_token_file(
    token_file: Path,
    protected_roots: Sequence[tuple[str, Path]],
    *,
    home: Path | None = None,
) -> None:
    """Refuse if ``token_file`` is the same underlying file as any protected root's bot token."""

    for label, root in protected_roots:
        prod_token = root / "tgbridge" / config_module.BOT_TOKEN_FILE
        if _same_file_identity(token_file, prod_token, home=home):
            raise ValueError(
                f"Refusing live Telegram test: {token_file} resolves to the {label}'s "
                f"bot token ({prod_token})."
            )


def _compute_default_var_dir(outer_env: Mapping[str, str], *, home: Path) -> Path:
    """Compute ``settings.var_dir()`` without the var-dir override, using the outer env's profile dirs."""

    saved = {key: os.environ.get(key) for key in (VAR_DIR_ENV, "LOCALAPPDATA", "USERPROFILE", "HOME")}
    try:
        os.environ.pop(VAR_DIR_ENV, None)
        for key in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
            value = _lookup_env_ci(outer_env, key)
            if value is not None:
                os.environ[key] = value
            else:
                os.environ.pop(key, None)
        return _expand_path(settings.var_dir(), home=home).resolve(strict=False)
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value
            else:
                os.environ.pop(key, None)


# Computed once at import time (path only, zero file reads) so offline tests can assert hermeticity.
_REAL_DEFAULT_VAR_DIR = _compute_default_var_dir(_OUTER_ENV, home=_OUTER_HOME)


def _compute_effective_var_dir(outer_env: Mapping[str, str], *, home: Path) -> Path | None:
    """Resolve the outer var-dir override via ``settings.var_dir()``, or None when unset."""

    raw_override = (_lookup_env_ci(outer_env, VAR_DIR_ENV) or "").strip()
    if not raw_override:
        return None
    expanded = _expand_path(raw_override, home=home).resolve(strict=False)
    saved = os.environ.get(VAR_DIR_ENV)
    try:
        os.environ[VAR_DIR_ENV] = str(expanded)
        try:
            return _expand_path(settings.var_dir(), home=home).resolve(strict=False)
        except ValueError:
            return expanded
    finally:
        if saved is not None:
            os.environ[VAR_DIR_ENV] = saved
        else:
            os.environ.pop(VAR_DIR_ENV, None)


def _discover_protected_roots(
    outer_env: Mapping[str, str] | None = None,
    *,
    home: Path | None = None,
) -> list[tuple[str, Path]]:
    """Return all protected production var roots: default root plus effective outer override if distinct."""

    env = _OUTER_ENV if outer_env is None else outer_env
    resolved_home = _OUTER_HOME if home is None else home
    default_dir = _compute_default_var_dir(env, home=resolved_home)
    roots: list[tuple[str, Path]] = [("default var dir", default_dir)]
    effective_dir = _compute_effective_var_dir(env, home=resolved_home)
    if effective_dir is not None and not _same_location(effective_dir, default_dir, home=resolved_home):
        roots.append((f"effective var dir ({VAR_DIR_ENV})", effective_dir))
    return roots


def _read_config_readonly(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from ``path`` without modifying it; None when the file does not exist."""

    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"Config file is unreadable ({type(exc).__name__}): {path}") from exc
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"Config file is unreadable or invalid JSON: {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Config file is not a JSON object: {path}")
    return data


def _parse_required_live_chat_id(raw_chat_id: str) -> int:
    text = (raw_chat_id or "").strip()
    if not text:
        raise ValueError(
            f"Refusing live Telegram test: {LIVE_CHAT_ID_ENV} is required and must match the test group's chat_id."
        )
    try:
        return int(text)
    except ValueError:
        raise ValueError(
            f"Refusing live Telegram test: {LIVE_CHAT_ID_ENV} ({text!r}) is not a valid integer chat_id."
        ) from None


def _validate_live_env(
    *,
    outer_env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> tuple[Path, int, dict[str, Any]]:
    """Validate ``TGBRIDGE_LIVE_VAR_DIR`` and ``TGBRIDGE_LIVE_CHAT_ID`` against all protected roots.

    Returns ``(live_dir, validated_chat_id, validated_config_dict)`` so callers build the snapshot
    from the exact parsed config approved here without re-reading ``config.json`` from disk.
    All checks are strictly local (zero network calls) and fail closed with ``ValueError``.
    """

    resolved_home = _OUTER_HOME if home is None else home
    raw_live_dir = (os.environ.get(LIVE_VAR_DIR_ENV) or "").strip()
    if not raw_live_dir:
        raise ValueError(f"Refusing live Telegram test: {LIVE_VAR_DIR_ENV} is not set.")

    live_dir = _expand_path(raw_live_dir, home=resolved_home).resolve(strict=False)
    protected_roots = _discover_protected_roots(outer_env=outer_env, home=resolved_home)

    for label, root in protected_roots:
        if _same_location(live_dir, root, home=resolved_home):
            raise ValueError(
                f"Refusing live Telegram test: {LIVE_VAR_DIR_ENV} ({live_dir}) resolves to the {label} "
                f"({root}). Point it at a separate test var dir."
            )

    if not live_dir.is_dir():
        raise ValueError(
            f"Refusing live Telegram test: {LIVE_VAR_DIR_ENV} ({live_dir}) does not exist or is not a directory."
        )

    live_cfg_path = live_dir / "tgbridge" / config_module.CONFIG_FILE
    for label, root in protected_roots:
        root_cfg_path = root / "tgbridge" / config_module.CONFIG_FILE
        if _same_location(live_cfg_path, root_cfg_path, home=resolved_home):
            raise ValueError(
                f"Refusing live Telegram test: {live_cfg_path} resolves to the {label}'s config ({root_cfg_path})."
            )

    live_data = _read_config_readonly(live_cfg_path)
    if live_data is None:
        raise ValueError(
            f"Refusing live Telegram test: missing {live_cfg_path}. Run set-token and bind in {live_dir} first."
        )
    live_chat_id = live_data.get("chat_id")
    allowed_users = live_data.get("allowed_user_ids")
    if (
        isinstance(live_chat_id, bool)
        or not isinstance(live_chat_id, int)
        or not isinstance(allowed_users, list)
        or not allowed_users
    ):
        raise ValueError(
            f"Refusing live Telegram test: {live_cfg_path} is not bound (chat_id / allowed_user_ids missing)."
        )

    expected_chat_id = _parse_required_live_chat_id(os.environ.get(LIVE_CHAT_ID_ENV) or "")
    if expected_chat_id != live_chat_id:
        raise ValueError(
            f"Refusing live Telegram test: {LIVE_CHAT_ID_ENV} ({expected_chat_id}) does not match "
            f"chat_id ({live_chat_id}) in {live_cfg_path}."
        )

    for label, root in protected_roots:
        root_cfg_path = root / "tgbridge" / config_module.CONFIG_FILE
        try:
            root_data = _read_config_readonly(root_cfg_path)
        except ValueError as exc:
            raise ValueError(
                f"Refusing live Telegram test: production config in {label} ({root_cfg_path}) is unreadable."
            ) from exc
        if root_data is None:
            continue
        prod_chat_id = root_data.get("chat_id")
        if prod_chat_id is not None and (isinstance(prod_chat_id, bool) or not isinstance(prod_chat_id, int)):
            raise ValueError(
                f"Refusing live Telegram test: production config in {label} ({root_cfg_path}) has an invalid chat_id."
            )
        if prod_chat_id == live_chat_id:
            raise ValueError(
                f"Refusing live Telegram test: chat_id {live_chat_id} in {live_cfg_path} matches the "
                f"{label}'s config ({root_cfg_path}). Use a dedicated TEST group."
            )

    token_file = live_dir / "tgbridge" / config_module.BOT_TOKEN_FILE
    if not token_file.is_file():
        raise ValueError(
            f"Refusing live Telegram test: missing {token_file}. Run set-token in {live_dir} first."
        )
    _refuse_protected_token_file(token_file, protected_roots, home=resolved_home)
    return live_dir, live_chat_id, copy.deepcopy(live_data)


def _prepare_live_snapshot(
    live_dir: Path,
    work_dir: Path,
    validated_config: Mapping[str, Any],
    expected_chat_id: int,
    *,
    protected_roots: Sequence[tuple[str, Path]] | None = None,
    outer_env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> tuple[Path, dict[str, str], dict[str, Path]]:
    """Build an isolated temp snapshot var dir from ``validated_config`` and a verified bot token.

    Never re-reads ``config.json`` from ``live_dir``. Refuses before copying if ``bot_token.dpapi``
    identifies the same underlying file as any protected root's token. Returns
    ``(snapshot_var_dir, subprocess_env, isolated_dirs)``.
    """

    source_env = _OUTER_ENV if outer_env is None else outer_env
    resolved_home = _OUTER_HOME if home is None else home
    roots = (
        list(protected_roots)
        if protected_roots is not None
        else _discover_protected_roots(outer_env=source_env, home=resolved_home)
    )

    snapshot_cfg = copy.deepcopy(dict(validated_config))
    snap_chat_id = snapshot_cfg.get("chat_id")
    if isinstance(snap_chat_id, bool) or snap_chat_id != expected_chat_id:
        raise ValueError(
            f"Refusing live Telegram test: validated config chat_id ({snap_chat_id!r}) does not match "
            f"expected chat_id ({expected_chat_id})."
        )

    token_src = live_dir / "tgbridge" / config_module.BOT_TOKEN_FILE
    if not token_src.is_file():
        raise ValueError(
            f"Refusing live Telegram test: missing {token_src}. Run set-token in {live_dir} first."
        )
    _refuse_protected_token_file(token_src, roots, home=resolved_home)

    snapshot_var = work_dir / "live-snapshot-var"
    snapshot_tg = snapshot_var / "tgbridge"
    snapshot_tg.mkdir(parents=True, exist_ok=True)

    blocked_ports = {8767}
    if isinstance(snapshot_cfg.get("hook_port"), int) and not isinstance(snapshot_cfg.get("hook_port"), bool):
        blocked_ports.add(snapshot_cfg["hook_port"])
    snapshot_cfg["hook_port"] = _free_port(exclude=blocked_ports)

    snapshot_cfg_path = snapshot_tg / config_module.CONFIG_FILE
    snapshot_cfg_path.write_text(
        json.dumps(snapshot_cfg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    written_cfg = _read_config_readonly(snapshot_cfg_path)
    assert written_cfg is not None and not isinstance(written_cfg.get("chat_id"), bool)
    assert written_cfg.get("chat_id") == expected_chat_id

    shutil.copyfile(token_src, snapshot_tg / config_module.BOT_TOKEN_FILE)

    isolated_dirs = {
        "home": work_dir / "home",
        "appdata": work_dir / "appdata",
        "localappdata": work_dir / "localappdata",
        "claude": work_dir / "claude",
        "codex": work_dir / "codex",
        "logs": work_dir / "logs",
    }
    for directory in isolated_dirs.values():
        directory.mkdir(parents=True, exist_ok=True)

    existing_pythonpath = _lookup_env_ci(source_env, "PYTHONPATH") or ""
    overrides = {
        VAR_DIR_ENV: str(snapshot_var),
        "TGBRIDGE_LOG_DIR": str(isolated_dirs["logs"]),
        "USERPROFILE": str(isolated_dirs["home"]),
        "HOME": str(isolated_dirs["home"]),
        "APPDATA": str(isolated_dirs["appdata"]),
        "LOCALAPPDATA": str(isolated_dirs["localappdata"]),
        "CLAUDE_CONFIG_DIR": str(isolated_dirs["claude"]),
        "CODEX_HOME": str(isolated_dirs["codex"]),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": os.pathsep.join([str(_SRC_ROOT)] + ([existing_pythonpath] if existing_pythonpath else [])),
    }
    remove_upper = {"TGBRIDGE_API_BASE", *(key.upper() for key in overrides)}
    env = {key: value for key, value in source_env.items() if key.upper() not in remove_upper}
    env.update(overrides)
    return snapshot_var, env, isolated_dirs


@pytest.mark.live
def test_live_telegram_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt-in end-to-end smoke test against a dedicated real Telegram TEST bot and group."""

    raw_live_dir = (os.environ.get(LIVE_VAR_DIR_ENV) or "").strip()
    if not raw_live_dir:
        pytest.skip(f"Set {LIVE_VAR_DIR_ENV} and {LIVE_CHAT_ID_ENV} to run the live Telegram smoke test.")

    # All validation and snapshot creation complete locally before any network call.
    try:
        live_dir, expected_chat_id, validated_cfg = _validate_live_env()
        snapshot_var, env, isolated_dirs = _prepare_live_snapshot(
            live_dir,
            tmp_path,
            validated_cfg,
            expected_chat_id,
        )
    except ValueError as exc:
        pytest.fail(str(exc))

    snapshot_cfg = _read_config_readonly(snapshot_var / "tgbridge" / config_module.CONFIG_FILE)
    assert snapshot_cfg is not None and not isinstance(snapshot_cfg.get("chat_id"), bool)
    assert snapshot_cfg.get("chat_id") == expected_chat_id

    # Step 1: doctor --push --json in a subprocess pointed at the isolated snapshot only.
    completed = subprocess.run(
        [sys.executable, "-B", "-m", "agent_telegram.tgbridge", "doctor", "--push", "--json"],
        cwd=str(snapshot_var),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60.0,
        creationflags=_NO_WINDOW,
    )
    assert completed.stdout.strip(), f"doctor produced no JSON output (rc={completed.returncode}): {completed.stderr}"
    checks = json.loads(completed.stdout)
    assert isinstance(checks, list), f"Unexpected doctor JSON payload: {checks!r}"
    by_id = {item["id"]: item for item in checks if isinstance(item, dict) and "id" in item}
    for check_id in ("token", "telegram", "binding", "group", "bot_rights", "push"):
        assert check_id in by_id, f"Missing doctor check {check_id!r}"
        assert by_id[check_id]["level"] == "ok", f"doctor check {check_id!r} failed: {by_id[check_id]}"

    # Step 2: create topic, send, edit, delete message, and close topic via BotAPI against the snapshot only.
    monkeypatch.setenv(VAR_DIR_ENV, str(snapshot_var))
    monkeypatch.setenv("TGBRIDGE_LOG_DIR", str(isolated_dirs["logs"]))
    monkeypatch.setenv("USERPROFILE", str(isolated_dirs["home"]))
    monkeypatch.setenv("HOME", str(isolated_dirs["home"]))
    monkeypatch.setenv("APPDATA", str(isolated_dirs["appdata"]))
    monkeypatch.setenv("LOCALAPPDATA", str(isolated_dirs["localappdata"]))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(isolated_dirs["claude"]))
    monkeypatch.setenv("CODEX_HOME", str(isolated_dirs["codex"]))
    monkeypatch.delenv("TGBRIDGE_API_BASE", raising=False)
    _restore_outer_proxy_env(monkeypatch)

    cfg = Config.load()
    assert cfg.chat_id == expected_chat_id
    token = config_module.load_bot_token()
    assert token, "Could not decrypt bot token from live snapshot var dir"
    proxy = config_module.resolve_proxy(cfg)

    topic_name = f"atg-live-{secrets.token_hex(4)}"
    with BotAPI(token, proxy=proxy) as api:
        thread_id = api.create_topic(expected_chat_id, topic_name)
        assert isinstance(thread_id, int) and thread_id > 0
        message_id: int | None = None
        deleted = False
        try:
            sent = api.send_message(
                expected_chat_id,
                f"Live smoke test ({topic_name})",
                thread_id=thread_id,
                silent=True,
                parse_mode=None,
            )
            message_id = int(sent["message_id"])
            edited = api.edit_message(
                expected_chat_id,
                message_id,
                f"Live smoke test edited ({topic_name})",
                parse_mode=None,
            )
            assert isinstance(edited, dict) and int(edited["message_id"]) == message_id
            # Call deleteMessage directly so API/permission failures surface instead of being suppressed.
            assert api.call("deleteMessage", {"chat_id": expected_chat_id, "message_id": message_id}) is True
            deleted = True
        finally:
            if message_id is not None and not deleted:
                api.delete_message(expected_chat_id, message_id)
            api.close_topic(expected_chat_id, thread_id)


# -- Offline unit tests for the live-smoke refusal guards and snapshot isolation ----------


def _seed_fake_var(
    root: Path,
    *,
    chat_id: int | None = -100999000999,
    with_token: bool = True,
    token_bytes: bytes = b"placeholder",
    hook_port: int = 8767,
) -> Path:
    tg = root / "tgbridge"
    tg.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"allowed_user_ids": [42], "hook_port": hook_port}
    if chat_id is not None:
        payload["chat_id"] = chat_id
    (tg / config_module.CONFIG_FILE).write_text(json.dumps(payload), encoding="utf-8")
    if with_token:
        (tg / config_module.BOT_TOKEN_FILE).write_bytes(token_bytes)
    return root


def _is_under_dir(path: Path, root: Path) -> bool:
    try:
        return path.resolve(strict=False).is_relative_to(root.resolve(strict=False))
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def _hermetic_live_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> tuple[Path, Path] | None:
    """Keep every offline test hermetic: default-root discovery resolves strictly inside ``tmp_path``."""

    if request.node.get_closest_marker("live") is not None:
        return None

    fake_pkg = tmp_path / "fake-package"
    outer_home = tmp_path / "outer-home"
    outer_localappdata = tmp_path / "outer-localappdata"
    outer_home.mkdir(parents=True, exist_ok=True)
    outer_localappdata.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(paths, "PACKAGE_ROOT", fake_pkg)
    monkeypatch.setattr(settings, "PACKAGE_ROOT", fake_pkg)
    monkeypatch.setattr(
        sys.modules[__name__],
        "_OUTER_ENV",
        {
            "LOCALAPPDATA": str(outer_localappdata),
            "USERPROFILE": str(outer_home),
            "HOME": str(outer_home),
        },
    )
    monkeypatch.setattr(sys.modules[__name__], "_OUTER_HOME", outer_home)

    real_read_config = _read_config_readonly
    real_same_file_identity = _same_file_identity

    def guarded_read_config(path: Path) -> dict[str, Any] | None:
        assert not _is_under_dir(path, _REAL_DEFAULT_VAR_DIR), (
            f"Offline test attempted to open real default var dir: {path}"
        )
        return real_read_config(path)

    def guarded_same_file_identity(left: Path, right: Path, *, home: Path | None = None) -> bool:
        for candidate in (left, right):
            assert not _is_under_dir(_expand_path(candidate, home=home), _REAL_DEFAULT_VAR_DIR), (
                f"Offline test attempted to stat real default var dir: {candidate}"
            )
        return real_same_file_identity(left, right, home=home)

    monkeypatch.setattr(sys.modules[__name__], "_read_config_readonly", guarded_read_config)
    monkeypatch.setattr(sys.modules[__name__], "_same_file_identity", guarded_same_file_identity)

    default_root = _compute_default_var_dir(_OUTER_ENV, home=_OUTER_HOME)
    assert _is_under_dir(default_root, tmp_path)
    assert not _same_location(default_root, _REAL_DEFAULT_VAR_DIR)
    return default_root, outer_home


def test_live_guard_refuses_effective_var_dir(
    _hermetic_live_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_root, outer_home = _hermetic_live_roots
    _seed_fake_var(default_root, chat_id=-100999000001)
    prod_dir = _seed_fake_var(outer_home / "prod-var", chat_id=-100999000111)
    monkeypatch.setitem(_OUTER_ENV, VAR_DIR_ENV, str(prod_dir))
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(prod_dir))
    monkeypatch.setenv(LIVE_CHAT_ID_ENV, "-100999000111")

    roots = _discover_protected_roots()
    assert len(roots) == 2
    assert roots[0][1] == default_root
    assert roots[1][1] == prod_dir.resolve()

    with pytest.raises(ValueError, match="effective var dir"):
        _validate_live_env()

    # Tilde expansion uses _OUTER_HOME even when USERPROFILE is isolated elsewhere.
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, "~/prod-var")
    with pytest.raises(ValueError, match="effective var dir"):
        _validate_live_env()


def test_live_guard_refuses_default_var_dir_even_when_override_is_set(
    tmp_path: Path,
    _hermetic_live_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_root, _outer_home = _hermetic_live_roots
    _seed_fake_var(default_root, chat_id=-100999000001)
    prod_dir = _seed_fake_var(tmp_path / "prod-var", chat_id=-100999000111)
    monkeypatch.setitem(_OUTER_ENV, VAR_DIR_ENV, str(prod_dir))
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(default_root))
    monkeypatch.setenv(LIVE_CHAT_ID_ENV, "-100999000001")

    with pytest.raises(ValueError, match="resolves to the default var dir"):
        _validate_live_env()

    # A separate live dir reusing the temp default root's chat_id is also refused.
    matching_default = _seed_fake_var(tmp_path / "match-default-live", chat_id=-100999000001)
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(matching_default))
    monkeypatch.setenv(LIVE_CHAT_ID_ENV, "-100999000001")
    with pytest.raises(ValueError, match="default var dir"):
        _validate_live_env()

    # Corrupt default-root config fails closed even when the effective root and live dir are valid.
    (default_root / "tgbridge" / config_module.CONFIG_FILE).write_text("{corrupt", encoding="utf-8")
    distinct_live = _seed_fake_var(tmp_path / "distinct-live", chat_id=-100999000222)
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(distinct_live))
    monkeypatch.setenv(LIVE_CHAT_ID_ENV, "-100999000222")
    with pytest.raises(ValueError, match="default var dir.*is unreadable"):
        _validate_live_env()


def test_live_guard_refuses_matching_or_unreadable_effective_config(
    tmp_path: Path,
    _hermetic_live_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_root, _outer_home = _hermetic_live_roots
    _seed_fake_var(default_root, chat_id=-100999000001)
    prod_dir = _seed_fake_var(tmp_path / "prod-var", chat_id=-100999000111)
    live_dir = _seed_fake_var(tmp_path / "live-var", chat_id=-100999000111)
    monkeypatch.setitem(_OUTER_ENV, VAR_DIR_ENV, str(prod_dir))
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(live_dir))
    monkeypatch.setenv(LIVE_CHAT_ID_ENV, "-100999000111")

    with pytest.raises(ValueError, match="effective var dir"):
        _validate_live_env()

    # Hardlinked config.json pointing at production config.json is also refused.
    linked_dir = tmp_path / "linked-live"
    (linked_dir / "tgbridge").mkdir(parents=True)
    (linked_dir / "tgbridge" / config_module.BOT_TOKEN_FILE).write_bytes(b"placeholder")
    try:
        os.link(
            prod_dir / "tgbridge" / config_module.CONFIG_FILE,
            linked_dir / "tgbridge" / config_module.CONFIG_FILE,
        )
    except OSError:
        pass
    else:
        monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(linked_dir))
        with pytest.raises(ValueError, match="resolves to the effective var dir"):
            _validate_live_env()

    # Unreadable/corrupt production config fails closed even when chat_id is otherwise valid.
    corrupt_prod = tmp_path / "corrupt-prod"
    (corrupt_prod / "tgbridge").mkdir(parents=True)
    (corrupt_prod / "tgbridge" / config_module.CONFIG_FILE).write_text("{corrupt", encoding="utf-8")
    distinct_live = _seed_fake_var(tmp_path / "distinct-live", chat_id=-100999000222)
    monkeypatch.setitem(_OUTER_ENV, VAR_DIR_ENV, str(corrupt_prod))
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(distinct_live))
    monkeypatch.setenv(LIVE_CHAT_ID_ENV, "-100999000222")

    with pytest.raises(ValueError, match="is unreadable"):
        _validate_live_env()


@pytest.mark.parametrize("raw_chat_id", [None, "", "   ", "not-an-int", "-100999000333"])
def test_live_guard_requires_matching_live_chat_id_env(
    tmp_path: Path,
    _hermetic_live_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    raw_chat_id: str | None,
) -> None:
    default_root, _outer_home = _hermetic_live_roots
    _seed_fake_var(default_root, chat_id=-100999000001)
    prod_dir = _seed_fake_var(tmp_path / "prod-var", chat_id=-100999000111)
    live_dir = _seed_fake_var(tmp_path / "live-var", chat_id=-100999000222)
    monkeypatch.setitem(_OUTER_ENV, VAR_DIR_ENV, str(prod_dir))
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(live_dir))
    if raw_chat_id is None:
        monkeypatch.delenv(LIVE_CHAT_ID_ENV, raising=False)
    else:
        monkeypatch.setenv(LIVE_CHAT_ID_ENV, raw_chat_id)

    with pytest.raises(ValueError, match=LIVE_CHAT_ID_ENV):
        _validate_live_env()


def test_live_guard_accepts_distinct_var_dir_and_matching_chat_id(
    tmp_path: Path,
    _hermetic_live_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_root, _outer_home = _hermetic_live_roots
    _seed_fake_var(default_root, chat_id=-100999000001)
    prod_dir = _seed_fake_var(tmp_path / "prod-var", chat_id=-100999000111)
    live_dir = _seed_fake_var(tmp_path / "live-var", chat_id=-100999000222)
    monkeypatch.setitem(_OUTER_ENV, VAR_DIR_ENV, str(prod_dir))
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(live_dir))
    monkeypatch.setenv(LIVE_CHAT_ID_ENV, "-100999000222")

    resolved_dir, chat_id, validated_cfg = _validate_live_env()
    assert resolved_dir == live_dir.resolve()
    assert chat_id == -100999000222
    assert validated_cfg["chat_id"] == -100999000222


def test_live_snapshot_isolates_env_overrides_hook_port_and_preserves_proxy(
    tmp_path: Path,
    _hermetic_live_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_root, _outer_home = _hermetic_live_roots
    _seed_fake_var(default_root, chat_id=-100999000001)
    live_dir = _seed_fake_var(tmp_path / "live-var", chat_id=-100999000222, hook_port=8767)
    (live_dir / "tgbridge" / "state.json").write_text('{"locked": true}', encoding="utf-8")
    original_cfg_bytes = (live_dir / "tgbridge" / config_module.CONFIG_FILE).read_bytes()
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(live_dir))
    monkeypatch.setenv(LIVE_CHAT_ID_ENV, "-100999000222")

    resolved_dir, chat_id, validated_cfg = _validate_live_env()
    fake_op = tmp_path / "fake-operator"
    outer = {
        "HTTPS_PROXY": "http://127.0.0.1:7897",
        "HTTP_PROXY": "http://127.0.0.1:7897",
        "TGBRIDGE_API_BASE": "http://127.0.0.1:1",
        "USERPROFILE": str(fake_op),
        "HOME": str(fake_op),
        "APPDATA": str(fake_op / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(fake_op / "AppData" / "Local"),
        "CLAUDE_CONFIG_DIR": str(fake_op / ".claude"),
        "CODEX_HOME": str(fake_op / ".codex"),
    }

    snapshot_var, env, isolated = _prepare_live_snapshot(
        resolved_dir,
        tmp_path / "work",
        validated_cfg,
        chat_id,
        outer_env=outer,
        home=fake_op,
    )

    assert (live_dir / "tgbridge" / config_module.CONFIG_FILE).read_bytes() == original_cfg_bytes
    assert (snapshot_var / "tgbridge" / config_module.BOT_TOKEN_FILE).read_bytes() == b"placeholder"
    assert not (snapshot_var / "tgbridge" / "state.json").exists()

    snap_cfg = json.loads((snapshot_var / "tgbridge" / config_module.CONFIG_FILE).read_text(encoding="utf-8"))
    assert snap_cfg["chat_id"] == -100999000222
    assert isinstance(snap_cfg["hook_port"], int) and 1 <= snap_cfg["hook_port"] <= 65535
    assert snap_cfg["hook_port"] != 8767

    assert env[VAR_DIR_ENV] == str(snapshot_var)
    assert "TGBRIDGE_API_BASE" not in env
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7897"
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7897"
    assert env["USERPROFILE"] == str(isolated["home"])
    assert env["HOME"] == str(isolated["home"])
    assert env["APPDATA"] == str(isolated["appdata"])
    assert env["LOCALAPPDATA"] == str(isolated["localappdata"])
    assert env["CLAUDE_CONFIG_DIR"] == str(isolated["claude"])
    assert env["CODEX_HOME"] == str(isolated["codex"])


def test_live_snapshot_uses_validated_config_when_disk_config_changes(
    tmp_path: Path,
    _hermetic_live_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_root, _outer_home = _hermetic_live_roots
    _seed_fake_var(default_root, chat_id=-100999000001)
    prod_dir = _seed_fake_var(tmp_path / "prod-var", chat_id=-100999000111)
    live_dir = _seed_fake_var(tmp_path / "live-var", chat_id=-100999000222, hook_port=8767)
    monkeypatch.setitem(_OUTER_ENV, VAR_DIR_ENV, str(prod_dir))
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(live_dir))
    monkeypatch.setenv(LIVE_CHAT_ID_ENV, "-100999000222")

    resolved_dir, validated_chat_id, validated_cfg = _validate_live_env()

    # Replace config.json on disk after validation with the production chat_id.
    (live_dir / "tgbridge" / config_module.CONFIG_FILE).write_text(
        json.dumps({"chat_id": -100999000111, "allowed_user_ids": [42], "hook_port": 8767}),
        encoding="utf-8",
    )

    snapshot_var, _env, _isolated = _prepare_live_snapshot(
        resolved_dir,
        tmp_path / "work",
        validated_cfg,
        validated_chat_id,
    )
    snap_cfg = json.loads((snapshot_var / "tgbridge" / config_module.CONFIG_FILE).read_text(encoding="utf-8"))
    assert snap_cfg["chat_id"] == -100999000222

    # Mismatched expected_chat_id vs validated_config is refused before writing a snapshot.
    with pytest.raises(ValueError, match="validated config chat_id"):
        _prepare_live_snapshot(
            resolved_dir,
            tmp_path / "work-mismatch",
            validated_cfg,
            -100999000111,
        )


def test_live_guard_and_snapshot_refuse_hardlinked_production_token(
    tmp_path: Path,
    _hermetic_live_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_root, _outer_home = _hermetic_live_roots
    _seed_fake_var(default_root, chat_id=-100999000001, token_bytes=b"fake-default-prod-token")
    prod_dir = _seed_fake_var(tmp_path / "prod-var", chat_id=-100999000111, token_bytes=b"fake-effective-prod-token")
    monkeypatch.setitem(_OUTER_ENV, VAR_DIR_ENV, str(prod_dir))

    # 1) Hardlink to fake production token in the temp effective root is refused by _validate_live_env.
    linked_eff = _seed_fake_var(tmp_path / "linked-eff", chat_id=-100999000222, with_token=False)
    prod_token = prod_dir / "tgbridge" / config_module.BOT_TOKEN_FILE
    live_token = linked_eff / "tgbridge" / config_module.BOT_TOKEN_FILE
    os.link(prod_token, live_token)

    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(linked_eff))
    monkeypatch.setenv(LIVE_CHAT_ID_ENV, "-100999000222")
    with pytest.raises(ValueError, match=r"effective var dir.*bot token"):
        _validate_live_env()

    # 2) Hardlink to fake production token in the temp default root is also refused.
    linked_def = _seed_fake_var(tmp_path / "linked-def", chat_id=-100999000222, with_token=False)
    default_token = default_root / "tgbridge" / config_module.BOT_TOKEN_FILE
    os.link(default_token, linked_def / "tgbridge" / config_module.BOT_TOKEN_FILE)
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(linked_def))
    with pytest.raises(ValueError, match=r"default var dir.*bot token"):
        _validate_live_env()

    # 3) TOCTOU: swapping the live token to a hardlink after validation is refused before copying.
    swapped_live = _seed_fake_var(tmp_path / "swapped-live", chat_id=-100999000222, token_bytes=b"test-only-token")
    monkeypatch.setenv(LIVE_VAR_DIR_ENV, str(swapped_live))
    resolved_dir, validated_chat_id, validated_cfg = _validate_live_env()

    swapped_token = swapped_live / "tgbridge" / config_module.BOT_TOKEN_FILE
    swapped_token.unlink()
    os.link(prod_token, swapped_token)

    work_dir = tmp_path / "work-refused"
    with pytest.raises(ValueError, match=r"effective var dir.*bot token"):
        _prepare_live_snapshot(resolved_dir, work_dir, validated_cfg, validated_chat_id)
    assert not (work_dir / "live-snapshot-var" / "tgbridge" / config_module.BOT_TOKEN_FILE).exists()

    # 4) Directory junction pointing tgbridge/ at the protected root is also refused before copying.
    if os.name == "nt":
        import _winapi

        junc_live = tmp_path / "junction-live"
        junc_live.mkdir()
        _winapi.CreateJunction(str(prod_dir / "tgbridge"), str(junc_live / "tgbridge"))
        junc_work = tmp_path / "work-junction-refused"
        with pytest.raises(ValueError, match=r"effective var dir.*bot token"):
            _prepare_live_snapshot(junc_live, junc_work, validated_cfg, validated_chat_id)
        assert not (junc_work / "live-snapshot-var" / "tgbridge" / config_module.BOT_TOKEN_FILE).exists()


def test_live_direct_proxy_env_preserves_windows_case_insensitive_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    if os.name != "nt":
        monkeypatch.delenv("https_proxy", raising=False)

    outer_upper = {"HTTPS_PROXY": "http://127.0.0.1:1"}
    _restore_outer_proxy_env(monkeypatch, outer_env=outer_upper)

    assert os.environ["HTTPS_PROXY"] == "http://127.0.0.1:1"
    assert os.environ["https_proxy"] == "http://127.0.0.1:1"
    assert "HTTP_PROXY" not in os.environ
    assert "http_proxy" not in os.environ

    monkeypatch.setattr(config_module, "proxy_listening", lambda url, timeout=0.3: url == "http://127.0.0.1:1")
    monkeypatch.setattr(config_module, "_system_proxy", lambda: None)
    assert config_module.resolve_proxy(Config(proxy=None)) == "http://127.0.0.1:1"

    # Lowercase-only outer env is also restored without getting deleted.
    outer_lower = {"https_proxy": "http://127.0.0.1:2"}
    _restore_outer_proxy_env(monkeypatch, outer_env=outer_lower)
    assert os.environ["HTTPS_PROXY"] == "http://127.0.0.1:2"
    assert os.environ["https_proxy"] == "http://127.0.0.1:2"
