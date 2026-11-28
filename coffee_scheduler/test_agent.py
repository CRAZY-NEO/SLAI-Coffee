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
from store import CHAT, END, LEAD, START, WEEK, connect, uid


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
        for body in ("我想请假","下周六早班请假","周六请假半班","12月5日周六请假","明天09:00-11:00请假"):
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

    def online(self):
        self.app.settings.active=language.Config("http://localhost:1/v1","mock","temporary-secret")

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
