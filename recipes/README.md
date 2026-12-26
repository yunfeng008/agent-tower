# Recipes（零耦合独立脚本配方）

这里的脚本**零内部依赖**，可以脱离 `Open-Jarvis` 单独拷贝使用，也可以通过环境变量与 Cron / Webhook 接入控制塔。

| 目录 | 用途 | 单独使用 |
| :--- | :--- | :--- |
| `server-health-guard/health_guard.sh` | 只读 SSH + Docker 容器检查 + 配置流式快照 + 昨日漂移 diff + HTTP 探活 + 自动轮转 | `SSH_TARGET=user@host bash recipes/server-health-guard/health_guard.sh` |
| `local-whisper-flow/transcribe_flow.sh` | 本地语音转写服务上传、轮询与 `docx`/`txt`/摘要导出 | `TRANSCRIBE_URL=http://127.0.0.1:8765 bash recipes/local-whisper-flow/transcribe_flow.sh audio.m4a` |

> 说明：个人微信 4.2.0 零入侵副驾已拆分为独立仓库 [wx-copilot-mac](https://github.com/yunfeng008/wx-copilot-mac)，保持双方代码解耦、各自清爽可用。
