"""Conversation routing and volunteer handoff acceptance tests using disposable stores."""
import tempfile
import unittest
from pathlib import Path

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
        self.assertEqual([(row["employee"], row["case_id"]) for row in queued], [("E03", lead_case["id"])])
        self.msg("E02", "拒绝邀约")
        state = self.app.state()
        self.assertEqual(next(row for row in state["cases"] if row["id"] == lead_case["id"])["status"], "已补位")
        self.assertEqual(next(row for row in state["cases"] if row["id"] == part_case["id"])["status"], "邀约中")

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


if __name__ == "__main__":
    unittest.main()
