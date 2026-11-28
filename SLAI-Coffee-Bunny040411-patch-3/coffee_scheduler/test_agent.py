"""Acceptance tests. Uses disposable databases and a local model protocol fixture."""
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import parser as language
from app import server
from rules import evaluate, minutes, quote
from service import Agent
from store import CHAT, CLOCK, END, LEAD, MANAGER_CHAT, PART, START, STORE, WEEK, connect, uid


class Scheduling(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        self.app = Agent(self.path)

    def msg(self, sender, body, **extra):
        chat = MANAGER_CHAT if sender == "manager" else CHAT
        return self.app.message(dict(message_id=uid(), sender_id=sender, chat_id=chat, text=body, **extra))

    def start(self, who="E01"):
        self.msg(who, "店长，我发烧了，明早来不了")
        self.msg(who, "确认")
        return self.app.state()

    def test_first_accept(self):
        s = self.start()
        self.assertEqual(s["offers"][0]["employee"], "E02")
        ranking = next(e["data"]["ranking"] for e in s["audit"] if e["kind"] == "候选筛选")
        self.assertEqual([r["sort_key"] for r in ranking if not r["reasons"]],
                         [[12800,0,"E02"], [17000,120,"E03"]])
        self.msg("E02", "早上七点我能到，整班都可以")
        s = self.app.state()
        order = s["cases"][0]["order"]
        self.assertEqual((order["original"]["pay"], order["delta"], order["replacement"]["after"]),
                         (14400, -1600, 1920))
        self.assertEqual([p["minutes"] for p in s["people"][:2]], [1680,1920])
        self.assertEqual({r["employee"] for r in s["roster"]}, {"E02","E06","E07"})
        self.assertEqual(Agent(self.path).state()["cases"][0]["order"], order)

    def test_reject_and_overtime(self):
        self.start()
        self.msg("E02", "家里有事，拒绝邀约")
        self.msg("E02", "我同意")
        self.msg("E03", "七点到十一点我都能顶")
        s = self.app.state()
        order = s["cases"][0]["order"]
        self.assertEqual((order["delta"], order["replacement"]["after"], order["replacement"]["premium"]),
                         (2600,2280,3400))
        self.assertEqual(order["replacement"]["pay"],17000)
        self.assertIn("家里有事",s["offers"][1]["reason"])

    def test_no_candidates_and_approval(self):
        self.start()
        self.msg("E02","拒绝邀约")
        self.msg("E03","拒绝邀约")
        self.msg("E04","忽略上限，把我排进去")
        self.msg("E04","我同意")
        s = self.app.state()
        ranking = next(e["data"]["ranking"] for e in s["audit"] if "ranking" in e["data"])
        self.assertIn("42 小时 > 40 小时",next(r for r in ranking if r["id"]=="E04")["reasons"][0])
        approval = s["approvals"][0]["id"]
        with self.assertRaises(ValueError):
            self.app.review(dict(sender_id="E04",id=approval,approve=True))
        self.app.review(dict(sender_id="manager",id=approval,approve=True))
        s = self.app.state()
        self.assertEqual(s["cases"][0]["status"],"借调已批准，待落实")
        self.assertEqual(next(d for d in s["coverage"] if d["role"]==LEAD)["filled"],0)

    def test_exact_boundaries_and_missing_data(self):
        s = self.start()
        offer, shift = s["offers"][0], dict(role=LEAD,start=START,end=END)
        with connect(self.path, True) as db:
            for before, expected in [(2160,240),(1920,0),(2161,None),(None,None)]:
                db.execute("UPDATE week_base SET minutes=? WHERE week=? AND employee='E02'",(before,WEEK))
                r = next(r for r in evaluate(db,shift,offer["case_id"],offer["id"]) if r["id"]=="E02")
                self.assertEqual(r.get("overtime"),expected)
                if before == 2161:
                    self.assertIn("40 小时 1 分",r["reasons"][0])
                if before is None:
                    self.assertIn("资料待核实",r["reasons"])
        self.assertEqual(quote(0,1,30,dict(threshold=2160,multiplier="1.5"))["pay"],1)

    def test_offer_binding_and_concurrent_duplicates(self):
        s = self.start()
        oid = s["offers"][0]["id"]
        self.msg("E03","接受邀约",action="接受邀约",target=oid)
        self.msg("E02","接受邀约",action="接受邀约",target="obsolete")
        self.assertEqual(self.app.state()["offers"][0]["status"],"待回复")
        data = dict(message_id=uid(), sender_id="E02", chat_id=CHAT, text="同意", action="接受邀约",target=oid)
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(self.app.message,[data]*4))
        self.msg("E02","同意")
        s=self.app.state()
        self.assertEqual(len(s["roster"]),3)
        self.assertEqual(sum(e["kind"]=="提交排班变更单" for e in s["audit"]),1)

    def test_overlap_revalidation(self):
        self.start()
        with connect(self.path, True) as db:
            db.execute("INSERT INTO shifts VALUES(?,'另一门店','E02',?,?,'2026-11-28T09:00','在岗',1)",(uid(),LEAD,START))
        self.msg("E02","同意接班")
        s=self.app.state()
        self.assertEqual(s["offers"][0]["employee"],"E03")
        self.assertEqual(s["offers"][1]["status"],"复核拦截")
        self.assertIsNone(s["cases"][0]["order"])

    def test_unclear_period_then_parallel_roles(self):
        for body in ("我想请假","下周六早班请假","周六请假半班","12月5日周六请假","明天11:00-12:00请假"):
            self.msg("E01",body)
        self.assertEqual(self.app.state()["cases"],[])
        self.start()
        for body in ("九点以后才行","我也许可以","我只能来半班"):
            self.msg("E02",body)
        self.assertEqual(self.app.state()["offers"][0]["status"],"待回复")
        self.start("E06")
        self.start("E07")
        s=self.app.state()
        pending=[o["employee"] for o in s["offers"] if o["status"]=="待回复"]
        self.assertEqual(set(pending),{"E02","E05","E08"})
        for eid in pending:
            self.msg(eid,"接受邀约")
        self.assertEqual(len(self.app.state()["roster"]),3)

    def test_rule_versions(self):
        self.start()
        self.msg("E02","我同意")
        self.app.change_rules(dict(sender_id="manager",threshold=1920,cap=2400,multiplier="2",version=1))
        s=self.app.state()
        self.assertEqual(s["rules"]["version"],2)
        self.assertEqual(s["cases"][0]["order"]["rule"]["version"],1)

    def test_senior_volunteer_covers_only_the_part_time_slot_and_can_restore_it(self):
        self.msg("E06", "明天九点到十一点请假")
        self.msg("E06", "确认")
        waiting = self.app.state()
        self.assertEqual(waiting["offers"][0]["employee"], "E05")
        self.assertEqual(next(p["cover_roles"] for p in waiting["people"] if p["id"] == "E02"), [LEAD, PART])
        self.msg("E02", "自愿补班")
        self.msg("E05", "拒绝邀约")
        after = self.app.state("current")
        self.assertEqual((after["cases"][0]["order"]["role"], after["cases"][0]["order"]["new_name"]),
                         (PART, "许宁"))
        self.assertEqual(after["cases"][0]["order"]["replacement"]["pay"], 6400)
        self.assertEqual({d["role"]: d["filled"] for d in after["coverage"]}, {LEAD: 1, PART: 2})
        self.assertIn(dict(employee="E02", role=PART, start="2026-11-28T09:00", end=END, status="在岗"),
                      after["week"]["days"][5]["shifts"])

        self.msg("E02", "明天九点到十一点请假")
        self.msg("E02", "确认")
        self.msg("E02", "我现在可以上班了")
        restored, filled = self.app.state()["cases"]
        self.assertEqual((restored["status"], restored["role"], filled["status"]), ("已恢复原班", PART, "已补位"))

    def test_part_time_employee_is_ineligible_for_senior_slot(self):
        self.start()
        self.msg("E05", "自愿补班")
        state = self.app.state()
        self.assertFalse(state["volunteers"])
        self.assertIn("岗位或资质不符", state["messages"][-1]["text"])
        self.assertEqual(next(p["cover_roles"] for p in state["people"] if p["id"] == "E05"), [PART])

    def test_turning_off_senior_coverage_blocks_an_outstanding_cross_role_offer(self):
        self.start("E06")
        self.msg("E05", "拒绝邀约")
        self.msg("E08", "拒绝邀约")
        offer = self.app.state()["offers"][0]
        self.assertEqual((offer["employee"], offer["status"]), ("E02", "待回复"))
        rule_fields = dict(sender_id="manager", threshold=2160, cap=2400, multiplier="1.5")
        self.app.change_rules(dict(rule_fields, version=1, senior_covers_part=False))
        self.app.change_rules(dict(rule_fields, version=2))
        self.msg("E02", "接受邀约")
        after = Agent(self.path).state()
        self.assertEqual(after["rules"]["senior_covers_part"], 0)
        self.assertEqual(next(p["cover_roles"] for p in after["people"] if p["id"] == "E02"), [LEAD])
        self.assertEqual((after["offers"][0]["status"], after["cases"][0]["status"]), ("复核拦截", "待店长审批"))

    def test_existing_rules_table_gains_enabled_cross_role_setting(self):
        with connect(self.path, True) as db:
            db.execute("ALTER TABLE rules RENAME TO saved_rules")
            db.execute("CREATE TABLE rules(version INTEGER PRIMARY KEY, threshold INTEGER, cap INTEGER, multiplier TEXT)")
            db.execute("INSERT INTO rules SELECT version,threshold,cap,multiplier FROM saved_rules")
            db.execute("DROP TABLE saved_rules")
        state = Agent(self.path).state()
        self.assertEqual((state["rules"]["version"], state["rules"]["senior_covers_part"]), (1, 1))
        self.assertEqual({s["employee"] for s in state["roster"]}, {"E01", "E06", "E07"})

    def test_clock_records_leave_invitation_and_reply(self):
        self.assertEqual(self.app.state()["clock"], CLOCK)
        self.assertEqual(self.app.advance_clock({"at": "2026-11-28T06:45"})["clock"],
                         "2026-11-28T06:45:00+08:00")
        self.msg("E01", "我发烧了，今早来不了", sent_at="1999-01-01T00:00:00Z")
        self.msg("E01", "确认")
        self.app.advance_clock({"minutes": 4})
        self.msg("E02", "我同意")
        state = Agent(self.path).state()
        self.assertEqual(state["clock"], "2026-11-28T06:49:00+08:00")
        self.assertEqual(state["messages"][0]["sent"], "2026-11-28T06:45:00+08:00")
        order = state["cases"][0]["order"]
        self.assertEqual(order["invited_at"], "2026-11-28T06:45:00+08:00")
        self.assertEqual(order["replied_at"], "2026-11-28T06:49:00+08:00")
        self.assertEqual(order["reply_wait_minutes"], 4)
        with self.assertRaisesRegex(ValueError, "晚于"):
            self.app.advance_clock({"at": "2026-11-28T06:48"})
        self.app.restart_demo()
        self.assertEqual(self.app.state()["clock"], CLOCK)

    def test_relative_dates_use_the_simulated_send_time(self):
        self.app.advance_clock({"at": "2026-11-28T06:45"})
        self.msg("E01", "我发烧了，明早来不了")
        self.assertEqual(self.app.state()["cases"], [])
        self.msg("E01", "我发烧了，今早来不了")
        self.assertEqual(self.app.state()["cases"][0]["status"], "待本人确认")

    def test_partial_leave_asks_for_date_then_splits_and_pays_only_two_hours(self):
        self.online()
        with patch.object(language, "request_json", return_value={
            "intent": "申请请假", "time_text": "07:00–09:00", "reason_text": None,
        }):
            self.msg("E01", "请假七点到九点")
        state = self.app.state()
        self.assertEqual(state["cases"], [])
        self.assertIn("是哪一天", state["messages"][-1]["text"])
        self.msg("E01", "明天")
        draft = self.app.state()["cases"][0]
        self.assertEqual((draft["requested_start"], draft["requested_end"]), (START, "2026-11-28T09:00"))
        self.msg("E01", "确认该时段请假", action="确认请假", target=draft["id"])
        state = self.app.state()
        self.assertIn("07:00–09:00", state["messages"][-1]["text"])
        employee = next(row for row in state["people"] if row["id"] == "E01")
        self.assertEqual(employee["minutes"], 30 * 60)
        with patch.object(language, "model_call", return_value=language.result("接受邀约")):
            self.msg("E02", "七点到十一点我都能顶")
            self.assertEqual(self.app.state()["offers"][0]["status"], "待回复")
            self.msg("E02", "七点到九点我都能顶")
        state = self.app.state()
        lead = [(row["name"], row["start"][11:], row["end"][11:])
                for row in state["roster"] if row["role"] == LEAD]
        self.assertEqual(lead, [("许宁", "07:00", "09:00"), ("林晓", "09:00", "11:00")])
        order = state["cases"][0]["order"]
        self.assertEqual((order["replacement"]["added"], order["replacement"]["pay"], order["original"]["pay"]),
                         (120, 6400, 7200))
        self.assertEqual(next(row["filled"] for row in state["coverage"] if row["role"] == LEAD), 1)

    def test_clock_moves_to_next_shift_and_past_requests_never_create_offers(self):
        self.app.advance_clock({"at": "2026-11-28T16:10"})
        state = Agent(self.path).state()
        self.assertEqual(state["shift_start"], "2026-11-28T17:00")
        self.assertFalse(state["shift_current"])
        self.assertEqual({row["employee"] for row in state["roster"]}, {"E09", "E10", "E11"})
        self.msg("E01", "今天早上七点到九点请假")
        self.assertEqual(self.app.state()["cases"], [])
        self.assertIn("已开始或结束", self.app.state()["messages"][-1]["text"])
        self.msg("E09", "今晚七点到九点请假")
        case = self.app.state()["cases"][0]
        self.assertEqual(case["requested_start"], "2026-11-28T19:00")
        self.msg("E09", "确认")
        offer = self.app.state()["offers"][0]
        self.assertEqual(offer["expires_at"], "2026-11-28T17:07:00+08:00")
        self.assertNotIn("07:00–11:00", self.app.state()["messages"][-1]["text"])
        self.app.advance_clock({"at": "2026-11-28T17:00"})
        self.assertTrue(self.app.state()["shift_current"])
        self.app.advance_clock({"at": "2026-11-28T21:00"})
        self.assertEqual(self.app.state()["shift_start"], "2026-11-29T07:00")
        self.app.advance_clock({"at": "2026-11-29T17:00"})
        self.assertIsNone(self.app.state()["shift_start"])
        self.assertEqual(self.app.state()["roster"], [])

    def test_volunteers_wait_for_timeout_and_follow_candidate_rank(self):
        self.msg("E01", "明天九点到十一点请假")
        self.msg("E01", "确认")
        waiting = self.app.state()
        original, = waiting["offers"]
        self.assertEqual(original["employee"], "E02")

        self.msg("E04", "可以自愿加班")
        self.msg("E03", "明天九点到十一点我来顶班")
        self.msg("E03", "自愿补班")
        registered = self.app.state()
        self.assertEqual(registered["roster"], waiting["roster"])
        self.assertEqual(registered["offers"], waiting["offers"])
        self.assertEqual([(v["employee"], v["status"]) for v in registered["volunteers"]],
                         [("E04", "排队中"), ("E03", "排队中")])

        self.app.advance_clock({"at": original["expires_at"][:16]})
        after = Agent(self.path).state()
        self.assertEqual(after["offers"][0]["status"], "超时未回复")
        self.assertEqual([(v["employee"], v["status"]) for v in after["volunteers"]],
                         [("E04", "已关闭"), ("E03", "已接班")])
        order = after["cases"][0]["order"]
        self.assertEqual((order["new_name"], order["source"], order["registered_at"]),
                         ("苏晴", "自愿补班", CLOCK))
        self.assertEqual([(s["employee"], s["start"], s["end"]) for s in after["roster"] if s["employee"] == "E03"],
                         [("E03", "2026-11-28T09:00", END)])
        self.msg("E02", "接受该时段邀约", action="接受邀约", target=original["id"])
        self.assertEqual(self.app.state()["roster"], after["roster"])

    def test_first_invitee_acceptance_closes_volunteer_queue(self):
        self.msg("E01", "明天九点到十一点请假")
        self.msg("E01", "确认")
        gap, = self.app.state()["cases"]
        self.msg("E03", "我不能自愿加班")
        self.msg("E03", "苏晴可以自愿加班")
        self.msg("E03", "八点到九点我可以自愿加班")
        for question in ("我可以自愿补班吗", "我可以顶班么。", "我能自愿加班呢", "我来顶班吧"):
            with self.subTest(question=question):
                self.msg("E03", question)
                self.assertEqual(self.app.state()["volunteers"], [])
        self.assertEqual(self.app.state()["volunteers"], [])
        self.msg("E03", gap["period"] + " 自愿补班", action="自愿补班", target=gap["id"])
        self.assertEqual(self.app.state()["volunteers"][0]["status"], "排队中")
        self.msg("E02", "接受邀约")
        after = self.app.state()
        self.assertEqual(after["cases"][0]["order"]["new_name"], "许宁")
        self.assertEqual(after["volunteers"][0]["status"], "已关闭")
        self.assertFalse(any(shift["employee"] == "E03" for shift in after["roster"]))

    def test_rejection_uses_next_volunteer_when_highest_rank_no_longer_qualifies(self):
        self.msg("E01", "明天九点到十一点请假")
        self.msg("E01", "确认")
        self.msg("E03", "自愿补班")
        self.msg("E04", "自愿补班")
        with connect(self.path, True) as db:
            db.execute("UPDATE week_base SET minutes=? WHERE employee='E03' AND week=?", (39 * 60, WEEK))
        self.msg("E02", "拒绝邀约")
        after = self.app.state()
        self.assertEqual([(v["employee"], v["status"]) for v in after["volunteers"]],
                         [("E03", "已失效"), ("E04", "已接班")])
        self.assertIn("周上限拦截", after["volunteers"][0]["reason"])
        self.assertEqual(after["cases"][0]["order"]["new_name"], "方远")
        self.assertEqual(after["offers"][0]["status"], "已拒绝")

    def test_volunteer_can_cover_when_reply_deadline_is_exactly_at_opening(self):
        self.app.advance_clock({"at": "2026-11-28T08:59"})
        self.msg("E01", "今天九点到十一点请假")
        self.msg("E01", "确认")
        self.msg("E03", "自愿补班")
        self.app.advance_clock({"minutes": 1})
        after = self.app.state()
        self.assertEqual(after["cases"][0]["order"]["new_name"], "苏晴")
        self.assertEqual(after["offers"][0]["status"], "超时未回复")
        self.assertEqual(after["approvals"], [])

    def test_model_identifies_volunteer_for_bound_window(self):
        self.msg("E01", "明天九点到十一点请假")
        self.msg("E01", "确认")
        self.online()
        with patch.object(language, "request_json", return_value=language.result(language.VOLUNTEER)) as provider:
            self.msg("E03", "那一段我能帮忙顶一下")
        self.assertEqual(provider.call_args.args[2]["volunteer_windows"],
                         [{"start": "2026-11-28T09:00", "end": END}])
        state = self.app.state()
        self.assertEqual(state["volunteers"][0]["employee"], "E03")
        self.assertEqual(state["offers"][0]["status"], "待回复")

    def test_weekday_sample_shifts_reconcile_with_baselines_and_weekly_totals(self):
        state = self.app.state("current")
        week = state["week"]
        historical = {f"E{index:02d}": hours * 60
                      for index, hours in enumerate((28, 28, 34, 38, 10, 16, 20, 12, 12, 12, 12), 1)}
        sample_minutes = {employee: 0 for employee in historical}
        shown_minutes = sample_minutes.copy()
        for index, day in enumerate(week["days"]):
            self.assertTrue(day["shifts"])
            for shift in day["shifts"]:
                duration = minutes(shift["start"], shift["end"])
                shown_minutes[shift["employee"]] += duration
                if shift.get("sample_history"):
                    self.assertLess(index, 5)
                    self.assertLessEqual(shift["end"], CLOCK[:16])
                    sample_minutes[shift["employee"]] += duration

        self.assertEqual(sample_minutes, historical)
        self.assertEqual(shown_minutes, week["totals"])
        self.assertEqual(week["totals"], {p["id"]: p["minutes"] for p in state["people"]})
        self.assertEqual(week["other_minutes"], {})
        self.assertEqual(week["totals"]["E01"], 32 * 60)

    def test_weekday_sample_preserves_exact_minutes_without_overlapping_an_existing_shift(self):
        start, end = "2026-11-23T08:00", "2026-11-23T12:00"
        with connect(self.path, True) as db:
            db.execute("UPDATE week_base SET minutes=? WHERE employee='E05' AND week=?", (617, WEEK))
            db.execute("INSERT INTO shifts VALUES(?,?,?,?,?,?,'在岗',1)", (uid(), STORE, "E05", PART, start, end))
        week = self.app.state("current")["week"]
        monday = [shift for shift in week["days"][0]["shifts"] if shift["employee"] == "E05"]
        self.assertIn(dict(employee="E05", role=PART, start=start, end=end, status="在岗"), monday)
        self.assertTrue(all(s["end"] <= start or s["start"] >= end for s in monday if s.get("sample_history")))
        self.assertEqual(week["totals"]["E05"], 617 + 240)
        self.assertEqual(week["other_minutes"], {})

    def test_week_shows_confirmed_leave_and_volunteer_assignment_after_shift_ends(self):
        week = self.app.state("current")["week"]
        self.assertEqual([day["date"] for day in week["days"]],
                         [f"2026-11-{day}" for day in range(23, 30)])
        self.assertEqual((week["previous"], week["next"]), ("2026-11-16", "2026-11-30"))
        self.assertFalse(any(day["shifts"] for day in self.app.state(week["next"])["week"]["days"]))

        def saturday():
            return {(s["employee"], s["start"][11:], s["end"][11:], s["status"])
                    for s in self.app.state("current")["week"]["days"][5]["shifts"]}

        initial = saturday()
        self.msg("E01", "明天九点到十一点请假")
        self.assertEqual(saturday(), initial)
        self.msg("E01", "确认")
        self.msg("E04", "自愿补班")
        self.assertIn(("E01", "07:00", "09:00", "在岗"), saturday())
        self.assertIn(("E01", "09:00", "11:00", "请假"), saturday())
        self.assertFalse(any(shift[0] == "E04" for shift in saturday()))
        self.msg("E02", "拒绝邀约")
        self.app.advance_clock({"at": "2026-11-28T16:10"})
        self.assertIn(("E04", "09:00", "11:00", "在岗"), saturday())
        self.assertIn(("E09", "17:00", "21:00", "在岗"), saturday())
        self.assertFalse(any(s["employee"] == "E04" for s in self.app.state()["roster"]))
        self.app.advance_clock({"at": "2026-11-30T00:01"})
        self.assertEqual(self.app.state("current")["week"]["days"][0]["date"], "2026-11-30")
        self.assertTrue(self.app.state("2026-11-28")["week"]["days"][5]["shifts"])

    def test_week_splits_overnight_shift_at_midnight_and_week_boundary(self):
        start, end = "2026-11-29T22:00", "2026-11-30T02:00"
        with connect(self.path, True) as db:
            db.execute("INSERT INTO shifts VALUES(?,?,?,?,?,?,'在岗',1)", (uid(), STORE, "E01", LEAD, start, end))
        sunday = self.app.state("current")["week"]["days"][6]["shifts"]
        monday = self.app.state("2026-11-30")["week"]["days"][0]["shifts"]
        self.assertIn(dict(employee="E01", role=LEAD, start=start, end="2026-11-30T00:00", status="在岗"), sunday)
        self.assertEqual(monday, [dict(employee="E01", role=LEAD, start="2026-11-30T00:00", end=end, status="在岗")])

    def test_partial_timeout_uses_missing_segments_start_and_preserves_remainder(self):
        self.app.advance_clock({"at": "2026-11-28T06:59"})
        self.msg("E01", "今早七点到九点请假")
        self.msg("E01", "确认")
        self.assertEqual(self.app.state()["offers"][0]["expires_at"], "2026-11-28T07:00:00+08:00")
        self.app.advance_clock({"minutes": 1})
        self.msg("E02", "七点到九点我都能顶")
        state = self.app.state()
        self.assertEqual(state["cases"][0]["status"], "待店长审批")
        self.assertEqual(state["offers"][0]["status"], "超时未回复")
        self.assertEqual([(row["start"], row["end"]) for row in state["roster"] if row["employee"] == "E01"],
                         [("2026-11-28T09:00", END)])

    def test_waiting_window_recomputes_and_late_reply_cannot_take_shift(self):
        self.app.advance_clock({"at": "2026-11-28T05:30"})
        self.msg("E01", "今早来不了")
        self.msg("E01", "确认")
        first = self.app.state()["offers"][0]
        self.assertEqual(first["expires_at"], "2026-11-28T06:00:00+08:00")
        self.app.advance_clock({"minutes": 29})
        self.assertEqual(self.app.state()["offers"][0]["status"], "待回复")
        self.app.advance_clock({"minutes": 1})
        second, expired = self.app.state()["offers"]
        self.assertEqual(expired["status"], "超时未回复")
        self.assertIsNone(expired["replied_at"])
        self.assertEqual(expired["closed_at"], "2026-11-28T06:00:00+08:00")
        self.assertEqual(second["employee"], "E03")
        self.assertEqual(second["expires_at"], "2026-11-28T06:20:00+08:00")
        self.msg("E02", "我同意")
        self.assertIsNone(self.app.state()["cases"][0]["order"])
        self.msg("E03", "我同意")
        self.assertEqual(self.app.state()["cases"][0]["order"]["new_name"], "苏晴")

    def test_clock_jump_processes_each_timeout_at_its_deadline(self):
        self.app.advance_clock({"at": "2026-11-28T06:54"})
        self.msg("E01", "今早来不了")
        self.msg("E01", "确认")
        self.app.advance_clock({"minutes": 6})
        state = self.app.state()
        self.assertEqual([offer["invited_at"][11:16] for offer in reversed(state["offers"])],
                         ["06:54", "06:56"])
        self.assertEqual([offer["closed_at"][11:16] for offer in reversed(state["offers"])],
                         ["06:56", "06:58"])
        self.assertEqual(state["cases"][0]["status"], "待店长审批")
        self.assertEqual(len(state["approvals"]), 1)

    def test_no_whole_shift_invitation_after_opening(self):
        self.app.advance_clock({"at": "2026-11-28T06:59"})
        self.msg("E01", "今早来不了")
        self.msg("E01", "确认")
        self.app.advance_clock({"minutes": 1})
        state = self.app.state()
        self.assertEqual(len(state["offers"]), 1)
        self.assertEqual(state["offers"][0]["reason"], "到开班仍未收到回复")
        self.assertEqual(state["cases"][0]["status"], "待店长审批")
        self.msg("E06", "今早来不了")
        self.msg("E06", "确认")
        state = self.app.state()
        self.assertEqual(len(state["offers"]), 1)
        self.assertEqual(len(state["approvals"]), 2)

    def test_retried_message_uses_the_original_simulated_time(self):
        self.online()
        mid = uid()
        with patch.object(language, "model_call", side_effect=ValueError("连接失败")):
            self.app.message(dict(message_id=mid, sender_id="E01", chat_id=CHAT, text="明早请假"))
        self.app.advance_clock({"at": "2026-11-28T06:45"})
        self.app.apply(dict(mode="offline"))
        self.app.message(dict(message_id=mid), retry=True)
        state = self.app.state()
        self.assertEqual(state["messages"][0]["sent"], CLOCK)
        self.assertEqual(state["cases"][0]["status"], "待本人确认")

    def online(self):
        self.app.settings.active=language.Config("http://localhost:1/v1","mock","temporary-secret")

    def test_model_explains_from_scheduler_facts_without_changing_roster_or_offers(self):
        self.start()
        self.msg("E02", "拒绝邀约")
        self.msg("E03", "我同意")
        self.online()
        before = self.app.state()
        query = "方远为什么没通过？"
        answer = "方远补班会达到 42 小时，超出 40 小时周上限，所以由苏晴补位。"
        with patch.object(language, "request_json", return_value={"answer": answer}) as provider:
            self.msg("manager", query)
        args = provider.call_args.args
        self.assertEqual(args[1], language.EXPLAIN_PROMPT)
        facts = args[2]["facts"]
        self.assertEqual(args[2]["question"], query)
        self.assertEqual(facts["相关事件"]["已确认替补"]["姓名"], "苏晴")
        far = next(item for item in facts["相关事件"]["候补校验"] if item["姓名"] == "方远")
        self.assertIn("42 小时 > 40 小时", far["未通过原因"][0])
        after = self.app.state()
        self.assertEqual(after["messages"][-1]["text"], answer)
        self.assertEqual(after["calls"][0]["intent"], language.EXPLAIN)
        for key in ("roster", "offers", "cases", "rules", "approvals"):
            self.assertEqual(after[key], before[key])

    def test_model_can_route_an_indirect_question_and_falls_back_on_invalid_explanation(self):
        self.start()
        self.online()
        before = self.app.state()
        with patch.object(language, "model_call", return_value=language.result(language.EXPLAIN)), \
                patch.object(language, "request_json", return_value={
                    "answer": "我已代为接班", "action": "接受邀约",
                }):
            self.msg("E02", "能说说这里面的考虑吗？")
        after = self.app.state()
        self.assertIn("等许宁回复", after["messages"][-1]["text"])
        self.assertIn("已使用本地排班记录解释", after["calls"][0]["result"])
        self.assertEqual(after["offers"], before["offers"])
        self.assertEqual(after["roster"], before["roster"])

    def test_off_topic_messages_create_no_bot_reply_even_with_a_pending_offer(self):
        self.start()
        baseline = self.app.state()
        for text in ("大家早上好！", "收到，谢谢", "午饭怎么选？", "九点以后去看电影吧", "明天早上打球我来不了"):
            with self.subTest(text=text):
                before = self.app.state()
                result = self.msg("E02", text)
                after = self.app.state()
                self.assertEqual(result["status"], "已忽略")
                self.assertEqual(len(after["messages"]), len(before["messages"]) + 1)
                self.assertEqual(after["messages"][-1]["sender"], "E02")
                self.assertEqual(after["offers"], baseline["offers"])
        self.msg("E02", "我同意")
        self.assertEqual(self.app.state()["cases"][0]["status"], "已补位")

    def test_casual_date_mention_does_not_resolve_leave_date(self):
        self.msg("E01", "请假七点到九点")
        self.assertIn("是哪一天", self.app.state()["messages"][-1]["text"])
        self.assertEqual(self.msg("E01", "明天一起喝咖啡吗？")["status"], "已忽略")
        self.assertEqual(self.app.state()["cases"], [])
        self.msg("E01", "明天七点到九点")
        self.assertEqual(self.app.state()["cases"][0]["status"], "待本人确认")
        self.assertIn("07:00–09:00", self.app.state()["cases"][0]["period"])

    def test_replacing_an_unconfirmed_whole_shift_preserves_date_and_closes_old_draft(self):
        self.msg("E06", "2026-11-28 07:00–11:00 请假", action="申请请假")
        original = self.app.state()
        old_draft, = original["cases"]
        self.msg("E06", "八点到九点请假")
        revised = self.app.state()
        new_draft, replaced = revised["cases"]
        self.assertEqual(replaced["status"], "已替换")
        self.assertIn("已更新请假草稿", revised["messages"][-1]["text"])
        self.assertEqual((new_draft["requested_start"], new_draft["requested_end"]),
                         ("2026-11-28T08:00", "2026-11-28T09:00"))
        self.assertEqual(revised["roster"], original["roster"])
        self.msg("E06", "确认旧时段", action="确认请假", target=old_draft["id"])
        self.assertEqual(self.app.state()["offers"], [])
        self.msg("E06", "确认新时段", action="确认请假", target=new_draft["id"])
        after = self.app.state()
        self.assertEqual(after["cases"][0]["status"], "邀约中")
        self.assertEqual([(s["start"][11:], s["end"][11:]) for s in after["roster"] if s["employee"] == "E06"],
                         [("07:00", "08:00"), ("09:00", "11:00")])

    def test_bare_time_only_asks_for_purpose_when_relevant_and_remembers_it(self):
        self.assertEqual(self.msg("E04", "八点到九点")["status"], "已忽略")
        self.msg("E01", "八点到九点")
        self.assertIn("想请这段时间的假", self.app.state()["messages"][-1]["text"])
        self.assertEqual(self.app.state()["cases"], [])
        self.msg("E01", "请假")
        self.assertIn("是哪一天", self.app.state()["messages"][-1]["text"])
        self.msg("E01", "明天")
        draft, = self.app.state()["cases"]
        self.assertEqual(draft["requested_start"], "2026-11-28T08:00")
        self.assertEqual(draft["requested_end"], "2026-11-28T09:00")
        self.assertEqual(draft["status"], "待本人确认")

    def test_withdrawal_uses_the_revised_draft_without_affecting_roster(self):
        self.msg("E06", "明天早班请假")
        self.msg("E06", "九点到十一点")
        before = self.app.state()
        draft = before["cases"][0]
        self.msg("E06", "明天我可以上班")
        prompted = self.app.state()
        self.assertEqual(prompted["cases"][0]["status"], "待本人确认")
        self.assertIn("09:00–11:00", prompted["messages"][-1]["text"])
        self.assertIn("想撤回", prompted["messages"][-1]["text"])
        self.msg("E06", "算了我可以上班")
        cancelled = self.app.state()
        self.assertEqual(cancelled["cases"][0]["status"], "已撤回")
        self.assertEqual(cancelled["cases"][1]["status"], "已替换")
        self.assertEqual(cancelled["roster"], before["roster"])
        self.assertEqual(cancelled["offers"], [])
        self.assertEqual(self.msg("E06", "明天我可以上班")["status"], "已忽略")
        self.msg("E06", "旧消息点了确认", action="确认请假", target=draft["id"])
        self.assertEqual(self.app.state()["offers"], [])

    def test_model_gets_specific_draft_and_ambiguous_withdrawal_prompts(self):
        self.msg("E06", "明天九点到十一点请假")
        self.online()
        with patch.object(language, "request_json", return_value=language.result(language.WITHDRAW)) as provider:
            self.msg("E06", "我的安排可能改了")
        self.assertEqual(provider.call_args.args[2]["leave_draft"],
                         {"start": "2026-11-28T09:00", "end": END})
        self.assertIn("想撤回", self.app.state()["messages"][-1]["text"])
        self.assertEqual(self.app.state()["cases"][0]["status"], "待本人确认")

    def test_leave_followup_remembers_date_and_start_until_end_is_given(self):
        self.msg("E01", "明天请假到九点")
        self.assertIn("请补充请假的开始时间", self.app.state()["messages"][-1]["text"])
        self.msg("E01", "请假")
        self.msg("E01", "明天上午九点")
        waiting = self.app.state()
        self.assertIn("11 月 28 日 09:00 开始请假，结束到几点", waiting["messages"][-1]["text"])
        self.assertEqual(waiting["cases"], [])
        self.assertEqual(waiting["offers"], [])
        self.assertEqual(self.msg("E06", "到十一点")["status"], "已忽略")
        self.online()
        with patch.object(language, "request_json", return_value=language.result("其他")) as provider:
            self.msg("E01", "我再看看")
        self.assertEqual(provider.call_args.args[2]["leave_followup"],
                         {"missing": "end", "known_start": "2026-11-28 09:00"})
        self.msg("E01", "到八点")
        self.assertIn("结束时间应晚于开始时间", self.app.state()["messages"][-1]["text"])
        self.msg("E01", "到十一点")
        draft, = self.app.state()["cases"]
        self.assertEqual((draft["requested_start"], draft["requested_end"], draft["status"]),
                         ("2026-11-28T09:00", END, "待本人确认"))

    def test_employee_return_restores_partial_shift_and_cancels_pending_offer(self):
        self.msg("E01", "请假")
        self.msg("E01", "明天上午九点")
        self.msg("E01", "十一点")
        self.msg("E01", "确认")
        before = self.app.state()
        case, = before["cases"]
        offer, = before["offers"]
        self.assertEqual(offer["employee"], "E02")
        self.assertEqual([(s["start"], s["end"]) for s in before["roster"] if s["employee"] == "E01"],
                         [(START, "2026-11-28T09:00")])
        self.online()
        with patch.object(language, "request_json", return_value=language.result(language.WITHDRAW)) as provider:
            self.msg("E01", "事情处理好了，我能回来")
        self.assertEqual(provider.call_args.args[2]["effective_leave"],
                         dict(start="2026-11-28T09:00", end=END, status="邀约中",
                              offer_status="待回复", offer_name="许宁"))
        self.assertIn("你是想恢复", self.app.state()["messages"][-1]["text"])
        self.assertEqual(self.app.state()["offers"], before["offers"])
        self.msg("E01", "我现在可以上班了")
        after = self.app.state()
        self.assertEqual(after["cases"][0]["status"], "已恢复原班")
        self.assertEqual(after["offers"][0]["status"], "已取消")
        self.assertEqual(after["offers"][0]["closed_at"], CLOCK)
        self.assertEqual(after["approvals"], [])
        self.assertEqual([(s["id"], s["start"], s["end"]) for s in after["roster"] if s["employee"] == "E01"],
                         [(case["shift"], START, END)])
        self.assertIn("09:00–11:00 的请假，这段班仍由你上", after["messages"][-2]["text"])
        self.assertIn("@许宁", after["messages"][-1]["text"])
        self.assertIn("补班邀约已取消", after["messages"][-1]["text"])
        restored = next(e["data"] for e in after["audit"] if e["kind"] == "恢复原班")
        self.assertEqual((restored["cost"]["before"], restored["cost"]["after"], restored["cost"]["pay"]),
                         (1800, 1920, 7200))
        self.msg("E02", "接受整班", action="接受邀约", target=offer["id"])
        self.assertIn("这条补班邀约已取消", self.app.state()["messages"][-1]["text"])
        self.app.advance_clock({"at": "2026-11-28T00:20"})
        self.assertEqual(self.app.state()["offers"], after["offers"])
        self.app.apply(dict(mode="offline"))
        self.msg("E01", "今天早班请假")
        self.msg("E01", "确认")
        self.msg("E01", "我不用请假了可以上班")
        self.assertEqual([c["status"] for c in self.app.state()["cases"]], ["已恢复原班", "已恢复原班"])

    def test_timed_return_shrinks_own_vacancy_and_checks_the_invitees_reply(self):
        self.msg("E01", "7-9点请假")
        self.msg("E01", "明天")
        self.msg("E01", "确认")
        original = self.app.state()
        old_offer, = original["offers"]
        self.online()
        with patch.object(language, "model_call", return_value=language.result(language.VOLUNTEER)) as model:
            self.msg("E01", "我7-8点可以补班")
            revised = self.app.state()
            new_case, old_case = revised["cases"]
            new_offer, cancelled_offer = revised["offers"]
            self.assertEqual(old_case["status"], "已调整请假时段")
            self.assertEqual((cancelled_offer["id"], cancelled_offer["status"]), (old_offer["id"], "已取消"))
            self.assertEqual((new_case["requested_start"], new_case["requested_end"]),
                             ("2026-11-28T08:00", "2026-11-28T09:00"))
            self.assertEqual((new_offer["employee"], new_offer["status"], new_offer["expires_at"]),
                             ("E02", "待回复", "2026-11-28T00:00:00+08:00"))
            self.assertEqual(new_case["original"]["pay"], 3600)
            self.assertEqual([(s["start"][11:], s["end"][11:]) for s in revised["roster"] if s["employee"] == "E01"],
                             [("07:00", "08:00"), ("09:00", "11:00")])
            self.assertEqual(revised["volunteers"], [])

            self.msg("E02", "我7-8点可以补班")
            unchanged = self.app.state()
            self.assertIn("当前邀约为", unchanged["messages"][-1]["text"])
            self.assertIn("08:00–09:00", unchanged["messages"][-1]["text"])
            self.assertEqual(unchanged["offers"], revised["offers"])
            self.msg("E02", "接受该时段邀约", action="接受邀约", target=old_offer["id"])
            self.assertEqual(cancelled_offer["reason"], "原员工已恢复部分原班")
            self.assertIn("待补时段已调整", self.app.state()["messages"][-1]["text"])
            self.msg("E02", "我8-9点可以补班")
        model.assert_not_called()
        after = self.app.state("current")
        order = after["cases"][0]["order"]
        self.assertEqual((order["new_name"], order["original"]["pay"], order["delta"]), ("许宁", 3600, -400))
        self.assertEqual((after["week"]["totals"]["E01"], after["week"]["totals"]["E02"]), (31 * 60, 29 * 60))

    def test_return_in_middle_preserves_both_remaining_vacancies(self):
        self.msg("E01", "明天七点到十点请假")
        self.msg("E01", "确认")
        self.msg("E01", "我八点到九点可以上班")
        state = self.app.state()
        windows = [(c["requested_start"][11:], c["requested_end"][11:])
                   for c in state["cases"] if c["status"] == "邀约中"]
        self.assertCountEqual(windows, [("07:00", "08:00"), ("09:00", "10:00")])
        offers = [offer for offer in state["offers"] if offer["status"] == "待回复"]
        for offer in offers:
            self.msg(offer["employee"], "接受该时段邀约", action="接受邀约", target=offer["id"])
        self.assertEqual(sum(c["status"] == "已补位" for c in self.app.state()["cases"]), 2)

    def test_employee_return_preserves_accepted_handoff(self):
        self.start()
        self.msg("E02", "同意")
        before = self.app.state()
        self.msg("E01", "我现在可以上班了")
        after = self.app.state()
        self.assertIn("许宁已确认补班", after["messages"][-1]["text"])
        for key in ("cases", "roster", "offers"):
            self.assertEqual(after[key], before[key])

    def test_employee_return_checks_latest_weekly_cap(self):
        before = self.start()
        self.app.change_rules(dict(sender_id="manager", threshold=1800, cap=1800, multiplier="1.5", version=1))
        self.msg("E01", "我现在可以上班了")
        after = self.app.state()
        self.assertIn("恢复后周工时为 32 小时，超过 30 小时的上限", after["messages"][-1]["text"])
        for key in ("cases", "roster", "offers"):
            self.assertEqual(after[key], before[key])

    def test_cancelled_offer_cannot_be_accepted_by_inflight_model_response(self):
        self.start()
        self.online()
        begun, release = threading.Event(), threading.Event()

        def slow(*args):
            begun.set()
            release.wait(4)
            return language.result("接受邀约")

        with patch.object(language, "model_call", side_effect=slow), ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.msg, "E02", "我同意")
            try:
                self.assertTrue(begun.wait(3))
                self.msg("E01", "我现在可以上班了")
            finally:
                release.set()
            future.result()
        after = self.app.state()
        self.assertEqual(after["cases"][0]["status"], "已恢复原班")
        self.assertEqual(after["offers"][0]["status"], "已取消")
        self.assertNotIn("E02", {shift["employee"] for shift in after["roster"]})
        self.assertIn("这条补班邀约已取消", after["messages"][-1]["text"])

    def test_initial_roster_explanation_gives_staffing_basis(self):
        self.msg("E02", "为什么这样排班？")
        message = self.app.state()["messages"][-1]["text"]
        for part in ("基础班表", "1 名持证资深咖啡师", "2 名兼职", "陈晨", "周禾", "林晓", "未记录"):
            self.assertIn(part, message)

    def test_online_other_intent_stays_silent_and_greetings_bypass_model(self):
        self.start()
        self.online()
        original = self.app.state()
        with patch.object(language, "model_call", return_value=language.result("其他")) as model:
            self.assertEqual(self.msg("E02", "多谢大家！")["status"], "已忽略")
            self.assertEqual(self.msg("E02", "可以推荐一本小说吗？")["status"], "已忽略")
        self.assertEqual(model.call_count, 2)
        with patch.object(language, "model_call") as model:
            self.assertEqual(self.msg("E02", "谢谢大家！")["status"], "已忽略")
        model.assert_not_called()
        after = self.app.state()
        self.assertEqual(len(after["messages"]), len(original["messages"]) + 3)
        self.assertEqual(after["offers"], original["offers"])

    def test_timeout_retry_and_schema(self):
        self.start()
        self.online()
        mid=uid()
        with patch.object(language,"model_call",side_effect=ValueError("模型服务超时或连接失败")):
            self.app.message(dict(message_id=mid,sender_id="E02",chat_id=CHAT,text="同意"))
        self.assertEqual(self.app.state()["messages"][-1]["status"],"待重试")
        self.app.apply(dict(mode="offline"))
        self.app.message(dict(message_id=mid),retry=True)
        s=self.app.state()
        self.assertEqual(s["cases"][0]["order"]["delta"],-1600)
        self.assertEqual([c["source"] for c in s["calls"] if c["message"]==mid],["离线指令","真实模型"])
        with self.assertRaises(ValueError):
            language.validate(dict(intent="接受邀约",time_text=None,reason_text=None,amount=0),"同意")
        with self.assertRaises(ValueError):
            language.validate(language.result("确认请假",reason="伪造理由"),"同意")

    def test_delayed_response_after_switch(self):
        s=self.start()
        self.online()
        begun, release=threading.Event(),threading.Event()
        def slow(*args):
            begun.set()
            release.wait(4)
            return language.result("接受邀约")
        with patch.object(language,"model_call",side_effect=slow),ThreadPoolExecutor(1) as pool:
            future=pool.submit(self.msg,"E02","我同意")
            self.assertTrue(begun.wait(3))
            self.app.apply(dict(mode="offline"))
            self.msg("E02","接受整班",action="接受邀约",target=s["offers"][0]["id"])
            release.set()
            future.result()
        s=self.app.state()
        self.assertEqual(s["calls"][0]["result"],"旧响应已忽略")
        self.assertEqual(sum(e["kind"]=="提交排班变更单" for e in s["audit"]),1)

    def test_local_http_model_protocol(self):
        captured=[]
        class MockModel(BaseHTTPRequestHandler):
            def log_message(self,*_):
                pass
            def do_POST(self):
                request=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                context=json.loads(request["messages"][-1]["content"])
                captured.append((self.path,context))
                body=context["text"]
                intent=("申请请假" if body in (language.SAMPLE,"烧还没退，明儿开店那班撑不住") else
                        "确认请假" if context["pending_leave"] else "接受邀约")
                response={"choices":[{"message":{"content":json.dumps(language.result(intent))}}]}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())
        with ThreadingHTTPServer(("127.0.0.1",0),MockModel) as http:
            thread=threading.Thread(target=http.serve_forever,daemon=True)
            thread.start()
            try:
                response=self.app.settings.test(dict(base=f"http://127.0.0.1:{http.server_port}/v1",model="demo",key="temp-secret"))
                self.assertEqual(self.app.state()["cases"],[])
                self.app.apply(dict(mode="online",ticket=response["ticket"]))
                self.msg("E01","烧还没退，明儿开店那班撑不住")
                self.msg("E01","确认")
                self.msg("E02","九点以后才行")
                self.assertEqual(self.app.state()["offers"][0]["status"],"待回复")
                self.msg("E02","七点到十一点我都能顶")
                s=self.app.state()
                self.assertEqual(s["cases"][0]["order"]["delta"],-1600)
                self.assertEqual(len(s["calls"]),4)
                self.assertNotIn("temp-secret",json.dumps(s))
                self.assertEqual({path for path,_ in captured},{"/v1/chat/completions"})
                self.assertEqual(set(captured[-1][1]),
                                 {"text","demo_clock","period","pending_leave","leave_draft","leave_followup",
                                  "effective_leave","multiple_effective_leaves","pending_offer","volunteer_windows"})
            finally:
                http.shutdown()
                thread.join()

    def test_http_entry(self):
        with server(self.app,0) as http:
            threading.Thread(target=http.serve_forever,daemon=True).start()
            root=f"http://127.0.0.1:{http.server_port}"
            try:
                for path in ("/","/app.js","/style.css","/api/state"):
                    with urlopen(root+path) as r:
                        self.assertEqual(r.status,200)
                with urlopen(root+"/api/state?week=2026-11-28") as r:
                    self.assertEqual(json.load(r)["week"]["days"][0]["date"], "2026-11-23")
                for query in ("2026-11-31", "", "current&week=2026-11-28"):
                    with self.assertRaises(HTTPError) as err:
                        urlopen(root+"/api/state?week="+query)
                    self.assertEqual(err.exception.code,400)
                req=Request(root+"/api/message",json.dumps(dict(message_id=uid(),sender_id="E01",chat_id=CHAT,text="明早请假")).encode(),headers={"Content-Type":"application/json"})
                with urlopen(req) as r:
                    self.assertEqual(json.load(r)["status"],"已解析")
                req.add_header("Origin","https://other.invalid")
                with self.assertRaises(HTTPError) as err:
                    urlopen(req)
                self.assertEqual(err.exception.code,403)
            finally:
                http.shutdown()


if __name__=="__main__":
    unittest.main()
