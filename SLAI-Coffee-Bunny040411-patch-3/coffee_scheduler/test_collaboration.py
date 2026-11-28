"""Conversation routing and volunteer handoff acceptance tests using disposable stores."""
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import parser as language
from service import Agent
from store import CHAT, CLOCK, LEAD, MANAGER_CHAT, WEEK, connect, uid


class Collaboration(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "collaboration.sqlite3"
        self.app = Agent(self.path)

    def msg(self, sender, body, *, chat=CHAT, **extra):
        return self.app.message(dict(message_id=uid(), sender_id=sender,
                                     chat_id=chat, text=body, **extra))

    def start(self, employee="E01"):
        self.msg(employee, "我明早请假")
        self.msg(employee, "确认请假")
        return next(case for case in self.app.state()["cases"]
                    if case["employee"] == employee and case["status"] == "邀约中")

    def volunteer(self, employee, case):
        return self.msg(employee, "我来顶班", action="主动顶班", target=case["id"])

    def bots(self, channel, state=None):
        return [msg["text"] for msg in (state or self.app.state())["messages"]
                if msg["sender"] == "agent" and msg["chat"] == channel]

    def registrations(self, case, state=None):
        return [row for row in (state or self.app.state())["volunteers"]
                if row["case_id"] == case["id"]]

    def test_completed_handoff_sends_roster_to_group_and_analysis_to_manager(self):
        self.start()
        self.msg("E02", "接受邀约")
        state = self.app.state()
        group = self.bots(CHAT, state)
        manager = self.bots(MANAGER_CHAT, state)
        self.assertTrue(group)
        self.assertTrue(manager)
        for name in ("许宁", "陈晨", "周禾"):
            self.assertIn(name, group[-1])
            self.assertIn(name, manager[-1])
        for private in ("工资", "成本", "周工时", "128.00"):
            self.assertNotIn(private, "\n".join(group))
        self.assertIn("工时", manager[-1])
        self.assertTrue("工资" in manager[-1] or "成本" in manager[-1])
        self.assertEqual(state["cases"][0]["status"], "已补位")

    def test_manager_channel_is_separate_and_borrowing_is_reviewed_in_chat(self):
        for actor, channel in (("E01", MANAGER_CHAT), ("manager", CHAT)):
            with self.subTest(actor=actor), self.assertRaises(ValueError):
                self.msg(actor, "查班表", chat=channel)
        for answer, expected in (("批准借调", "借调已批准，待落实"),
                                 ("驳回借调", "借调未批准，仍待补")):
            with self.subTest(answer=answer):
                self.app.restart_demo()
                self.start()
                self.msg("E02", "拒绝邀约")
                self.msg("E03", "拒绝邀约")
                before = self.app.state()
                self.assertEqual(before["approvals"][0]["status"], "待审批")
                self.assertNotIn("借调", "\n".join(self.bots(CHAT, before)))
                self.assertIn("借调", "\n".join(self.bots(MANAGER_CHAT, before)))
                self.msg("manager", answer, chat=MANAGER_CHAT)
                after = self.app.state()
                self.assertEqual(after["approvals"][0]["status"], expected)
                self.assertEqual(after["cases"][0]["status"], expected)
                self.assertEqual(next(row for row in after["coverage"] if row["role"] == LEAD)["filled"], 0)
                self.assertEqual(self.bots(CHAT, after), self.bots(CHAT, before))

    def test_volunteer_waits_for_current_offer_and_survives_reopen(self):
        case = self.start()
        self.msg("E03", "我来顶班")
        self.volunteer("E03", case)
        state = self.app.state()
        registration, = self.registrations(case, state)
        self.assertEqual((registration["employee"], registration["status"]), ("E03", "排队中"))
        self.assertEqual([(o["employee"], o["status"]) for o in state["offers"]], [("E02", "待回复")])
        self.assertNotIn("E03", {row["employee"] for row in state["roster"]})
        self.app = Agent(self.path)
        self.msg("E02", "拒绝邀约")
        final = self.app.state()
        self.assertEqual(self.registrations(case, final)[0]["status"], "已接班")
        self.assertEqual(final["cases"][0]["order"]["new_name"], "苏晴")
        self.assertEqual(sum(row["kind"] == "提交排班变更单" for row in final["audit"]), 1)
        self.assertEqual({row["employee"] for row in final["roster"]}, {"E03", "E06", "E07"})

    def test_timeout_automatically_assigns_the_queued_volunteer(self):
        case = self.start()
        self.volunteer("E03", case)
        first = self.app.state()["offers"][0]
        self.app.advance_clock({"at": first["expires_at"][:16]})
        state = self.app.state()
        self.assertEqual(next(row for row in state["offers"] if row["id"] == first["id"])["status"], "超时未回复")
        self.assertEqual(self.registrations(case, state)[0]["status"], "已接班")
        self.assertEqual(state["cases"][0]["order"]["new_name"], "苏晴")
        self.assertEqual(state["approvals"], [])

    def test_volunteers_are_checked_at_registration_and_again_after_rule_changes(self):
        case = self.start()
        self.volunteer("E04", case)
        state = self.app.state()
        self.assertFalse(any(row["employee"] == "E04" and row["status"] == "排队中"
                             for row in self.registrations(case, state)))
        self.assertIn("周上限", self.bots(CHAT, state)[-1])
        self.volunteer("E03", case)
        self.app.change_rules(dict(sender_id="manager", threshold=2160, cap=2160,
                                   multiplier="1.5", version=1))
        self.msg("E02", "拒绝邀约")
        state = self.app.state()
        self.assertEqual(next(row for row in self.registrations(case, state)
                              if row["employee"] == "E03")["status"], "已失效")
        self.assertNotIn("E03", {row["employee"] for row in state["roster"]})
        self.assertEqual(state["cases"][0]["status"], "待店长审批")
        self.assertTrue(any("苏晴" in text and "周上限" in text for text in self.bots(CHAT, state)))

    def test_multiple_vacancies_require_explicit_registration_target(self):
        lead_case = self.start()
        part_case = self.start("E06")
        self.msg("E03", "我来顶班")
        state = self.app.state()
        self.assertEqual(state["volunteers"], [])
        self.assertEqual(len([row for row in state["offers"] if row["status"] == "待回复"]), 2)
        self.volunteer("E03", lead_case)
        self.volunteer("E03", part_case)
        state = self.app.state()
        queued = [row for row in state["volunteers"] if row["status"] == "排队中"]
        self.assertEqual([(row["employee"], row["case_id"]) for row in queued],
                         [("E03", lead_case["id"]), ("E03", part_case["id"])])
        self.msg("E02", "拒绝邀约")
        state = self.app.state()
        self.assertEqual(next(row for row in state["cases"] if row["id"] == lead_case["id"])["status"], "已补位")
        self.assertEqual(next(row for row in state["cases"] if row["id"] == part_case["id"])["status"], "邀约中")
        registration, = self.registrations(part_case, state)
        self.assertEqual(registration["status"], "已失效")
        self.assertIn("已有重叠班次", registration["reason"])

    def test_multiple_volunteers_use_candidate_order_without_preempting_current_offer(self):
        case = self.start()
        with connect(self.path, True) as db:
            db.execute("UPDATE week_base SET minutes=? WHERE employee='E04' AND week=?", (32 * 60, WEEK))
        self.volunteer("E03", case)
        self.volunteer("E04", case)
        self.assertEqual([(row["employee"], row["status"]) for row in self.app.state()["offers"]],
                         [("E02", "待回复")])
        self.msg("E02", "拒绝邀约")
        state = self.app.state()
        self.assertEqual(state["cases"][0]["order"]["new_name"], "方远")
        self.assertEqual({row["employee"]: row["status"] for row in self.registrations(case, state)},
                         {"E03": "已关闭", "E04": "已接班"})

    def test_acceptance_or_employee_return_closes_queue_and_reset_clears_both_chats(self):
        for sender, text, expected in (("E02", "接受邀约", "已补位"),
                                       ("E01", "我现在可以上班了", "已恢复原班")):
            with self.subTest(text=text):
                self.app.restart_demo()
                case = self.start()
                self.volunteer("E03", case)
                self.msg(sender, text)
                state = self.app.state()
                self.assertEqual(state["cases"][0]["status"], expected)
                self.assertEqual(self.registrations(case, state)[0]["status"], "已关闭")
                self.assertNotIn("E03", {row["employee"] for row in state["roster"]})
                self.msg("manager", "查班表", chat=MANAGER_CHAT)
                self.assertTrue(self.bots(CHAT))
                self.assertTrue(self.bots(MANAGER_CHAT))
                self.app.restart_demo()
                self.app = Agent(self.path)
                reset = self.app.state()
                for key in ("messages", "volunteers", "cases", "offers", "approvals", "audit", "calls"):
                    self.assertEqual(reset[key], [])
                self.assertEqual(reset["clock"], CLOCK)
                self.assertEqual({row["employee"] for row in reset["roster"]}, {"E01", "E06", "E07"})

    def test_legacy_three_column_registration_survives_migration_and_handoff(self):
        case = self.start()
        self.volunteer("E03", case)
        original, = self.app.state()["volunteers"]
        self.app.advance_clock({"minutes": 5})
        with connect(self.path, True) as db:
            old = db.execute("SELECT case_id,employee,status FROM volunteers").fetchall()
            db.execute("DROP TABLE volunteers")
            db.execute("""CREATE TABLE volunteers(case_id TEXT REFERENCES cases,
                          employee TEXT REFERENCES employees,status TEXT,
                          PRIMARY KEY(case_id,employee))""")
            db.executemany("INSERT INTO volunteers VALUES(?,?,?)", old)
        self.app = Agent(self.path)
        migrated, = self.app.state()["volunteers"]
        self.assertEqual((migrated["case_id"], migrated["employee"], migrated["status"]),
                         (case["id"], "E03", "排队中"))
        self.assertTrue({"message", "registered_at", "reason"} <= migrated.keys())
        self.assertEqual((migrated["message"], migrated["registered_at"]),
                         (original["message"], original["registered_at"]))
        self.assertNotEqual(migrated["registered_at"], self.app.state()["clock"])
        self.msg("E02", "拒绝邀约")
        final = self.app.state()
        self.assertEqual(final["volunteers"][0]["status"], "已接班")
        self.assertEqual((final["cases"][0]["order"]["new_name"], final["cases"][0]["order"]["source"]),
                         ("苏晴", "自愿补班"))
        self.assertEqual(len(final["offers"]), 1)
        self.assertEqual(final["offers"][0]["status"], "已拒绝")

    def test_explicit_time_selects_one_of_multiple_volunteer_windows(self):
        self.msg("E01", "明天九点到十一点请假")
        self.msg("E01", "确认请假")
        self.msg("E09", "明天十七点到二十一点请假")
        self.msg("E09", "确认请假")
        before = self.app.state()
        self.assertEqual(len([case for case in before["cases"] if case["status"] == "邀约中"]), 2)
        self.msg("E03", "自愿补班")
        self.assertEqual(self.app.state()["volunteers"], [])
        self.msg("E03", "明天九点到十一点我来顶班")
        after = self.app.state()
        registered, = after["volunteers"]
        selected = next(case for case in after["cases"] if case["id"] == registered["case_id"])
        self.assertEqual((selected["employee"], selected["requested_start"], selected["requested_end"]),
                         ("E01", "2026-11-28T09:00", "2026-11-28T11:00"))
        self.assertEqual(after["offers"], before["offers"])

    def test_only_registered_volunteer_fills_immediately_after_decline_or_timeout(self):
        for status in ("已拒绝", "超时未回复"):
            with self.subTest(status=status):
                self.app.restart_demo()
                self.msg("E01", "明天九点到十一点请假")
                self.msg("E01", "确认请假")
                self.msg("E04", "自愿补班")
                waiting = self.app.state()
                offer, = waiting["offers"]
                self.assertEqual((offer["employee"], offer["status"]), ("E02", "待回复"))
                self.assertEqual(waiting["volunteers"][0]["status"], "排队中")
                self.assertIsNone(waiting["cases"][0]["order"])

                if status == "已拒绝":
                    self.msg("E02", "拒绝邀约")
                else:
                    self.app.advance_clock({"at": offer["expires_at"][:16]})

                after = self.app.state()
                self.assertEqual(after["cases"][0]["order"]["new_name"], "方远")
                self.assertEqual(after["volunteers"][0]["status"], "已接班")
                self.assertEqual([(item["employee"], item["status"]) for item in after["offers"]],
                                 [("E02", status)])

    def test_delayed_model_volunteer_cannot_join_a_replacement_case(self):
        self.msg("E01", "明天九点到十一点请假")
        self.msg("E01", "确认请假")
        original = self.app.state()["cases"][0]["id"]
        self.app.settings.active = language.Config("https://example.invalid/v1", "fixture-model", "fixture-key")
        begun, release = threading.Event(), threading.Event()

        def delayed(*args):
            begun.set()
            release.wait(4)
            return language.result(language.VOLUNTEER)

        with patch.object(language, "model_call", side_effect=delayed), ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.msg, "E03", "那一段我能帮忙顶一下")
            try:
                self.assertTrue(begun.wait(3))
                self.msg("E01", "我现在可以上班了")
                self.msg("E01", "明天九点到十一点请假", action="申请请假")
                draft = next(case for case in self.app.state()["cases"] if case["status"] == "待本人确认")
                self.msg("E01", "确认请假", action="确认请假", target=draft["id"])
            finally:
                release.set()
            future.result()
        state = self.app.state()
        self.assertEqual(next(case for case in state["cases"] if case["id"] == original)["status"], "已恢复原班")
        self.assertEqual(next(case for case in state["cases"] if case["id"] != original)["status"], "邀约中")
        self.assertEqual(state["volunteers"], [])
        self.assertNotIn("E03", {row["employee"] for row in state["roster"]})


if __name__ == "__main__":
    unittest.main()
