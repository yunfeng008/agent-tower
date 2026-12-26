"""Open-Jarvis 命令行入口：python3 -m open_jarvis <serve|check|sync-kb|briefing|tickets|why|approve|reject>。"""

from __future__ import annotations

import argparse
import json
import sys

from open_jarvis import __version__
from open_jarvis.brain import memory as mem_engine
from open_jarvis.config import get_api_key, get_local_dir, load_config, load_profile
from open_jarvis.hub import artifacts, control_tower, events, registry
from open_jarvis.kb import engine as kb_engine
from open_jarvis.proactive import briefing
from open_jarvis.web.server import run_server


def cmd_check() -> int:
    cfg = load_config()
    prof = load_profile()
    agents = registry.list_agents_public(force=True)
    kbs = kb_engine.list_knowledge_bases()
    projs = control_tower.load_registered_projects()
    rules = events.load_event_rules()
    ncfg = cfg.get("notifications") or {}
    enabled_channels = [
        k for k in ("wecom_webhook", "wecom_cli", "feishu_webhook", "dingtalk_webhook", "wx_bot", "generic_webhook")
        if isinstance(ncfg.get(k), dict) and ncfg[k].get("enabled")
    ]
    summary = {
        "version": __version__,
        "mode": cfg.get("mode", "local"),
        "local_dir": get_local_dir(),
        "model": (cfg.get("ai") or {}).get("model"),
        "api_key_configured": bool(get_api_key(cfg)),
        "assistant_name": prof.get("assistant_name"),
        "available_agents": [a["id"] for a in agents if a["available"]],
        "knowledge_bases": [{"id": k["id"], "docs": k["doc_count"]} for k in kbs],
        "registered_projects": len(projs),
        "event_rules": len(rules),
        "notification_channels": enabled_channels,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="open-jarvis", description="Open-Jarvis 个人 AI 管家 + 多 Agent 控制塔")
    sub = parser.add_subparsers(dest="cmd")

    p_serve = sub.add_parser("serve", help="启动 Web 与移动端语音服务")
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)

    sub.add_parser("check", help="检查配置、可用 Agent CLI、知识库与项目清单")
    sub.add_parser("sync-kb", help="同步本地知识库只读镜像")
    sub.add_parser("briefing", help="生成今日早报")

    p_distill = sub.add_parser("distill", help="整理长期记忆（hourly 增量提炼 / nightly 复盘去重）")
    p_distill.add_argument("--mode", choices=["hourly", "nightly"], default="hourly")
    p_distill.add_argument("--force", action="store_true")

    p_tickets = sub.add_parser("tickets", help="查看近期工单状态")
    p_tickets.add_argument("--status", default="all", help="过滤状态（all/awaiting_approval/running/done/failed）")

    p_why = sub.add_parser("why", help="审计某张工单的完整决策链（为何派给该项目/Agent、是否零 Token 挂起）")
    p_why.add_argument("ticket_id", nargs="?", default="", help="工单号（留空默认查看最近一单）")

    p_approve = sub.add_parser("approve", help="批准等待拍板的工单继续执行")
    p_approve.add_argument("ticket_id", nargs="?", default="", help="工单号（留空默认批准最近待审工单）")
    p_approve.add_argument("feedback", nargs="*", help="可选补充指令")

    p_reject = sub.add_parser("reject", help="拒绝并关闭工单")
    p_reject.add_argument("ticket_id", nargs="?", default="", help="工单号（留空默认关闭最近待审工单）")
    p_reject.add_argument("reason", nargs="*", help="可选关闭说明")

    p_inbox = sub.add_parser("inbox", help="将本地文件收入产物收件箱并生成预览链接（类似 openx）")
    p_inbox.add_argument("file", help="要登记的本地文件路径")
    p_inbox.add_argument("--title", default="", help="自定义标题")
    p_inbox.add_argument("--source", default="cli", help="来源标签")
    p_inbox.add_argument("--kind", default="", help="可选显式类型（md/html/pdf/image/csv/code/text）")

    p_arts = sub.add_parser("artifacts", help="查看产物收件箱最近条目")
    p_arts.add_argument("--kind", default="", help="按类型过滤")
    p_arts.add_argument("--limit", type=int, default=20, help="返回条数")

    args = parser.parse_args(argv)
    if args.cmd == "serve" or args.cmd is None:
        run_server(host=getattr(args, "host", None), port=getattr(args, "port", None))
        return 0
    if args.cmd == "check":
        return cmd_check()
    if args.cmd == "sync-kb":
        print(kb_engine.sync_kb_mirrors())
        return 0
    if args.cmd == "briefing":
        res = briefing.generate_briefing(force=True)
        print(res.get("text", ""))
        return 0
    if args.cmd == "distill":
        res = mem_engine.distill_recent_dialogs(mode=args.mode, force=bool(args.force))
        print(res.get("message", ""))
        return 0 if res.get("ok") else 1
    if args.cmd == "tickets":
        items = control_tower.list_tickets(limit=20, status_filter=args.status)
        if not items:
            print("暂无工单记录。")
            return 0
        for t in items:
            m_cnt = len(t.get("merged_events") or [])
            extra = f" | 合并事件:{m_cnt}" if m_cnt else ""
            print(f"{t['id']} [{t['status']}] {t['project_name']}/{t['agent']} | {t.get('title', '')}{extra}")
        return 0
    if args.cmd == "why":
        res = control_tower.explain_ticket_why(args.ticket_id)
        print(res.get("report") or res.get("message") or "")
        return 0 if res.get("ok") else 1
    if args.cmd == "approve":
        res = control_tower.respond_ticket(
            ticket_id=args.ticket_id,
            decision="approve",
            feedback=" ".join(args.feedback).strip(),
        )
        print(res.get("message", ""))
        return 0 if res.get("ok") else 1
    if args.cmd == "reject":
        res = control_tower.respond_ticket(
            ticket_id=args.ticket_id,
            decision="reject",
            feedback=" ".join(args.reason).strip(),
        )
        print(res.get("message", ""))
        return 0 if res.get("ok") else 1
    if args.cmd == "inbox":
        res = artifacts.register_artifact(
            args.file,
            title=args.title,
            source=args.source,
            kind=args.kind,
        )
        print(res.get("message", ""))
        if res.get("ok"):
            cfg = load_config()
            srv = cfg.get("server") or {}
            port = int(srv.get("port") or 8099)
            print(f"预览链接：http://127.0.0.1:{port}{res.get('url', '')}")
        return 0 if res.get("ok") else 1
    if args.cmd == "artifacts":
        items = artifacts.list_artifacts(limit=args.limit, kind=args.kind)
        if not items:
            print("产物收件箱为空。")
            return 0
        for it in items:
            print(f"{it['id']} [{it.get('kind', '')}] {it.get('title', '')} | {it.get('source', '')} | {it.get('open_url', '')}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
