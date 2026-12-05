"""Defaults for the independently installed Telegram bridge."""

DEFAULT_LANGUAGE = "en"
ANTIGRAVITY_ENABLED = False
PI_ENABLED = False
DSH_ENABLED = False
RESTART_COMMAND = r"powershell -ExecutionPolicy Bypass -File .\install_task.ps1 -Action Install"
REMOTE_ACTIONS = ("answer", "approve", "send", "stop")
