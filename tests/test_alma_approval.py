"""借鉴 Alma 审批交互的单元测试：短编号卡片、回数字秒批、分叉选项与推送脱敏。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from open_jarvis.hub import control_tower, notifier


class TestAlmaApprovalFlow(unittest.TestCase):
    def test_short_id_and_card_with_fork_options(self) -> None:
        self.assertEqual(notifier.short_ticket_id("T1226-103000-a1b2"), "a1b2")
        self.assertEqual(notifier.short_ticket_id("T1226-103000-9F0C"), "9f0c")

        tk_fork = {
            "id": "T1226-103000-a1b2",
            "project_name": "demo-app",
            "agent": "codex",
            "status": "awaiting_approval",
            "current_phase": "plan",
            "approval_prompt": "发现两种修复方案，请拍板：",
            "approval_options": [
                {"key": "A", "label": "最小改动修边界条件"},
                {"key": "B", "label": "重构解析器并补单测"},
            ],
        }
        title, md = notifier._format_ticket_card(tk_fork, "awaiting_approval")
        self.assertIn("#a1b2", title)
        self.assertIn("`1`：最小改动修边界条件", md)
        self.assertIn("`2`：重构解析器并补单测", md)
        self.assertIn("`0`", md)

        tk_single = dict(tk_fork, approval_options=[])
        _, md_single = notifier._format_ticket_card(tk_single, "awaiting_approval")
        self.assertIn("回 `1`", md_single)
        self.assertIn("同意 a1b2", md_single)

    def test_redact_notification_text(self) -> None:
        fake_key = "sk-" + "x1Y2z3A4b5C6d7E8f9G0"
        raw = (
            f"请检查 key={fake_key}，Bearer {fake_key}，"
            "密码: mySecret88，手机 13812345678，卡号 4532015112830366"
        )
        safe = notifier.redact_notification_text(raw)
        self.assertNotIn(fake_key, safe)
        self.assertNotIn("mySecret88", safe)
        self.assertNotIn("13812345678", safe)
        self.assertNotIn("4532015112830366", safe)
        self.assertIn("[REDACTED_API_KEY]", safe)
        self.assertIn("138****5678", safe)
        # 普通审批文案不被误伤
        normal = "### [贾维斯] 待你拍板 · #a1b2（demo）\n请回复 `1` 或 `0`。"
        self.assertEqual(notifier.redact_notification_text(normal), normal)

    def test_parse_short_id_and_resolve_numeric_decision(self) -> None:
        # 短编号解析兼容
        p_short = notifier.parse_text_decision("同意 a1b2 顺便跑单测")
        self.assertEqual(
            p_short,
            {"ticket_id": "a1b2", "decision": "approve", "feedback": "顺便跑单测", "new_agent": ""},
        )
        p_hash = notifier.parse_text_decision("拒绝 #dead 暂缓")
        self.assertEqual(
            p_hash,
            {"ticket_id": "dead", "decision": "reject", "feedback": "暂缓", "new_agent": ""},
        )
        # 纯英文词不误判为短编号
        p_word = notifier.parse_text_decision("同意 pass")
        self.assertEqual(p_word["ticket_id"], "")
        self.assertEqual(p_word["feedback"], "pass")

        awaiting = [
            {
                "id": "T1226-103000-a1b2",
                "status": "awaiting_approval",
                "approval_options": [
                    {"key": "A", "label": "最小修复"},
                    {"key": "B", "label": "完整重构"},
                ],
            },
            {
                "id": "T1226-102000-c3d4",
                "status": "awaiting_approval",
                "approval_options": [],
            },
        ]

        # 无待审工单时绝不误触发
        self.assertIsNone(notifier.resolve_numeric_decision("1", []))
        self.assertIsNone(notifier.resolve_numeric_decision("0", []))

        # 常见含数字日常消息绝不误伤
        self.assertIsNone(notifier.resolve_numeric_decision("1点开会", awaiting))
        self.assertIsNone(notifier.resolve_numeric_decision("100元", awaiting))
        self.assertIsNone(notifier.resolve_numeric_decision("2026年计划", awaiting))

        # 选分叉方案 2 并附带补充
        r2 = notifier.resolve_numeric_decision("2 记得加日志", awaiting)
        self.assertEqual(r2["ticket_id"], "T1226-103000-a1b2")
        self.assertEqual(r2["decision"], "approve")
        self.assertIn("选择 B: 完整重构", r2["feedback"])
        self.assertIn("记得加日志", r2["feedback"])

        # 指定短编号批准单审批工单 c3d4
        r_c = notifier.resolve_numeric_decision("c3d4 1 可以改", awaiting)
        self.assertEqual(r_c["ticket_id"], "T1226-102000-c3d4")
        self.assertEqual(r_c["decision"], "approve")
        self.assertEqual(r_c["feedback"], "可以改")

        # 0 拒绝
        r0 = notifier.resolve_numeric_decision("#c3d4 0 暂时不做", awaiting)
        self.assertEqual(r0["ticket_id"], "T1226-102000-c3d4")
        self.assertEqual(r0["decision"], "reject")
        self.assertEqual(r0["feedback"], "暂时不做")

        # 越界选项返回 None
        self.assertIsNone(notifier.resolve_numeric_decision("9", awaiting))
        self.assertIsNone(notifier.resolve_numeric_decision("c3d4 2", awaiting))

    def test_decide_ticket_by_text_numeric_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"OPEN_JARVIS_HOME": tmp}):
                tk = {
                    "id": "T1226-104500-f1e2",
                    "title": "修登录 Bug",
                    "task": "修登录 Bug",
                    "project_name": "demo",
                    "project_dir": tmp,
                    "agent": "codex",
                    "mode": "plan_then_edit",
                    "status": "awaiting_approval",
                    "current_phase": "plan",
                    "approval_options": [
                        {"key": "A", "label": "仅修校验"},
                        {"key": "B", "label": "加单测并修校验"},
                    ],
                }
                control_tower._save_ticket(tk)

                with patch.object(control_tower._EXECUTOR, "submit") as mock_submit:
                    res = control_tower.decide_ticket_by_text("2")
                    self.assertTrue(res["ok"])
                    self.assertTrue(res["matched"])
                    self.assertEqual(res["ticket"]["id"], "T1226-104500-f1e2")
                    self.assertEqual(res["ticket"]["status"], "queued")
                    mock_submit.assert_called_once()
                    args = mock_submit.call_args[0]
                    self.assertEqual(args[1], "T1226-104500-f1e2")
                    self.assertEqual(args[2], "edit")
                    self.assertIn("选择 B: 加单测并修校验", args[3])

    def test_notify_text_wx_bot_channel(self) -> None:
        from open_jarvis.connectors import wxbot

        fake_cfg = {
            "notifications": {
                "wx_bot": {"enabled": True, "target": "文件传输助手"},
            },
            "connectors": {
                "wx_bot": {"enabled": True, "base_url": "http://127.0.0.1:8096"},
            },
        }
        with (
            patch.object(notifier, "load_config", return_value=fake_cfg),
            patch.object(wxbot, "resolve_chat_name", return_value=(True, "文件传输助手", "")),
            patch.object(wxbot, "_req_json", return_value=(True, {"ok": True, "status": "sent", "verified": True})) as mock_req,
            patch("open_jarvis.hub.web_push.list_subscriptions", return_value=[]),
        ):
            res = notifier.notify_text(
                "待拍板 #a1b2",
                "请回 `1` 同意，顺便测试脱敏 13812345678",
                event_kind="awaiting_approval",
                record_inbox=False,
                async_channels=False,
            )
            wx_res = [r for r in res if r.get("channel") == "wx_bot"]
            self.assertEqual(len(wx_res), 1)
            self.assertTrue(wx_res[0]["ok"])
            mock_req.assert_called_once()
            sent_payload = mock_req.call_args[0][2]
            self.assertEqual(sent_payload["chat_name"], "文件传输助手")
            self.assertNotIn("13812345678", sent_payload["text"])
            self.assertIn("138****5678", sent_payload["text"])

        # 锁屏状态应返回 ok=False，防止误报送达
        with (
            patch.object(wxbot, "resolve_chat_name", return_value=(True, "文件传输助手", "")),
            patch.object(wxbot, "_req_json", return_value=(True, {"ok": True, "status": "screen_locked"})),
        ):
            locked = wxbot.send_wechat("文件传输助手", "测试消息")
            self.assertFalse(locked["ok"])
            self.assertEqual(locked["status"], "screen_locked")


if __name__ == "__main__":
    unittest.main()
