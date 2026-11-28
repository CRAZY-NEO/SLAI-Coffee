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
from rules import evaluate, quote
from service import Agent
from store import CHAT, CLOCK, END, LEAD, START, WEEK, connect, uid


class Scheduling(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        self.app = Agent(self.path)

    def msg(self, sender, body, **extra):
        return self.app.message(dict(message_id=uid(), sender_id=sender, chat_id=CHAT, text=body, **extra))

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
                self.assertEqual(set(captured[-1][1]),{"text","demo_clock","period","pending_leave","pending_offer"})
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
