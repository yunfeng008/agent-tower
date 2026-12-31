# Open-Jarvis

> **零外部依赖的多 CLI 编码 Agent 调度与 Zero-Token 审批控制塔。**
>
> **榨干你本机已订阅的 7+ 个编码 CLI，遇分歧彻底退出进程（0 Token 等拍板），手机收到脱敏推送后直接回个数字 `1` / `2` / `0` 继续干活。**
>
> 纯 Python 3.9+ 标准库零外部依赖 · 单命令秒起 · `local/` 严格隐私隔离 · Apache-2.0 开源。

<p align="center">
  <img src="./assets/demo.gif" alt="agent-tower 多 CLI 调度与 Zero-Token 手机审批演示" width="900" />
</p>

---

## 核心卖点（为什么不又是一个泛用 AI 聊天壳？）

1. **Zero-Token Suspend（挂起零 Token 消耗）**
   编码 Agent 出完方案或遇到多路线分歧（`NEED_APPROVAL` / `NEED_FORK`）后，**子进程立刻彻底退出、状态写入只追加 JSONL 事件账本**；等你三天后从手机拍板才重新唤醒续跑，等待期间 **0 Token、0 CPU**。
2. **手机回个数字继续（无需装新 App / 无需自建 Relay）**
   - 待审批工单自动置顶，推送卡片自带 **4 位短编号 `#a1b2` 与分叉选项（`1` / `2`）**；
   - 在企业微信 / 飞书 / 钉钉 / 个人微信（搭配 [wx-copilot-mac](https://github.com/yunfeng008/wx-copilot-mac)）直接回 **`1`** / **`2`** 选方案、**`1 顺便加日志`** 附带要求、**`0`** 拒绝（多单时回 `a1b2 1` 精准指定）；
   - 同时内置 **RFC 8291/8188 `aes128gcm` 加密 Web Push**（支持 iOS 16.4+ PWA 锁屏通知），所有外部推送出站前自动脱敏密钥、Bearer 令牌、显式密码、银行卡号与手机号。
3. **BYOS 榨干已有订阅**
   自动发现并调度本机已登录的 `agy`、`claude`、`codex`、`gemini`、`minimax (mcode)`、`zcode`、`cursor-agent` 及自定义 CLI，不用重复买高价 API，也不用重包 Agent 源码。
4. **工程级防翻车护栏**
   - **4 层项目防派错**：基于 `local/projects.md` 单一清单，口语纠错、歧义拦停、未登记拒绝执行；
   - **改前快照 + 门禁校验 + 一键回滚**：非 Git 目录照样改前 `tar.gz` 备份，改完自动跑编译/测试门禁，不通过自动还原；
   - **同主题事件合并（Coalescing）**：告警风暴自动并入活动工单，绝不重复建单烧 Token；
   - **`why` 决策审计链**：一行命令查清每张工单为何派给这个项目和 Agent。
5. **可选“合盖云端 + 开盖本机”双态**
   部署到轻量云服务器（带 Cookie/Bearer Token 鉴权），合盖也能 24×7 查知识库、收 Webhook；开盖后经 Tailscale 自动桥接家中 Mac 的编码 CLI 施工队。

*(可选内置能力：零 DB Markdown 知识库、长期记忆、每日早报、Siri/PWA 语音通话与拍照识图，按需开启即可。)*

---

## 整体架构

```text
  [触发入口]
  GitHub Issue / 告警 Webhook / Cron / 企微 / 飞书 / 钉钉 / wx-bot / PWA 语音
                                  │
                                  ▼
  ┌──────────────────────────────────────────────────────────────┐
  │       Open-Jarvis 控制塔 (纯 Python 3.9+ 零外部依赖)          │
  │  事件合并 ──▶ 4 层项目防派错 ──▶ Zero-Token 审批账本 (JSONL)   │
  │                 ▲                    │                       │
  │  可选: 知识库/记忆/早报/语音          ▼ (出站前自动脱敏)       │
  └─────────────────┴────────────────────┼───────────────────────┘
             ┌───────────────────────────┴──────────────────┐
             ▼                                              ▼
   [本机 7+ 编码 CLI 执行]                       [多通道审批回数字秒批]
   agy / claude / codex / gemini                 企微 / 飞书 / 钉钉 / wx-bot
   minimax / zcode / cursor-agent                + aes128gcm 加密 Web Push
   (改前快照 · 门禁校验 · 一键回滚)               (回 1 / 2 / 0 / a1b2 1 唤醒)
```

---

## 5 分钟快速上手

```bash
git clone https://github.com/yunfeng008/agent-tower.git
cd agent-tower
bash install.sh
```

1. 写入大模型 API Key（支持任意 OpenAI 兼容端点）：
   ```bash
   printf '%s' 'YOUR_API_KEY' > local/api.key && chmod 600 local/api.key
   ```
2. 按需编辑 `local/profile.json`、`local/projects.md`（你的项目目录与口语别名）与 `local/events.json`（可选 Webhook / Cron 规则）。
3. 启动服务：
   ```bash
   python3 -m open_jarvis serve
   ```
   浏览器打开 `http://127.0.0.1:8099` 即可使用。

---

## 接入你的本地知识库（零数据库 · 兼容 Obsidian）

无需安装向量数据库或 Embedding 模型，内置纯 Python `BM25 + 中文 2-gram + YAML frontmatter` 检索引擎，**任意 Markdown 文件夹即挂即用**：

1. 打开 `install.sh` 生成的 `local/profile.json`，在 `knowledge_bases` 中指向你的文档目录（如 Obsidian 仓库、项目 docs 或读书笔记文件夹，支持登记任意多个库）：
   ```json
   "knowledge_bases": {
     "notes": {
       "title": "个人笔记",
       "path": "~/Documents/ObsidianVault",
       "description": "项目方案、会议纪要与工作笔记"
     },
     "reading": {
       "title": "读书笔记",
       "path": "local/kb/reading",
       "description": "读书摘录（或直接把 .md 放进此目录）"
     }
   }
   ```
2. 执行 `python3 -m open_jarvis sync-kb` 刷新只读镜像（`python3 -m open_jarvis check` 可查看各库已识别文档数）。
3. 之后直接在网页控制台或语音/IM 中提问，模型会自动按需检索相关笔记并作答。

---

## 常用 CLI 命令

```bash
python3 -m open_jarvis serve [--port 8099]     # 启动 Web / PWA / Webhook / Cron 服务
python3 -m open_jarvis check                   # 一键体检：模型、可用 CLI、知识库与事件规则
python3 -m open_jarvis tickets                 # 查看所有工单状态与合并事件计数
python3 -m open_jarvis why [TICKET_ID]         # 查看完整决策审计链（为何派单/是否零 Token 挂起）
python3 -m open_jarvis approve [TICKET_ID]     # 批准挂起工单继续执行
python3 -m open_jarvis reject [TICKET_ID]      # 拒绝并关闭工单
python3 -m open_jarvis sync-kb                 # 同步本地知识库只读镜像
python3 -m open_jarvis briefing                # 立即生成今日主动早报
```

---

## 配方与独立生态

- **开箱即用事件配方 (`examples/`)**：`01_morning_briefing.json`、`02_ops_alert_triage.json`、`03_github_issue_auto_plan.json`、`04_cloud_brain_mac_limbs.json`。
- **零耦合独立脚本 (`recipes/`)**：
  - `recipes/server-health-guard/health_guard.sh`：只读 SSH + Docker 巡检 + 配置快照与漂移检测 + 站点 HTTP 探活；
  - `recipes/local-whisper-flow/transcribe_flow.sh`：通用本地语音转写上传/轮询/导出流水线。
- **个人微信 4.2.0 零入侵副驾（独立仓库）**：[**wx-copilot-mac**](https://github.com/yunfeng008/wx-copilot-mac) —— 不关 SIP、不破解、防抢鼠标、硬急停、自动脱敏。单用即完整微信副驾；配好 `[chief]` 即可接入 agent-tower 形成「群聊需求 → 自动派单 → 手机回数字拍板 → 回群」闭环。

---

## 隐私隔离与发版自检

所有个人配置、密钥、对话记录、长期记忆、工单快照、事件账本和知识库镜像均严格隔离在 `local/`（永久 `.gitignore`）。每次提交或发布前执行：

```bash
python3 scripts/privacy_audit.py
python3 -m unittest discover -s tests -v
```

## License

Copyright 2026 yunfeng008

本项目采用 **Apache License 2.0 ([Apache-2.0](./LICENSE))** 开源许可：
- 个人与商业团队均可免费使用、修改、集成与分发（包含明确的专利授权条款）；
- 分发或衍生作品须保留原作者版权声明、[LICENSE](./LICENSE) 与 [NOTICE](./NOTICE)，并在修改过的文件中注明变更；
- 本许可不授予项目名称或商标的官方背书使用权。
