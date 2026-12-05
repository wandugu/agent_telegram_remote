# 更新记录

[English](CHANGELOG.md) | **中文**

## 0.1.1 - 2026-12-06

### 新增

- `doctor` 检查本机安装和 Telegram 绑定。`install_task.ps1 -Action Check` 运行 `doctor --push`，发送一条静默测试消息。
- `remote_actions` 可以逐项开启远程写入权限，也可以在桥运行时撤销权限。
- `install_task.ps1 -Action Remove -Purge` 经确认后删除本机状态目录。只有目录里全是本工具自己的文件时才会删除；桥还在运行时拒绝删除。
- [安全说明](SECURITY_zh.md) 介绍信任边界、权限和漏洞报告方式。
- 本地模拟 Telegram 服务、离线运行桥进程的测试，以及手动启用的真实 Telegram 连通测试。

### 变更

- 已安装的 Claude Code hooks 如果仍使用旧的解释器路径、端口或格式，桥会尝试修复。升级或移动目录后，先运行 `uv sync`，再运行 `install_task.ps1 -Action Install`。
- 独立发行版默认关闭 `new`。
- Install 在桥响应后刷新已安装的 hooks，并运行 `doctor --push`。

### 修复

- 会话读取器的警告和异常现在会记入 `bridge.log`。之前日志处理器仍在监听旧名称。
- 从 Telegram 切换语言时，配置文件缺失或无效会直接拒绝，不会重新创建或覆盖配置。
- 群人数无法核对时继续保持锁定。安全锁定期间发送 `/lock` 会保留原锁定原因，推送仍只显示标题。
- 即使状态文件写入失败，锁定也会清除待确认请求并撤销全部允许。后台 Claude 启动前会再次检查锁定状态和这次确认是否有效。排队的 Codex 消息要求状态文件明确显示已解锁。
- 转发、引用或过期的 `/stop`、`/new` 和 `/unlock` 不再打开确认卡片。
- 本机状态、`doctor` 和 `config show` 显示代理地址时省去登录信息。

### 安全

- `TGBRIDGE_API_BASE` 只接受带明确端口的本机回环 HTTP 地址，生效时直接连接该地址。
- 配置文件缺失或损坏，或 `remote_actions` 值无效时，所有远程写入权限都会关闭。

## 0.1.0 - 2026-11-13

- 首次公开发布。
