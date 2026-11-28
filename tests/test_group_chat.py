import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from group_chat import GROUP, MANAGER, GroupChat
from scheduler import Scheduler


SHIFT = "sat-morning"


class WorkGroupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "work-group.sqlite3"
        self.chat = GroupChat(Scheduler(self.path))

    def send(self, sender, text="", **fields):
        return self.chat.send(sender_id=sender, request_id=uuid4().hex, text=text, shift_id=SHIFT, **fields)

    def board(self):
        return self.chat.state(SHIFT)["board"]

    def messages(self, channel=GROUP):
        return self.chat.state(SHIFT, channel=channel)["chat"]["messages"]

    def targets(self, sender, action):
        rows = self.chat.state(SHIFT)["chat"]["actions"][sender]
        return [row["target"] for row in rows if row["action"] == action]

    def leave(self, sender="E01"):
        self.send(sender, "发烧了，明早来不了")
        self.send(sender, "确认整班请假")

    def test_roster_goes_to_both_conversations_and_analysis_and_approval_go_to_manager(self):
        self.send("E01", "店长，我发烧了，明早来不了")
        self.assertEqual(self.board()["current"]["cost_cents"], 32800)
        self.assertEqual(self.board()["cases"], [])
        self.assertIn("@林岚", self.messages()[-1]["text"])
        self.send("E01", "确认")
        self.assertIn("@周楠", self.messages()[-1]["text"])
        self.send("E02", "家里有事，拒绝邀约")
        self.assertIn("@陈曦", self.messages()[-1]["text"])
        self.send("E03", "八点到十二点我都能顶")
        self.assertIn("更新后的排班表", self.messages()[-1]["text"])
        manager_report = self.messages(MANAGER)[-1]["text"]
        self.assertIn("最终排班表", manager_report)
        self.assertIn("¥328.00 → ¥336.00", manager_report)
        self.assertIn("陈曦 · 36 → 40 小时", manager_report)
        case = self.board()["cases"][0]
        self.assertEqual(case["invitations"][0]["note"], "家里有事，拒绝邀约")
        self.assertEqual(case["change_order"]["candidate"]["id"], "E03")
        self.send("E03", "周六早班请假")
        self.send("E03", "确认整班请假")
        self.assertIn("跨店借调待审批", self.messages(MANAGER)[-1]["text"])
        self.assertFalse(any("借调" in msg["text"] or "¥" in msg["text"] for msg in self.messages()))
        vacancy = self.board()["cases"][0]["id"]
        with self.assertRaisesRegex(ValueError, "对应会话"):
            self.send("E01", action="reduced", target=vacancy, channel=MANAGER)
        self.assertEqual(self.board()["cases"][0]["status"], "manager")
        self.send("manager", "批准临时暂停复杂饮品")
        self.assertIn("店长已批准", self.messages(MANAGER)[-1]["text"])
        self.assertNotIn("店长已批准", self.messages()[-1]["text"])
        logged = self.messages()
        manager_log = self.messages(MANAGER)
        self.chat = GroupChat(Scheduler(self.path))
        self.assertEqual(self.messages(), logged)
        self.assertEqual(self.messages(MANAGER), manager_log)
        self.assertEqual(self.board()["cases"][0]["approved_plan"], "reduced")
        self.assertEqual(self.board()["current"]["staff_minutes"], 480)

    def test_cancel_and_superseded_leave_buttons_do_not_remove_employee(self):
        self.send("E01", "明早来不了")
        old = self.targets("E01", "confirm_leave")[0]
        self.send("E01", "周六早班请假")
        new = self.targets("E01", "confirm_leave")[0]
        self.assertNotEqual(old, new)
        self.send("E01", action="confirm_leave", target=old)
        self.send("E02", action="confirm_leave", target=new)
        self.send("E01", "确认请假，下周六早班")
        self.assertEqual(self.board()["cases"], [])
        self.chat = GroupChat(Scheduler(self.path))
        self.assertEqual(self.targets("E01", "cancel_leave"), [new])
        self.send("E01", action="cancel_leave", target=new)
        self.send("E01", action="confirm_leave", target=new)
        self.assertEqual(self.board()["cases"], [])
        self.assertEqual(self.board()["current"]["cost_cents"], 32800)

    def test_invitation_requires_owner_and_explicit_whole_shift(self):
        self.leave()
        first = self.targets("E02", "accept")[0]
        self.send("E03", action="accept", target=first)
        for text in ("我没有同意", "同意，但是九点以后才到", "九点到十二点我都能顶", "我同意，林岚能接班"):
            with self.subTest(text=text):
                self.send("E02", text)
                self.assertEqual(self.targets("E02", "accept"), [first])
                self.assertIsNone(self.board()["cases"][0]["change_order"])
        self.send("E02", "早上八点我能到，整班都可以")
        self.assertEqual(self.board()["current"]["cost_cents"], 31200)

    def test_stale_invitation_cannot_act_after_decline(self):
        self.leave()
        first = self.targets("E02", "accept")[0]
        self.send("E02", "拒绝邀约")
        self.send("E02", action="accept", target=first)
        case = self.board()["cases"][0]
        self.assertIsNone(case["change_order"])
        self.assertEqual(case["invitations"][0]["status"], "declined")
        self.assertEqual(case["invitations"][-1]["employee_id"], "E03")

    def test_duplicate_request_is_logged_and_applied_once(self):
        self.leave()
        data = {"sender_id": "E02", "request_id": uuid4().hex, "action": "accept",
                "target": self.targets("E02", "accept")[0], "shift_id": SHIFT}
        with ThreadPoolExecutor(4) as pool:
            replies = list(pool.map(lambda _: self.chat.send(**data), range(4)))
        self.assertEqual(replies, [SHIFT] * 4)
        self.assertEqual(sum(msg["text"] == "接受整班" for msg in self.messages()), 1)
        self.assertEqual(sum(event["kind"] == "accepted" for event in self.board()["audit"]), 1)
        self.assertEqual(self.board()["current"]["cost_cents"], 31200)

    def test_text_reply_does_not_guess_between_two_pending_invitations(self):
        self.leave("E05")
        self.leave("E06")
        pending = self.targets("E07", "accept")
        self.assertEqual(len(pending), 2)
        self.send("E07", "我同意")
        self.assertIn("多条待办", self.messages()[-1]["text"])
        self.assertEqual(self.targets("E07", "accept"), pending)
        self.send("E07", action="accept", target=pending[0])
        self.send("E07", action="accept", target=pending[1])
        people = [row["employee_id"] for row in self.board()["current"]["team"]]
        self.assertEqual(people.count("E07"), 1)

    def test_volunteer_uses_existing_priority_and_auto_fills_once_after_reopen(self):
        self.chat.agent.rules["weekly_max_minutes"]["full_time"] = 44 * 60
        self.leave()
        vacancy = self.targets("E03", "volunteer")[0]
        first = self.targets("E04", "accept")[0]
        self.send("E03", "我来顶班，明早九点到十二点")
        self.assertEqual(self.board()["cases"][0]["volunteers"], [])
        self.send("E03", f"我来顶班 #{vacancy}")
        self.assertIn("已加入顶班队列", self.messages()[-1]["text"])
        self.send("E03", action="volunteer", target=vacancy)
        self.assertEqual(self.targets("E04", "accept"), [first])
        self.assertEqual(self.board()["cases"][0]["volunteers"], [{"employee_id": "E03", "status": "queued"}])
        self.chat = GroupChat(Scheduler(self.path))
        self.chat.agent.rules["weekly_max_minutes"]["full_time"] = 44 * 60
        self.send("E04", action="decline", target=first)
        second = self.targets("E02", "decline")[0]
        self.assertIsNone(self.board()["cases"][0]["change_order"])
        data = {"sender_id": "E02", "request_id": uuid4().hex, "shift_id": SHIFT, "action": "decline", "target": second}
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda _: self.chat.send(**data), range(3)))
        case = self.board()["cases"][0]
        self.assertEqual(case["change_order"]["source"], "volunteer")
        self.assertEqual(case["change_order"]["candidate"]["id"], "E03")
        self.assertEqual(case["volunteers"], [{"employee_id": "E03", "status": "assigned"}])
        self.assertFalse(any("@陈曦 可以接" in msg["text"] for msg in self.messages()))
        self.assertIn("更新后的排班表", self.messages()[-1]["text"])
        self.assertEqual(sum("最终排班表" in msg["text"] for msg in self.messages(MANAGER)), 1)

    def test_volunteer_hard_limits_and_later_ineligibility_are_reported(self):
        self.chat.agent.rules["max_cover_cost_increase_cents"] = 0
        self.leave()
        self.send("E03", "我来顶班")
        self.assertIn("超过补班成本上限", self.messages()[-1]["text"])
        self.assertNotIn("¥", self.messages()[-1]["text"])
        self.send("E04", "我来顶班")
        self.assertIn("补班后超过周工时上限", self.messages()[-1]["text"])
        self.assertEqual(self.board()["cases"][0]["volunteers"], [])
        self.chat.agent.rules["max_cover_cost_increase_cents"] = 3000
        self.send("E03", "我来顶班")
        self.leave("E03")
        self.assertIn("无法顶班：该班段已请假", self.messages()[-1]["text"])
        self.send("E02", "拒绝邀约")
        case = self.board()["cases"][0]
        self.assertEqual(case["status"], "manager")
        self.assertEqual(case["volunteers"], [{"employee_id": "E03", "status": "invalid"}])

    def test_original_accept_closes_waiting_volunteer_without_a_second_assignment(self):
        self.leave()
        self.send("E03", "我来顶班")
        self.send("E02", "接受整班")
        case = self.board()["cases"][0]
        self.assertEqual(case["volunteers"], [{"employee_id": "E03", "status": "closed"}])
        self.assertEqual(case["change_order"]["candidate"]["id"], "E02")

    def test_legacy_chat_migration_moves_manager_notifications_and_keeps_group_history(self):
        legacy = self.path.with_name("legacy.sqlite3")
        with sqlite3.connect(legacy) as conn:
            conn.execute(
                """CREATE TABLE chat_message (id INTEGER PRIMARY KEY, sender_id TEXT NOT NULL, text TEXT NOT NULL,
                   time TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, request_id TEXT UNIQUE, request_data TEXT,
                   shift_id TEXT NOT NULL)"""
            )
            conn.executemany(
                "INSERT INTO chat_message(sender_id, text, shift_id) VALUES (?, ?, ?)", [
                    ("E01", "我明早要请假", SHIFT),
                    ("agent", "陈曦已确认接班并通过复核。班段人工成本 ¥328.00 → ¥336.00，变更单已生成。", SHIFT),
                    ("agent", "@店长 周六暂无合规候补，已提交应急预案。", SHIFT),
                    ("manager", "批准跨店借调", SHIFT),
                ],
            )
        self.chat = GroupChat(Scheduler(legacy))
        self.assertEqual([msg["id"] for msg in self.messages()], [1])
        self.assertEqual([msg["id"] for msg in self.messages(MANAGER)], [2, 3, 4])

    def test_clock_jump_expires_each_offer_at_its_deadline_and_routes_approval(self):
        self.chat.advance_clock({"at": "2026-11-28T07:54"})
        self.send("E01", "我发烧了，明早来不了")
        self.assertEqual(self.targets("E01", "confirm_leave"), [])
        self.send("E01", "我发烧了，今早来不了")
        self.send("E01", "确认请假")
        first = self.targets("E02", "accept")[0]
        self.assertEqual(self.board()["cases"][0]["invitations"][0]["expires_at"], "2026-11-28T07:56")
        self.chat.advance_clock({"minutes": 6, "expected": "2026-11-28T07:54"})
        self.chat = GroupChat(Scheduler(self.path))
        self.assertEqual(self.chat.state()["demo_now"], "2026-11-28T08:00")
        case = self.board()["cases"][0]
        self.assertEqual(case["status"], "manager")
        self.assertEqual([(x["status"], x["invited_at"][11:], x["closed_at"][11:]) for x in case["invitations"]],
                         [("expired", "07:54", "07:56"), ("expired", "07:56", "07:58")])
        self.send("E02", action="accept", target=first)
        self.assertIsNone(self.board()["cases"][0]["change_order"])
        self.assertIn("跨店借调待审批", self.messages(MANAGER)[-1]["text"])
        self.assertFalse(any("跨店借调待审批" in msg["text"] for msg in self.messages()))
        with self.assertRaisesRegex(ValueError, "只能向前"):
            self.chat.advance_clock({"at": "2026-11-28T07:59"})
        with self.assertRaisesRegex(ValueError, "已变化"):
            self.chat.advance_clock({"minutes": 1, "expected": "2026-11-28T07:54"})

    def test_partial_leave_clarifies_date_and_only_splits_and_pays_the_requested_window(self):
        self.send("E01", "请假九点到十一点")
        self.assertIn("是哪一天", self.messages()[-1]["text"])
        self.send("E01", "明天")
        self.assertIn("09:00–11:00", self.messages()[-1]["text"])
        self.assertIn("其他时段照常", self.messages()[-1]["text"])
        self.send("E01", "确认整班请假")
        self.assertEqual(self.board()["cases"], [])
        self.send("E01", "确认请假")
        case = self.board()["cases"][0]
        offer = case["invitations"][0]
        self.assertEqual((case["start"], case["end"], offer["expires_at"]), (
            "2026-11-28T09:00", "2026-11-28T11:00", "2026-11-27T23:40"))
        self.assertEqual(self.board()["weekly"]["E01"], 30 * 60)
        self.assertEqual(offer["employee_id"], "E04")  # Two hours leave this candidate exactly at the weekly cap.
        self.send("E04", "八点到十二点我都能顶")
        self.assertEqual(self.targets("E04", "accept"), [offer["id"]])
        self.chat.advance_clock({"minutes": 1})
        self.send("E04", "九点到十一点我都能顶")
        board = self.board()
        lead = [(r["employee_id"], r["start"][11:], r["end"][11:]) for r in board["current"]["team"] if r["role"] == "senior"]
        self.assertEqual(lead, [("E01", "08:00", "09:00"), ("E04", "09:00", "11:00"), ("E01", "11:00", "12:00")])
        self.assertEqual(board["coverage"]["senior"], 1)
        order = board["cases"][0]["change_order"]
        self.assertEqual(order["after"]["cost_cents"], 31600)
        self.assertEqual(order["candidate"]["cost_cents"], 6000)
        self.assertEqual(order["reply_wait_minutes"], 1)
        self.assertIn("09:00–11:00", self.messages()[-1]["text"])

    def test_partial_vacancy_deadline_uses_its_start_and_can_auto_assign_a_volunteer(self):
        self.chat.advance_clock({"at": "2026-11-28T08:45"})
        self.send("E01", "今天09:00–11:00请假")
        self.send("E01", "确认请假")
        self.send("E03", "我来顶班")
        self.chat.advance_clock({"minutes": 5})
        case = self.board()["cases"][0]
        self.assertEqual(case["invitations"][1]["employee_id"], "E02")
        self.assertIsNone(case["change_order"])
        self.chat.advance_clock({"minutes": 4})
        case = self.board()["cases"][0]
        self.assertEqual(case["invitations"][0]["closed_at"], "2026-11-28T08:50")
        self.assertEqual(case["invitations"][1]["closed_at"], "2026-11-28T08:54")
        self.assertEqual(case["change_order"]["source"], "volunteer")
        self.assertEqual(case["change_order"]["candidate"]["id"], "E03")
        self.assertEqual(self.board()["weekly"]["E03"], 38 * 60)
        self.send("E01", "今天11:00–12:00请假")
        self.send("E01", "确认请假")
        case = self.board()["cases"][0]
        self.assertEqual(case["invitations"][0]["employee_id"], "E04")
        self.assertEqual(self.board()["cases"][1]["start"], "2026-11-28T09:00")

    def test_clock_follows_next_peak_and_rejects_past_leave(self):
        message = {"sender_id": "E01", "request_id": uuid4().hex, "text": "明早请假"}
        self.assertEqual(self.chat.send(**message), SHIFT)
        count = len(self.messages())
        self.chat.advance_clock({"at": "2026-11-28T13:00"})
        self.assertEqual(self.chat.state()["shift_id"], "next-mon-morning")
        self.assertEqual(self.chat.send(**message), SHIFT)
        self.assertEqual(len(self.messages()), count)
        self.send("E01", "今早九点到十一点请假")
        self.assertIn("已开始", self.messages()[-1]["text"])
        self.assertEqual(self.board()["cases"], [])
        self.chat.advance_clock({"at": "2026-11-30T12:00"})
        self.assertIsNone(self.chat.state()["shift_id"])
        self.assertEqual(self.chat.state()["board"]["current"]["team"], [])
        self.assertEqual(self.chat.state(SHIFT)["shift_id"], SHIFT)

    def test_silence_stores_chatter_with_no_bot_response_even_with_pending_work(self):
        self.leave()
        count = len(self.messages())
        for message in ("大家好！", "收到", "今天要喝什么？", "谢谢你帮忙接班", "只喝冰的"):
            self.send("E02", message)
        added = self.messages()[count:]
        self.assertEqual(len(added), 5)
        self.assertTrue(all(msg["sender_id"] == "E02" for msg in added))
        self.assertEqual(self.board()["cases"][0]["invitations"][0]["status"], "pending")
        self.send("E02", "九点以后才行")
        self.assertIn("起止时段", self.messages()[-1]["text"])
        self.send("E02", "确认")
        self.assertIn("更新后的排班表", self.messages()[-1]["text"])

    def test_reset_clears_case_history_and_restores_seed_roster_and_clock(self):
        initial = self.chat.state()
        self.leave()
        old_offer = self.targets("E02", "decline")[0]
        self.send("E03", "我来顶班")
        self.send("E02", "拒绝邀约")
        self.leave("E03")
        vacancy = self.board()["cases"][0]["id"]
        self.send(MANAGER, action="borrow", target=vacancy)
        self.send("E05", "我要请假")
        self.send("E06", "明早请假")
        self.chat.advance_clock({"minutes": 5}, generation=initial["generation"])
        tables = (
            "chat_message", "chat_leave_draft", "chat_leave_question", "audit", "cover_volunteer",
            "invitation", "vacancy", "leave_period", "leave_event",
        )
        with self.chat.agent._connect() as conn:
            for table in tables:
                self.assertGreater(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
        with self.assertRaisesRegex(ValueError, "先确认"):
            self.chat.reset_case(confirmed=False, generation=initial["generation"])
        self.assertTrue(self.messages(MANAGER))

        self.chat.reset_case(confirmed=True, generation=initial["generation"])
        self.chat = GroupChat(Scheduler(self.path))
        state = self.chat.state()
        self.assertEqual(state["generation"], initial["generation"] + 1)
        self.assertEqual(state["demo_now"], initial["demo_now"])
        self.assertEqual(state["board"], initial["board"])
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.messages(MANAGER), [])
        with self.assertRaisesRegex(ValueError, "案例已变化"):
            self.send("E02", action="accept", target=old_offer, generation=initial["generation"])
        with self.assertRaisesRegex(ValueError, "案例已变化"):
            self.chat.advance_clock({"minutes": 5}, generation=initial["generation"])
        with self.assertRaisesRegex(ValueError, "案例已变化"):
            self.chat.reset_case(confirmed=True, generation=initial["generation"])
        with self.chat.agent._connect() as conn:
            for table in tables:
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)


if __name__ == "__main__":
    unittest.main()
