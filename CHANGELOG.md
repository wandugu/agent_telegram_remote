# Changelog

**English** | [中文](CHANGELOG_zh.md)

## 0.1.1 - 2026-12-06

### Added

- `doctor` checks the local setup and Telegram binding. `install_task.ps1 -Action Check` runs `doctor --push` to send a silent test message.
- `remote_actions` lets you enable each category of remote write and revoke it while the bridge is running.
- `install_task.ps1 -Action Remove -Purge` removes the local state directory after confirmation. It deletes only a directory that holds nothing but this tool's own files, and refuses while a bridge is still running.
- [Security documentation](SECURITY.md) describes trust boundaries, permissions and vulnerability reporting.
- A local fake Telegram server, offline bridge process tests and an opt-in live Telegram smoke test.

### Changed

- The bridge repairs existing Claude Code hooks when their interpreter path, port or format is stale. After an upgrade or move, run `uv sync` and then `install_task.ps1 -Action Install`.
- The standalone build disables `new` by default.
- Install refreshes existing hooks when the bridge responds and runs `doctor --push`.

### Fixed

- Warnings and exceptions from conversation sources now reach `bridge.log`. The handler used to listen to an outdated logger name.
- Telegram language changes leave missing or invalid configuration files alone.
- Unlock keeps writes locked when the group member count is unavailable. `/lock` preserves an existing security lock and title-only pushes.
- Locking clears pending confirmations and revokes Allow all even if the state file cannot be saved. Background Claude rechecks the lock and confirmation before launch. Queued Codex messages require an explicitly unlocked state file before sending.
- Forwarded, quoted and stale `/stop`, `/new` and `/unlock` commands cannot open confirmation cards.
- Local status, `doctor` and `config show` display proxy addresses without login details.

### Security

- `TGBRIDGE_API_BASE` accepts only loopback HTTP with an explicit port and connects directly when an override is accepted.
- A missing or corrupt config, or an invalid `remote_actions` value, disables all remote writes.

## 0.1.0 - 2026-11-13

- Initial public release.
