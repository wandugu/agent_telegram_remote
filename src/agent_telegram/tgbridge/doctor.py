"""One-shot installation and health checks for the Telegram bridge.

    .\\.venv\\Scripts\\python.exe -m agent_telegram doctor [--push] [--json] [--task-name NAME]

Every check returns ``{id, level, message, fix}`` with level in
``ok | warn | error | skip``. Exit code: 0 when every check is ok/skip,
3 when warnings exist without errors, 1 when any error exists.

Never calls ``getUpdates`` (or any update-consuming Bot API method):
doing so while the bridge is running would trigger HTTP 409 Conflict
and could security-lock the bridge.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus, unquote, urlsplit

from agent_telegram import distribution, settings
from agent_telegram.i18n import tr
from agent_telegram.tgbridge import bridge as bridge_module
from agent_telegram.tgbridge import config as config_module
from agent_telegram.tgbridge import headless, hooks_install, redact
from agent_telegram.tgbridge import state as state_module
from agent_telegram.tgbridge import telegram_api
from agent_telegram.tgbridge.config import Config
from agent_telegram.tgbridge.telegram_api import BotAPI, TelegramError

TASK_NAME = "AgentTelegram-Bridge"
POLL_STALE_S = 120.0
SCHTASKS_TIMEOUT_S = 15.0
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_XML_DECL_RE = re.compile(r"^\s*<\?xml[^?]*\?>")
_URI_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,31}://)[^\s/?#'\"<>(),;\x00-\x1f\x7f-\U0010ffff]+@")
_RAW_URI_USERINFO_RE = re.compile(r"(?i)^[a-z][a-z0-9+.-]{0,31}://([^/?#]+)@")
_PERCENT_HEX_RE = re.compile(r"%[0-9A-F]{2}")
_ASSIGN_BREAK_RE = re.compile(r"[\s,;\"'=]")
_SAFE_PS_TOKEN_RE = re.compile(r"^[A-Za-z0-9._\\-]+$")

LEVEL_ICONS = {
    "ok": "✅",
    "warn": "⚠️",
    "error": "❌",
    "skip": "⏭",
}

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_WARN = 3


def _item(check_id: str, level: str, message: str, fix: str = "") -> dict[str, str]:
    return {"id": check_id, "level": level, "message": message, "fix": fix}


def _ps_quote(value: str) -> str:
    if _SAFE_PS_TOKEN_RE.fullmatch(value):
        return value
    return "'" + value.replace("'", "''") + "'"


def _install_command(task_name: str = TASK_NAME) -> str:
    """Install/re-register task command for the active distribution."""
    cmd = distribution.RESTART_COMMAND.replace("-Action Restart", "-Action Install")
    if task_name != TASK_NAME:
        if "install_task.ps1" in cmd:
            return f"{cmd} -TaskName {_ps_quote(task_name)}"
        return tr('{cmd} (task {name})', cmd=cmd, name=task_name)
    return cmd


def _restart_command(task_name: str = TASK_NAME) -> str:
    """Restart task command for the active distribution."""
    cmd = distribution.RESTART_COMMAND
    if task_name != TASK_NAME:
        if "install_task.ps1" in cmd:
            return f"{cmd} -TaskName {_ps_quote(task_name)}"
        return tr('{cmd} (task {name})', cmd=cmd, name=task_name)
    return cmd


def _secret_variants(raw: str) -> set[str]:
    """Collect raw, percent-decoded and percent-encoded forms for an exact secret (>= 1 char)."""
    if not raw:
        return set()
    variants = {raw}
    decoded = unquote(raw)
    if decoded:
        variants.add(decoded)
        encoded = quote(decoded, safe="")
        if encoded:
            variants.add(encoded)
            variants.add(_PERCENT_HEX_RE.sub(lambda m: m.group(0).lower(), encoded))
        if " " in decoded:
            variants.add(quote_plus(decoded))
    raw_encoded = quote(raw, safe="")
    if raw_encoded:
        variants.add(raw_encoded)
        variants.add(_PERCENT_HEX_RE.sub(lambda m: m.group(0).lower(), raw_encoded))
    return {item for item in variants if item}


def _extract_proxy_secrets(urls: list[str | None]) -> tuple[set[str], set[str]]:
    """Collect (exact_secrets, uri_userinfo_literals) from proxy URLs for dynamic value cleaning."""
    exact_secrets: set[str] = set()
    uri_userinfo: set[str] = set()
    for url in urls:
        raw = (url or "").strip()
        if not raw:
            continue
        try:
            parts = urlsplit(raw)
        except ValueError:
            match = _RAW_URI_USERINFO_RE.match(raw)
            if match:
                userinfo = match.group(1)
                uri_userinfo.add(userinfo)
                decoded_userinfo = unquote(userinfo)
                if decoded_userinfo:
                    uri_userinfo.add(decoded_userinfo)
                exact_secrets.update(_secret_variants(userinfo))
                user, sep, pwd = userinfo.partition(":")
                if user:
                    exact_secrets.update(_secret_variants(user))
                if sep and pwd:
                    exact_secrets.update(_secret_variants(pwd))
            continue
        if "@" in parts.netloc:
            userinfo = parts.netloc.rpartition("@")[0]
            if userinfo:
                uri_userinfo.add(userinfo)
                decoded_userinfo = unquote(userinfo)
                if decoded_userinfo:
                    uri_userinfo.add(decoded_userinfo)
                exact_secrets.update(_secret_variants(userinfo))
        if parts.username:
            exact_secrets.update(_secret_variants(parts.username))
        if parts.password:
            exact_secrets.update(_secret_variants(parts.password))
        if parts.username and parts.password:
            pair = f"{parts.username}:{parts.password}"
            decoded_pair = f"{unquote(parts.username)}:{unquote(parts.password)}"
            uri_userinfo.add(pair)
            if decoded_pair:
                uri_userinfo.add(decoded_pair)
            exact_secrets.update(_secret_variants(pair))
            exact_secrets.update(_secret_variants(decoded_pair))
    return exact_secrets, uri_userinfo


def _replace_outside_marks(text: str, pattern: re.Pattern[str] | None, mark: str) -> str:
    if pattern is None or not text:
        return text
    parts = text.split(mark)
    return mark.join(pattern.sub(lambda _m: mark, part) for part in parts)


def _build_cleaner(
    *,
    token: str | None,
    hook_token: str | None,
    proxy_urls: list[str | None],
) -> Callable[[Any], str]:
    """Build a dynamic-value cleaner; fixed templates and command hints are never passed here."""
    redactor = redact.Redactor()
    exact_secrets: set[str] = set()
    if token:
        exact_secrets.update(_secret_variants(token))
        _bot_id, _sep, secret = token.partition(":")
        if secret:
            exact_secrets.update(_secret_variants(secret))
    if hook_token:
        exact_secrets.update(_secret_variants(hook_token))
    proxy_secrets, uri_userinfo = _extract_proxy_secrets(proxy_urls)
    exact_secrets.update(proxy_secrets)

    ordered_userinfo = sorted(uri_userinfo, key=lambda item: (-len(item), item))
    uri_userinfo_re = (
        re.compile(
            r"(?i)(\b[a-z][a-z0-9+.-]{0,31}://)(?:"
            + "|".join(map(re.escape, ordered_userinfo))
            + r")@"
        )
        if ordered_userinfo
        else None
    )
    ordered_pre = sorted(
        (item for item in exact_secrets if _ASSIGN_BREAK_RE.search(item)),
        key=lambda item: (-len(item), item),
    )
    pre_exact_re = re.compile("|".join(map(re.escape, ordered_pre))) if ordered_pre else None
    ordered_exact = sorted(exact_secrets, key=lambda item: (-len(item), item))
    exact_re = re.compile("|".join(map(re.escape, ordered_exact))) if ordered_exact else None

    def _clean(value: Any) -> str:
        if value is None:
            return ""
        cleaned = str(value)
        if not cleaned:
            return ""
        mark = tr('‹redacted›')
        if uri_userinfo_re is not None:
            cleaned = uri_userinfo_re.sub(r"\1", cleaned)
        cleaned = _URI_USERINFO_RE.sub(r"\1", cleaned)
        cleaned = telegram_api._scrub(cleaned, token or "")
        cleaned = _replace_outside_marks(cleaned, pre_exact_re, mark)
        cleaned = redactor(cleaned)
        cleaned = _replace_outside_marks(cleaned, exact_re, mark)
        return cleaned

    return _clean


def query_scheduled_task(task_name: str = TASK_NAME) -> str | None:
    """Read the Windows scheduled task XML, or None when the task does not exist."""
    completed = subprocess.run(
        ["schtasks", "/Query", "/TN", task_name, "/XML"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=SCHTASKS_TIMEOUT_S,
        creationflags=_NO_WINDOW,
    )
    if completed.returncode != 0:
        return None
    raw = completed.stdout
    if isinstance(raw, bytes):
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw[:64]:
            return raw.decode("utf-16", errors="replace")
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return raw.decode("mbcs", errors="replace")
    return str(raw)


def parse_task_command(xml_text: str) -> str | None:
    """Extract the <Command> path from Windows Task Scheduler XML."""
    if not xml_text or not xml_text.strip():
        return None
    cleaned = _XML_DECL_RE.sub("", xml_text, count=1).strip()
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError:
        return None
    for elem in root.iter():
        if elem.tag == "Exec" or elem.tag.endswith("}Exec"):
            for child in elem:
                if child.tag == "Command" or child.tag.endswith("}Command"):
                    text = (child.text or "").strip().strip('"').strip("'")
                    if text:
                        return text
    for elem in root.iter():
        if elem.tag == "Command" or elem.tag.endswith("}Command"):
            text = (elem.text or "").strip().strip('"').strip("'")
            if text:
                return text
    return None


def _read_state_readonly() -> dict[str, Any] | None:
    """Read state.json without touching or renaming damaged files; propagates OSError."""
    raw = config_module._read_bytes(config_module.tg_dir() / state_module.STATE_FILE)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _port_listening(host: str, port: int) -> bool:
    return config_module.proxy_listening(f"http://{host}:{port}")


def _make_api(cfg: Config, token: str, proxy: str | None) -> BotAPI:
    return BotAPI(token, proxy=proxy)


def _check_python(
    ver: tuple[int, ...],
    scripts_dir: Path,
    clean: Callable[[Any], str],
) -> dict[str, str]:
    ver_str = ".".join(str(part) for part in ver[:3])
    clean_scripts = clean(scripts_dir)
    if tuple(ver[:2]) >= (3, 11):
        return _item(
            "python",
            "ok",
            tr('Python {version} ({scripts_dir})', version=ver_str, scripts_dir=clean_scripts),
        )
    return _item(
        "python",
        "error",
        tr('Python {version} is older than 3.11 ({scripts_dir})', version=ver_str, scripts_dir=clean_scripts),
        tr('Install Python 3.11+ and recreate .venv with uv sync'),
    )


def _check_token(
    token: str | None,
    clean: Callable[[Any], str],
) -> dict[str, str]:
    if token:
        return _item("token", "ok", tr('Bot token is saved and decryptable'))
    token_file = config_module.tg_dir() / config_module.BOT_TOKEN_FILE
    try:
        exists = token_file.is_file()
    except OSError as exc:
        return _item(
            "token",
            "error",
            tr('Failed to read bot token: {error}', error=clean(exc)),
            ".\\.venv\\Scripts\\python.exe -m agent_telegram set-token",
        )
    if exists:
        return _item(
            "token",
            "error",
            tr('Bot token file exists but could not be decrypted or is invalid'),
            ".\\.venv\\Scripts\\python.exe -m agent_telegram set-token",
        )
    return _item(
        "token",
        "error",
        tr('Bot token is not set'),
        ".\\.venv\\Scripts\\python.exe -m agent_telegram set-token",
    )


def _check_proxy(
    cfg: Config,
    proxy: str | None,
    proxy_listening_fn: Callable[[str], bool],
    clean: Callable[[Any], str],
) -> dict[str, str]:
    if cfg.proxy is not None:
        configured = cfg.proxy.strip()
        if not configured:
            return _item("proxy", "ok", tr('Direct connection (configured)'))
        display = clean(config_module.public_url(proxy or configured))
        if proxy and proxy_listening_fn(proxy):
            return _item("proxy", "ok", tr('Configured proxy {proxy} (listening)', proxy=display))
        return _item(
            "proxy",
            "warn",
            tr('Configured proxy {proxy} is not listening', proxy=display),
            tr('Start the proxy, or run: .\\.venv\\Scripts\\python.exe -m agent_telegram config set proxy auto'),
        )
    if proxy:
        return _item("proxy", "ok", tr('Auto-detected proxy {proxy}', proxy=clean(config_module.public_url(proxy))))
    return _item("proxy", "ok", tr('Direct connection (auto; no local proxy listening)'))


def _check_telegram(
    token: str | None,
    api: Any,
    clean: Callable[[Any], str],
) -> tuple[dict[str, str], dict[str, Any] | None]:
    if not token:
        return _item("telegram", "skip", tr('Skipped: bot token is not set')), None
    if api is None:
        return _item(
            "telegram",
            "error",
            tr('Failed to create Telegram API client'),
            ".\\.venv\\Scripts\\python.exe -m agent_telegram set-token",
        ), None
    try:
        me = api.get_me()
    except (TelegramError, OSError, ValueError) as exc:
        return _item(
            "telegram",
            "error",
            tr('Telegram getMe failed: {error}', error=clean(exc)),
            tr('Check the proxy/network, or verify the token: .\\.venv\\Scripts\\python.exe -m agent_telegram set-token'),
        ), None
    if not isinstance(me, dict) or me.get("id") is None:
        return _item(
            "telegram",
            "error",
            tr('Telegram getMe returned an unexpected response'),
            tr('Check the proxy/network, or verify the token: .\\.venv\\Scripts\\python.exe -m agent_telegram set-token'),
        ), None
    username = clean(str(me.get("username") or "-"))
    return _item(
        "telegram",
        "ok",
        tr('Connected as @{username} (id {bot_id})', username=username, bot_id=clean(me["id"])),
    ), me


def _check_binding(cfg: Config) -> dict[str, str]:
    if cfg.bound:
        return _item(
            "binding",
            "ok",
            tr('Bound to chat {chat_id} ({count} allowed users)', chat_id=cfg.chat_id, count=len(cfg.allowed_user_ids)),
        )
    return _item(
        "binding",
        "error",
        tr('No group or allowed user is bound yet'),
        ".\\.venv\\Scripts\\python.exe -m agent_telegram bind",
    )


def _check_group(
    cfg: Config,
    api: Any,
    telegram_ok: bool,
    clean: Callable[[Any], str],
) -> dict[str, str]:
    if not telegram_ok:
        return _item("group", "skip", tr('Skipped: Telegram API check did not pass'))
    if not cfg.bound:
        return _item("group", "skip", tr('Skipped: group is not bound'))
    assert cfg.chat_id is not None
    try:
        chat = api.get_chat(cfg.chat_id)
    except TelegramError as exc:
        return _item(
            "group",
            "error",
            tr('getChat failed: {error}', error=clean(exc)),
            tr('Ensure the bot is in the group, or rebind: .\\.venv\\Scripts\\python.exe -m agent_telegram bind'),
        )
    if not isinstance(chat, dict):
        return _item(
            "group",
            "error",
            tr('getChat returned an unexpected response'),
            ".\\.venv\\Scripts\\python.exe -m agent_telegram bind",
        )
    chat_type = str(chat.get("type") or "")
    title = clean(str(chat.get("title") or cfg.chat_id))
    if chat_type != "supergroup":
        return _item(
            "group",
            "error",
            tr('Chat {chat_id} has type {chat_type}, not supergroup',
               chat_id=cfg.chat_id, chat_type=clean(chat_type) if chat_type else tr('unknown')),
            tr('Convert the group to a supergroup with Topics enabled, then run: .\\.venv\\Scripts\\python.exe -m agent_telegram bind'),
        )
    if not chat.get("is_forum"):
        return _item(
            "group",
            "error",
            tr('Supergroup {title} does not have Topics enabled', title=title),
            tr('Enable Topics in the Telegram group settings'),
        )
    return _item("group", "ok", tr('Supergroup {title} has Topics enabled', title=title))


def _check_bot_rights(
    cfg: Config,
    api: Any,
    me: dict[str, Any] | None,
    group_ok: bool,
    clean: Callable[[Any], str],
) -> dict[str, str]:
    if not group_ok or me is None:
        return _item("bot_rights", "skip", tr('Skipped: group check did not pass'))
    assert cfg.chat_id is not None
    try:
        member = api.call("getChatMember", {"chat_id": cfg.chat_id, "user_id": me["id"]})
    except TelegramError as exc:
        return _item(
            "bot_rights",
            "error",
            tr('getChatMember failed: {error}', error=clean(exc)),
            tr('Make the bot an administrator in the group with Manage Topics enabled'),
        )
    if not isinstance(member, dict):
        return _item(
            "bot_rights",
            "error",
            tr('getChatMember returned an unexpected response'),
            tr('Make the bot an administrator in the group with Manage Topics enabled'),
        )
    status = str(member.get("status") or "")
    can_manage = bool(member.get("can_manage_topics"))
    if status != "administrator":
        return _item(
            "bot_rights",
            "error",
            tr('Bot status in the group is {status}, not administrator',
               status=clean(status) if status else tr('unknown')),
            tr('Make the bot an administrator in the group with Manage Topics enabled'),
        )
    if not can_manage:
        return _item(
            "bot_rights",
            "error",
            tr('Bot is an administrator but lacks Manage Topics permission'),
            tr('Enable Manage Topics for the bot in the group administrator settings'),
        )
    return _item("bot_rights", "ok", tr('Bot is an administrator with Manage Topics permission'))


def _check_members(
    cfg: Config,
    api: Any,
    group_ok: bool,
    clean: Callable[[Any], str],
) -> dict[str, str]:
    if not group_ok:
        return _item("members", "skip", tr('Skipped: group check did not pass'))
    assert cfg.chat_id is not None
    try:
        count = int(api.member_count(cfg.chat_id))
    except (TelegramError, TypeError, ValueError) as exc:
        return _item(
            "members",
            "error",
            tr('getChatMemberCount failed: {error}', error=clean(exc)),
            tr('Check bot access to the group'),
        )
    owners = len(cfg.allowed_user_ids)
    expected = owners + cfg.expected_bots
    if count <= expected:
        return _item(
            "members",
            "ok",
            tr('{count} members (limit {expected}: {owners} allowed users + {bots} expected_bots)',
               count=count, expected=expected, owners=owners, bots=cfg.expected_bots),
        )
    needed = max(1, count - owners)
    return _item(
        "members",
        "warn",
        tr('{count} members exceeds allowed users ({owners}) + expected_bots ({bots}) = {expected}',
           count=count, owners=owners, bots=cfg.expected_bots, expected=expected),
        tr('Remove extra members, or raise expected_bots: .\\.venv\\Scripts\\python.exe -m agent_telegram config set expected_bots {needed}',
           needed=needed),
    )


def _check_webhook(
    api: Any,
    telegram_ok: bool,
    clean: Callable[[Any], str],
) -> dict[str, str]:
    if not telegram_ok:
        return _item("webhook", "skip", tr('Skipped: Telegram API check did not pass'))
    try:
        info = api.webhook_info()
    except TelegramError as exc:
        return _item(
            "webhook",
            "error",
            tr('getWebhookInfo failed: {error}', error=clean(exc)),
            tr('Check network connectivity to Telegram'),
        )
    if not isinstance(info, dict):
        return _item(
            "webhook",
            "warn",
            tr('getWebhookInfo returned an unexpected response'),
            tr('Check Telegram API connectivity or rerun doctor'),
        )
    raw_url = info.get("url")
    if raw_url is not None and not isinstance(raw_url, str):
        return _item(
            "webhook",
            "warn",
            tr('getWebhookInfo returned an unexpected response'),
            tr('Check Telegram API connectivity or rerun doctor'),
        )
    url = (raw_url or "").strip()
    if not url:
        return _item("webhook", "ok", tr('No webhook is set'))
    return _item(
        "webhook",
        "error",
        tr('Webhook is set ({url}); this conflicts with polling and will lock the bridge',
           url=clean(config_module.public_url(url))),
        tr('Delete the webhook, or /revoke the bot token in @BotFather if you did not set it'),
    )


def _check_task(
    expected_pythonw: Path,
    task_query_fn: Callable[[str], str | None],
    clean: Callable[[Any], str],
    task_name: str = TASK_NAME,
) -> dict[str, str]:
    install_cmd = _install_command(task_name)
    display_name = clean(task_name)
    try:
        xml_text = task_query_fn(task_name)
    except (OSError, subprocess.SubprocessError) as exc:
        return _item(
            "task",
            "error",
            tr('Failed to query scheduled task {name}: {error}', name=display_name, error=clean(exc)),
            install_cmd,
        )
    if xml_text is None:
        return _item(
            "task",
            "error",
            tr('Scheduled task {name} is not installed', name=display_name),
            install_cmd,
        )
    command = parse_task_command(xml_text)
    if not command:
        return _item(
            "task",
            "error",
            tr('Scheduled task {name} has no readable <Command> in its XML', name=display_name),
            install_cmd,
        )
    if not hooks_install.same_path(command, expected_pythonw):
        return _item(
            "task",
            "error",
            tr('Scheduled task {name} runs {actual}, expected {expected}',
               name=display_name, actual=clean(command), expected=clean(expected_pythonw)),
            install_cmd,
        )
    return _item("task", "ok", tr('Scheduled task {name} uses {command}', name=display_name, command=clean(command)))


def _check_bridge(
    cfg: Config,
    scripts_dir: Path,
    running_status_fn: Callable[[Config], dict[str, Any] | None],
    port_listening_fn: Callable[[str, int], bool],
    state_data: dict[str, Any] | None,
    clock: Callable[[], float],
    clean: Callable[[Any], str],
    task_name: str = TASK_NAME,
) -> dict[str, str]:
    install_cmd = _install_command(task_name)
    restart_cmd = _restart_command(task_name)
    status = running_status_fn(cfg)
    if status is None:
        if port_listening_fn("127.0.0.1", cfg.hook_port):
            return _item(
                "bridge",
                "error",
                tr('Bridge is not answering, and another program is using 127.0.0.1:{port}', port=cfg.hook_port),
                tr('Stop the other program or change hook_port: .\\.venv\\Scripts\\python.exe -m agent_telegram config set hook_port <PORT>'),
            )
        return _item(
            "bridge",
            "error",
            tr('Bridge is not running on 127.0.0.1:{port}', port=cfg.hook_port),
            install_cmd,
        )
    errors: list[str] = []
    warns: list[str] = []
    fix_parts: list[str] = []
    need_install = False
    need_restart = False
    stale_poll = False

    running_dir = status.get("python_dir")
    running_version = status.get("version")
    older_bridge = not isinstance(running_dir, str) or not running_dir.strip()
    if older_bridge:
        warns.append(tr('older bridge version running; restart to load this version'))
        need_restart = True
    else:
        if not hooks_install.same_path(running_dir, scripts_dir):
            errors.append(
                tr('running from {actual}, expected {expected}', actual=clean(running_dir), expected=clean(scripts_dir))
            )
            need_install = True

        if str(running_version or "") != bridge_module.VERSION:
            actual_ver = clean(running_version) if running_version else tr('unknown')
            errors.append(
                tr('running version {actual}, expected {expected}',
                   actual=actual_ver, expected=bridge_module.VERSION)
            )
            need_restart = True

        now = clock()
        last_poll = status.get("last_poll_ok_at")
        if isinstance(last_poll, (int, float)) and not isinstance(last_poll, bool) and math.isfinite(float(last_poll)):
            age = now - float(last_poll)
            if age > POLL_STALE_S:
                warns.append(tr('last successful getUpdates was {age}s ago', age=int(age)))
                stale_poll = True
        elif last_poll is None:
            started = status.get("started_at")
            if isinstance(started, (int, float)) and not isinstance(started, bool) and math.isfinite(float(started)):
                age = now - float(started)
                if age > POLL_STALE_S:
                    warns.append(tr('no successful getUpdates since start ({age}s ago)', age=int(age)))
                    stale_poll = True
        else:
            warns.append(tr('last_poll_ok_at is not a valid timestamp'))
            stale_poll = True

    if status.get("locked") is True:
        reason = str(status.get("locked_reason") or "").strip()
        if not reason:
            if isinstance(state_data, dict) and state_data.get("locked") is True:
                reason = str(state_data.get("locked_reason") or "").strip()
        if reason:
            warns.append(tr('bridge is locked ({reason})', reason=clean(reason)))
        else:
            warns.append(tr('bridge is locked'))
        bot = clean(str(status.get("bot") or cfg.bot_username or "").strip())
        if bot:
            fix_parts.append(tr('Send /unlock@{bot} in Telegram after resolving the cause', bot=bot))
        else:
            fix_parts.append(tr('Send /unlock in Telegram after resolving the cause'))

    if need_install:
        fix_parts.insert(0, install_cmd)
    elif need_restart:
        fix_parts.insert(0, restart_cmd)
    if stale_poll:
        if need_install or need_restart:
            fix_parts.append(tr('Check bridge.log and proxy connectivity'))
        else:
            fix_parts.append(tr('Check bridge.log and proxy connectivity, or restart: {cmd}', cmd=restart_cmd))
    fix_parts = list(dict.fromkeys(part for part in fix_parts if part))

    if errors:
        return _item("bridge", "error", tr('; ').join(errors + warns), tr('; ').join(fix_parts))
    if warns:
        return _item("bridge", "warn", tr('; ').join(warns), tr('; ').join(fix_parts))
    return _item(
        "bridge",
        "ok",
        tr('Running (version {version}, {scripts_dir})',
           version=clean(running_version), scripts_dir=clean(running_dir)),
    )


def _check_hooks(
    cfg: Config,
    expected_pythonw: Path,
    claude_home_fn: Callable[[], Path],
    hooks_status_fn: Callable[[Path], dict[str, Any]],
    clean: Callable[[Any], str],
) -> dict[str, str]:
    status = hooks_status_fn(claude_home_fn())
    if status.get("error"):
        return _item(
            "hooks",
            "error",
            tr('Failed to read Claude settings.json: {error}', error=clean(status["error"])),
            tr('Fix ~/.claude/settings.json and run: .\\.venv\\Scripts\\python.exe -m agent_telegram hooks install'),
        )
    ours = status.get("ours") or {}
    if not ours:
        return _item(
            "hooks",
            "warn",
            tr('No hooks installed (Codex-only? otherwise run hooks install)'),
            ".\\.venv\\Scripts\\python.exe -m agent_telegram hooks install",
        )
    issues: list[str] = []
    disable_all = bool(status.get("disable_all_hooks"))
    if disable_all:
        issues.append(tr('disableAllHooks is true in settings.json'))
    ports = list(status.get("ports") or [])
    if ports != [cfg.hook_port]:
        issues.append(
            tr('hook ports {actual}, expected [{expected}]', actual=ports, expected=cfg.hook_port)
        )
    wrong_commands = [
        cmd for cmd in (status.get("commands") or [])
        if not hooks_install.same_path(cmd, expected_pythonw)
    ]
    if wrong_commands:
        issues.append(
            tr('hook command {commands}, expected {expected}',
               commands=tr(', ').join(clean(cmd) for cmd in wrong_commands), expected=clean(expected_pythonw))
        )
    missing = list(status.get("missing_commands") or [])
    if missing:
        issues.append(tr('missing hook interpreter: {commands}', commands=tr(', ').join(clean(cmd) for cmd in missing)))
    outdated = list(status.get("outdated") or [])
    if outdated:
        issues.append(tr('outdated hooks: {events}', events=tr(', ').join(clean(ev) for ev in outdated)))
    if not status.get("installed") or not status.get("http_installed"):
        issues.append(tr('some tgbridge hooks are missing'))

    if issues:
        fixes: list[str] = []
        if disable_all:
            fixes.append(tr('Set disableAllHooks to false in ~/.claude/settings.json'))
        if len(issues) > (1 if disable_all else 0):
            fixes.append(".\\.venv\\Scripts\\python.exe -m agent_telegram hooks install")
        return _item("hooks", "error", tr('; ').join(issues), tr('; ').join(fixes))
    total = sum(int(count) for count in ours.values())
    return _item("hooks", "ok", tr('{count} hooks installed (port {port})', count=total, port=cfg.hook_port))


def _check_agents(
    cfg: Config,
    claude_exe_fn: Callable[[str], Path | None],
    codex_home_fn: Callable[[], Path],
    clean: Callable[[Any], str],
) -> dict[str, str]:
    ok_parts: list[str] = []
    warn_parts: list[str] = []
    fixes: list[str] = []

    if cfg.claude_enabled:
        found = claude_exe_fn(cfg.claude_exe)
        if found is not None:
            ok_parts.append(tr('Claude CLI: {path}', path=clean(found)))
        else:
            warn_parts.append(tr('Claude CLI not found (/new and resume need it)'))
            fixes.append(tr('Install Claude Code or set claude_exe: .\\.venv\\Scripts\\python.exe -m agent_telegram config set claude_exe <PATH>'))

    if cfg.codex_enabled:
        codex_dir = Path(codex_home_fn())
        if codex_dir.is_dir():
            ok_parts.append(tr('Codex home: {path}', path=clean(codex_dir)))
        else:
            warn_parts.append(tr('Codex home does not exist ({path})', path=clean(codex_dir)))
            fixes.append(tr('Run Codex once, or disable it: .\\.venv\\Scripts\\python.exe -m agent_telegram config set codex_enabled false'))

    if not cfg.claude_enabled and not cfg.codex_enabled:
        return _item("agents", "ok", tr('Both Claude and Codex are disabled in config'))
    if warn_parts:
        return _item("agents", "warn", tr('; ').join(warn_parts + ok_parts), tr('; ').join(fixes))
    return _item("agents", "ok", tr('; ').join(ok_parts))


def _check_remote_actions(
    cfg: Config,
    claude_exe_fn: Callable[[str], Path | None],
    bridge_status: dict[str, Any] | None = None,
    task_name: str = TASK_NAME,
) -> dict[str, str]:
    raw = getattr(cfg, "remote_actions", None)
    allowed = set(distribution.REMOTE_ACTIONS if raw is None else raw)
    enabled = [action for action in config_module.REMOTE_ACTIONS if action in allowed]
    enabled_text = ", ".join(enabled) if enabled else tr('none')
    warns: list[str] = []
    fixes: list[str] = []
    if isinstance(bridge_status, dict):
        if "remote_actions" not in bridge_status:
            restart_cmd = _restart_command(task_name)
            warns.append(
                tr('running bridge does not apply remote_actions changes live (older version); restart: {cmd}',
                   cmd=restart_cmd)
            )
            fixes.append(restart_cmd)
        else:
            running_raw = bridge_status.get("remote_actions")
            if isinstance(running_raw, list) and all(isinstance(item, str) for item in running_raw):
                running_norm = config_module.normalize_remote_actions(running_raw)
                if running_norm is None:
                    running_text = tr('unknown')
                    differs = True
                else:
                    running_text = ", ".join(running_norm) if running_norm else tr('none')
                    differs = running_norm != enabled
            else:
                running_text = tr('unknown')
                differs = True
            if differs:
                warns.append(
                    tr('running bridge uses {running}; saved config says {saved}',
                       running=running_text, saved=enabled_text)
                )
                fixes.append(_restart_command(task_name))
    if "new" in enabled and cfg.claude_enabled and claude_exe_fn(cfg.claude_exe) is None:
        without_new = [action for action in enabled if action != "new"]
        warns.append(tr('new is enabled, but Claude CLI was not found'))
        fixes.append(
            tr('Install Claude Code, set claude_exe, or remove new from remote_actions: .\\.venv\\Scripts\\python.exe -m agent_telegram config set remote_actions "{actions}"',
               actions=",".join(without_new))
        )
    if warns:
        return _item(
            "remote_actions",
            "warn",
            tr('Enabled: {actions} ({reasons})', actions=enabled_text, reasons=tr('; ').join(warns)),
            tr('; ').join(fixes),
        )
    return _item("remote_actions", "ok", tr('Enabled: {actions}', actions=enabled_text))


def _check_push(
    cfg: Config,
    api: Any,
    telegram_ok: bool,
    group_ok: bool,
    clean: Callable[[Any], str],
) -> dict[str, str]:
    if not telegram_ok:
        return _item("push", "skip", tr('Skipped: Telegram API check did not pass'))
    if not cfg.bound:
        return _item("push", "skip", tr('Skipped: group is not bound'))
    if not group_ok:
        return _item("push", "skip", tr('Skipped: group check did not pass'))
    assert cfg.chat_id is not None
    try:
        api.send_message(cfg.chat_id, tr('🧪 [{v0}] Test push', v0=cfg.machine), silent=True)
    except TelegramError as exc:
        return _item(
            "push",
            "error",
            tr('Test push failed: {error}', error=clean(exc)),
            tr('Check bot permissions in the group and network connectivity'),
        )
    return _item("push", "ok", tr('Silent test message sent to chat {chat_id}', chat_id=cfg.chat_id))


def run_checks(
    *,
    push: bool = False,
    task_name: str = TASK_NAME,
    cfg: Config | None = None,
    load_config: Callable[[], Config] | None = None,
    load_token: Callable[[], str | None] | None = None,
    load_hook_token: Callable[[], str | None] | None = None,
    api_factory: Callable[[Config, str], Any] | None = None,
    running_status_fn: Callable[[Config], dict[str, Any] | None] | None = None,
    port_listening_fn: Callable[[str, int], bool] | None = None,
    proxy_listening_fn: Callable[[str], bool] | None = None,
    resolve_proxy_fn: Callable[[Config], str | None] | None = None,
    task_query_fn: Callable[[str], str | None] | None = None,
    hooks_status_fn: Callable[[Path], dict[str, Any]] | None = None,
    claude_exe_fn: Callable[[str], Path | None] | None = None,
    codex_home_fn: Callable[[], Path] | None = None,
    claude_home_fn: Callable[[], Path] | None = None,
    state_reader_fn: Callable[[], dict[str, Any] | None] | None = None,
    executable: Path | str | None = None,
    python_version: tuple[int, ...] | None = None,
    clock: Callable[[], float] | None = None,
) -> list[dict[str, str]]:
    """Run all doctor checks in order and return the structured list."""
    from agent_telegram.tgbridge import cli as cli_module

    effective_task_name = (task_name or "").strip() or TASK_NAME
    config_error: OSError | None = None
    if cfg is None:
        try:
            cfg = (load_config or Config.load)()
        except OSError as exc:
            config_error = exc
            cfg = Config()
            cfg.machine = config_module.default_machine()

    load_token = load_token or config_module.load_bot_token
    load_hook_token = load_hook_token or (lambda: config_module.hook_token(create=False))
    running_status_fn = running_status_fn or cli_module.running_status
    port_listening_fn = port_listening_fn or _port_listening
    proxy_listening_fn = proxy_listening_fn or config_module.proxy_listening
    resolve_proxy_fn = resolve_proxy_fn or config_module.resolve_proxy
    task_query_fn = task_query_fn or query_scheduled_task
    hooks_status_fn = hooks_status_fn or (lambda home: hooks_install.status(claude_home=home))
    claude_exe_fn = claude_exe_fn or headless.find_claude_exe
    codex_home_fn = codex_home_fn or settings.codex_home
    claude_home_fn = claude_home_fn or config_module.claude_home
    state_reader_fn = state_reader_fn or _read_state_readonly
    clock = clock or time.time

    ver = python_version if python_version is not None else tuple(sys.version_info[:3])
    exe = Path(executable) if executable is not None else Path(sys.executable)
    scripts_dir = exe.parent
    expected_pythonw = scripts_dir / "pythonw.exe"

    token: str | None = None
    token_error: OSError | None = None
    try:
        token = load_token()
    except OSError as exc:
        token_error = exc

    proxy = resolve_proxy_fn(cfg)
    hook_tok: str | None = None
    try:
        hook_tok = load_hook_token()
    except OSError:
        hook_tok = None

    clean = _build_cleaner(token=token, hook_token=hook_tok, proxy_urls=[cfg.proxy, proxy])

    results: list[dict[str, str]] = []
    results.append(_check_python(ver, scripts_dir, clean))

    if config_error is not None:
        results.append(
            _item(
                "config",
                "error",
                tr('Failed to read config.json: {error}', error=clean(config_error)),
                tr('Check file permissions on config.json'),
            )
        )

    if token_error is not None:
        results.append(
            _item(
                "token",
                "error",
                tr('Failed to read bot token: {error}', error=clean(token_error)),
                ".\\.venv\\Scripts\\python.exe -m agent_telegram set-token",
            )
        )
    else:
        results.append(_check_token(token, clean))

    results.append(_check_proxy(cfg, proxy, proxy_listening_fn, clean))

    api: Any = None
    close_api = False
    api_error: BaseException | None = None
    if token:
        try:
            if api_factory is not None:
                api = api_factory(cfg, token)
            else:
                api = _make_api(cfg, token, proxy)
                close_api = True
        except Exception as exc:  # noqa: BLE001
            api_error = exc

    try:
        if api_error is not None:
            tg_result = _item(
                "telegram",
                "error",
                tr('Telegram getMe failed: {error}', error=clean(api_error)),
                tr('Check the proxy/network, or verify the token: .\\.venv\\Scripts\\python.exe -m agent_telegram set-token'),
            )
            me = None
        else:
            tg_result, me = _check_telegram(token, api, clean)
        results.append(tg_result)
        telegram_ok = tg_result["level"] == "ok"

        binding_result = _check_binding(cfg)
        results.append(binding_result)

        group_result = _check_group(cfg, api, telegram_ok, clean)
        results.append(group_result)
        group_ok = group_result["level"] == "ok"

        results.append(_check_bot_rights(cfg, api, me, group_ok, clean))
        results.append(_check_members(cfg, api, group_ok, clean))
        results.append(_check_webhook(api, telegram_ok, clean))
        results.append(_check_task(expected_pythonw, task_query_fn, clean, effective_task_name))

        state_data: dict[str, Any] | None = None
        try:
            state_data = state_reader_fn()
        except OSError as exc:
            results.append(
                _item(
                    "state",
                    "error",
                    tr('Failed to read state.json: {error}', error=clean(exc)),
                    tr('Check file permissions on state.json'),
                )
            )
        bridge_status = running_status_fn(cfg)
        results.append(
            _check_bridge(
                cfg,
                scripts_dir,
                lambda _cfg: bridge_status,
                port_listening_fn,
                state_data,
                clock,
                clean,
                effective_task_name,
            )
        )
        results.append(_check_hooks(cfg, expected_pythonw, claude_home_fn, hooks_status_fn, clean))
        claude_found_cache: dict[str, Path | None] = {}

        def _cached_claude_exe(configured: str) -> Path | None:
            if configured not in claude_found_cache:
                claude_found_cache[configured] = claude_exe_fn(configured)
            return claude_found_cache[configured]

        results.append(_check_agents(cfg, _cached_claude_exe, codex_home_fn, clean))
        results.append(_check_remote_actions(cfg, _cached_claude_exe, bridge_status, effective_task_name))
        if push:
            results.append(_check_push(cfg, api, telegram_ok, group_ok, clean))
    finally:
        if close_api and api is not None and hasattr(api, "close"):
            api.close()

    return results


def exit_code(results: list[dict[str, str]]) -> int:
    if any(item["level"] == "error" for item in results):
        return EXIT_ERROR
    if any(item["level"] == "warn" for item in results):
        return EXIT_WARN
    return EXIT_OK


def format_line(item: dict[str, str]) -> str:
    icon = LEVEL_ICONS.get(item["level"], "?")
    line = f"{icon} {item['id']}: {item['message']}"
    if item["level"] != "ok" and item.get("fix"):
        line += tr(' — Fix: {fix}', fix=item["fix"])
    return line


def cmd_doctor(args: argparse.Namespace) -> int:
    results = run_checks(
        push=bool(getattr(args, "push", False)),
        task_name=str(getattr(args, "task_name", TASK_NAME) or TASK_NAME),
    )
    if getattr(args, "as_json", False):
        if sys.stdout is not None:
            print(json.dumps(results, ensure_ascii=False, indent=2), flush=True)
    else:
        for item in results:
            if sys.stdout is not None:
                print(format_line(item), flush=True)
    return exit_code(results)
