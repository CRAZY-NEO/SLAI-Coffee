import io
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from cli import check_model
from intake import confirm_leave, parse_leave, prepare_leave
from scheduler import Scheduler


SHIFT = "sat-morning"


class DemoTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.database = Path(folder.name) / "demo.sqlite3"
        self.agent = Scheduler(self.database)

    def latest_case(self):
        return self.agent.board(SHIFT)["cases"][0]

    def active_invite(self):
        return next(invite for invite in self.latest_case()["invitations"] if invite["status"] == "pending")

    def test_decline_then_fill_then_approve_preserves_records_after_reopen(self):
        self.assertEqual(self.agent.board(SHIFT)["current"]["cost_cents"], 32800)
        self.agent.record_leave(SHIFT, "E01")
        first = self.active_invite()
        ranking = {row["id"]: row for row in self.latest_case()["ranking"]}
        self.assertEqual(first["employee_id"], "E02")
        self.assertIn("补班后 42 小时，超过上限 40 小时", ranking["E04"]["reasons"])
        self.agent.reply(first["id"], False, "明早有课")
        second = self.active_invite()
        self.assertEqual(second["employee_id"], "E03")
        self.agent.reply(second["id"], True)

        self.agent = Scheduler(self.database)
        case = self.latest_case()
        self.assertEqual(case["status"], "filled")
        self.assertEqual(case["invitations"][0]["note"], "明早有课")
        self.assertEqual(case["change_order"]["after"]["cost_cents"], 33600)
        self.assertEqual(self.agent.board(SHIFT)["weekly"]["E03"], 2400)

        self.agent.record_leave(SHIFT, "E03")
        case = self.latest_case()
        self.assertEqual(case["status"], "manager")
        self.assertEqual(case["contingency"]["role"], "senior")
        self.agent.decide(case["id"], True)
        self.assertEqual(self.latest_case()["status"], "approved")
        self.assertEqual(self.agent.board(SHIFT)["current"]["staff_minutes"], 480)

    def test_concurrent_confirmation_is_applied_once(self):
        self.agent.record_leave(SHIFT, "E01")
        invitation_id = self.active_invite()["id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.agent.reply(invitation_id, True), range(2)))
        self.assertEqual(results[0], results[1])
        board = self.agent.board(SHIFT)
        self.assertEqual(board["current"]["cost_cents"], 31200)
        self.assertEqual(board["weekly"]["E02"], 2160)
        self.assertEqual(sum(event["kind"] == "accepted" for event in board["audit"]), 1)

    def test_candidate_leave_invalidates_previous_invitation(self):
        self.agent.record_leave(SHIFT, "E01")
        expired = self.active_invite()["id"]
        self.agent.record_leave(SHIFT, "E02")
        self.agent.reply(expired, True)
        self.assertEqual(self.active_invite()["employee_id"], "E03")
        self.assertEqual(self.latest_case()["invitations"][0]["status"], "invalid")
        self.assertEqual(self.agent.board(SHIFT)["current"]["staff_minutes"], 480)

    def test_two_part_time_vacancies_cannot_share_one_employee(self):
        self.agent.record_leave(SHIFT, "E05")
        first = self.active_invite()["id"]
        self.agent.record_leave(SHIFT, "E06")
        second = self.active_invite()["id"]
        self.agent.reply(first, True)
        self.agent.reply(second, True)
        board = self.agent.board(SHIFT)
        team = [member["employee_id"] for member in board["current"]["team"]]
        self.assertEqual(team.count("E07"), 1)
        self.assertEqual(self.latest_case()["status"], "manager")

    def test_local_intake_requires_one_matching_whole_shift(self):
        with patch.dict(os.environ, {"SLAI_MODEL_URL": "", "OPENAI_API_KEY": ""}):
            self.assertEqual(parse_leave(self.agent, "林岚2026-11-28 08:00–12:00请假")[:2], (SHIFT, "E01"))
            with self.assertRaises(ValueError):
                parse_leave(self.agent, "林岚明早 8 点到 11 点请假")
            with self.assertRaises(ValueError):
                parse_leave(self.agent, "林岚和陈曦明早 8 点到 12 点请假")

    def test_short_message_uses_selected_employee_and_exact_date(self):
        self.assertEqual(parse_leave(self.agent, "发烧了，明早来不了", "E01", model_mode="local")[:2], (SHIFT, "E01"))
        self.assertEqual(parse_leave(self.agent, "周六早班请假", "E01", model_mode="local")[:2], (SHIFT, "E01"))
        for message in ("下周六早班请假", "明早或周日请假", "陈曦明早来不了"):
            with self.subTest(message=message), self.assertRaises(ValueError):
                parse_leave(self.agent, message, "E01", model_mode="local")

    def test_preview_must_be_reconfirmed_when_candidate_takes_the_slot(self):
        draft = prepare_leave(self.agent, "周六早班请假", "E02", model_mode="local")
        self.assertEqual(draft["expected_slots"], [])
        self.agent.record_leave(SHIFT, "E01")
        self.agent.reply(self.active_invite()["id"], True)
        with self.assertRaisesRegex(ValueError, "班表已变化"):
            confirm_leave(self.agent, draft)
        self.assertEqual(self.agent.board(SHIFT)["current"]["cost_cents"], 31200)
        refreshed = prepare_leave(self.agent, "周六早班请假", "E02", model_mode="local")
        confirm_leave(self.agent, refreshed)
        confirm_leave(self.agent, refreshed)
        self.assertEqual(len(self.agent.board(SHIFT)["cases"]), 2)
        self.assertEqual(self.active_invite()["employee_id"], "E03")

    def test_selected_emergency_plan_is_persisted_and_leaves_gap(self):
        self.agent.record_leave(SHIFT, "E01")
        self.agent.reply(self.active_invite()["id"], False)
        self.agent.reply(self.active_invite()["id"], False)
        case = self.latest_case()
        self.assertEqual(case["contingency"]["options"], ["borrow", "reduced"])
        self.agent.decide(case["id"], True, "reduced")
        self.agent = Scheduler(self.database)
        self.assertEqual(self.latest_case()["approved_plan"], "reduced")
        self.assertEqual(self.agent.board(SHIFT)["current"]["staff_minutes"], 480)

    def test_model_output_is_matched_against_local_data(self):
        result = {"employee_name": "陈曦", "start": "2026-11-28T08:00", "end": "2026-11-28T12:00"}
        payload = {"choices": [{"message": {"content": json.dumps(result)}}]}
        with patch.dict(os.environ, {"SLAI_MODEL_URL": "https://example.invalid/chat/completions",
                                     "SLAI_MODEL_NAME": "demo", "SLAI_MODEL_API_KEY": ""}), patch(
            "model_api._open", return_value=io.BytesIO(json.dumps(payload).encode())
        ):
            self.assertEqual(parse_leave(self.agent, "陈曦来不了")[:2], (SHIFT, "E03"))
        self.assertEqual(self.agent.board(SHIFT)["cases"], [])

    def test_model_check_requires_provider_success_without_local_fallback(self):
        env = {"SLAI_MODEL_URL": "https://example.invalid/chat/completions", "SLAI_MODEL_NAME": "demo"}
        with patch.dict(os.environ, env), patch("model_api._open", side_effect=OSError) as provider:
            with self.assertRaisesRegex(ValueError, "模型未能解析"):
                check_model(self.agent)
        provider.assert_called_once()
        self.assertEqual(self.agent.board(SHIFT)["cases"], [])


if __name__ == "__main__":
    unittest.main()
