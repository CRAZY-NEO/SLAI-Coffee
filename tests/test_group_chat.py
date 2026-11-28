import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from group_chat import GroupChat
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

    def messages(self):
        return self.chat.state(SHIFT)["chat"]["messages"]

    def targets(self, sender, action):
        rows = self.chat.state(SHIFT)["chat"]["actions"][sender]
        return [row["target"] for row in rows if row["action"] == action]

    def leave(self, sender="E01"):
        self.send(sender, "发烧了，明早来不了")
        self.send(sender, "确认整班请假")

    def test_leave_decline_accept_and_approval_all_remain_in_group_after_reopen(self):
        self.send("E01", "店长，我发烧了，明早来不了")
        self.assertEqual(self.board()["current"]["cost_cents"], 32800)
        self.assertEqual(self.board()["cases"], [])
        self.assertIn("@林岚", self.messages()[-1]["text"])
        self.send("E01", "确认")
        self.assertIn("@周楠", self.messages()[-1]["text"])
        self.send("E02", "家里有事，拒绝邀约")
        self.assertIn("@陈曦", self.messages()[-1]["text"])
        self.send("E03", "八点到十二点我都能顶")
        self.assertIn("¥328.00 → ¥336.00", self.messages()[-1]["text"])
        case = self.board()["cases"][0]
        self.assertEqual(case["invitations"][0]["note"], "家里有事，拒绝邀约")
        self.assertEqual(case["change_order"]["candidate"]["id"], "E03")
        self.send("E03", "周六早班请假")
        self.send("E03", "确认整班请假")
        self.assertIn("@店长", self.messages()[-1]["text"])
        vacancy = self.board()["cases"][0]["id"]
        self.send("E01", action="reduced", target=vacancy)
        self.assertEqual(self.board()["cases"][0]["status"], "manager")
        self.send("manager", "批准临时暂停复杂饮品")
        logged = self.messages()
        self.chat = GroupChat(Scheduler(self.path))
        self.assertEqual(self.messages(), logged)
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


if __name__ == "__main__":
    unittest.main()
