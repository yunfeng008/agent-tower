"""Open-Jarvis 接入 wx_bot 永久归档检索与总结工具单元测试。"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from open_jarvis.brain import tools
from open_jarvis.connectors import wxbot


class TestWxBotArchiveTools(unittest.TestCase):
    def test_read_group_messages_prefers_archive_and_falls_back_to_memory(self) -> None:
        with patch.object(wxbot, "get_status", return_value={"enabled": True, "running": True, "allowed_chats": ["家人", "研发群"]}):
            # 1. 新版 wx_bot：优先命中 /archive/history
            def fake_req_archive(method, path, payload=None, timeout_override=None):
                self.assertEqual(method, "GET")
                self.assertTrue(path.startswith("/archive/history?"))
                return True, {
                    "ok": True,
                    "chat": "家人",
                    "count": 2,
                    "items": [
                        {"timestamp": "2026-12-30 09:00:00", "sender": "老爸", "content": "晚上回家吃饭", "is_self": False, "is_bot": False},
                        {"timestamp": "2026-12-30 09:05:00", "sender": "我", "content": "好的六点半到", "is_self": True, "is_bot": False},
                    ],
                }

            with patch.object(wxbot, "_req_json", side_effect=fake_req_archive):
                out = wxbot.read_group_messages("家人群", since="today")
                self.assertIn("老爸: 晚上回家吃饭", out)
                self.assertIn("我[主人]: 好的六点半到", out)

            # 2. 旧版 wx_bot：/archive/history 返回 404 时无缝回退 /memory
            calls = []

            def fake_req_fallback(method, path, payload=None, timeout_override=None):
                calls.append(path)
                if path.startswith("/archive/history"):
                    return False, "微信机器人拒绝请求（HTTP 404）：not found"
                return True, {
                    "ok": True,
                    "items": [{"timestamp": "12-30 10:00", "sender": "老爸", "content": "旧接口回退消息"}],
                }

            with patch.object(wxbot, "_req_json", side_effect=fake_req_fallback):
                out2 = wxbot.read_group_messages("家人")
                self.assertEqual(len(calls), 2)
                self.assertIn("旧接口回退消息", out2)

    def test_search_and_summarize_via_tools_dispatch(self) -> None:
        with patch.object(wxbot, "get_status", return_value={"enabled": True, "running": True, "allowed_chats": ["家人", "核心研发群"]}):
            # 1. schema 暴露三大归档/检索/总结工具
            schemas = tools.build_tool_schemas()
            names = {s["function"]["name"] for s in schemas}
            self.assertIn("query_wechat_group", names)
            self.assertIn("search_wechat_archive", names)
            self.assertIn("summarize_wechat_group", names)

            # 2. 检索工具执行
            def fake_req(method, path, payload=None, timeout_override=None):
                if path == "/archive/chats":
                    return True, {
                        "ok": True,
                        "chats": [{"chat_name": "核心研发群", "count": 42, "first_timestamp": "12-20 09:00", "last_timestamp": "12-30 17:00"}],
                    }
                if path.startswith("/archive/search?"):
                    return True, {
                        "ok": True,
                        "items": [
                            {"timestamp": "2026-12-30 15:00:00", "chat_name": "核心研发群", "sender": "李四", "content": "磁盘已清理完毕", "is_self": False, "is_bot": False},
                            {"timestamp": "2026-12-30 14:00:00", "chat_name": "核心研发群", "sender": "张三", "content": "服务器磁盘告警", "is_self": False, "is_bot": False},
                        ],
                    }
                if path == "/archive/summarize":
                    self.assertEqual(method, "POST")
                    self.assertEqual(payload["chat"], "核心研发群")
                    self.assertEqual(timeout_override, 45.0)
                    return True, {
                        "ok": True,
                        "chat": "核心研发群",
                        "count": 2,
                        "first_timestamp": "2026-12-30 14:00:00",
                        "last_timestamp": "2026-12-30 15:00:00",
                        "summary": "1. 服务器磁盘告警已由李四清理完毕。",
                    }
                raise AssertionError(f"unexpected call: {method} {path}")

            with patch.object(wxbot, "_req_json", side_effect=fake_req):
                chats_out = tools.execute_tool("query_wechat_group", {})
                self.assertIn("核心研发群：共 42 条", chats_out)

                search_out = tools.execute_tool("search_wechat_archive", {"query": "磁盘", "chat_name": "核心研发"})
                self.assertIn("检索命中 2 条", search_out)
                # 按时间正序展示：14:00 应在 15:00 之前
                self.assertLess(search_out.index("服务器磁盘告警"), search_out.index("磁盘已清理完毕"))

                sum_out = tools.execute_tool("summarize_wechat_group", {"chat_name": "核心研发", "since": "today", "query": "磁盘"})
                self.assertIn("共 2 条", sum_out)
                self.assertIn("磁盘告警已由李四清理完毕", sum_out)


if __name__ == "__main__":
    unittest.main()
