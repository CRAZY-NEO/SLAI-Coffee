import json
import time
from decimal import Decimal, InvalidOperation

import parser as language
from rules import rule, weekly
from store import CHAT, CLOCK, LABEL, START, connect, dump, initialize, log, now, reset, rows, say, uid
from workflow import act, binding, coverage, one, roster


def field(data, key, limit):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"字段 {key} 为空或过长")
    return value.strip()


class Agent:
    def __init__(self, path):
        self.path = path
        initialize(path)
        self.settings = language.Settings()

    def state(self):
        with self.settings.lock, connect(self.path) as db:
            people = rows(db, "SELECT * FROM employees ORDER BY id")
            for person in people:
                person["minutes"] = weekly(db, person["id"], START)
            cases = rows(db, "SELECT * FROM cases ORDER BY rowid DESC")
            for case in cases:
                for key in ("order_json", "before_json", "original_json"):
                    case[key.removesuffix("_json")] = json.loads(case.pop(key) or "null")
            audits = rows(db, "SELECT * FROM audit ORDER BY seq DESC")
            for event in audits:
                event["data"] = json.loads(event["data"])
            return dict(people=people, roster=roster(db), coverage=coverage(db), cases=cases,
                        offers=rows(db, "SELECT * FROM offers ORDER BY rowid DESC"),
                        approvals=rows(db, "SELECT * FROM approvals ORDER BY rowid DESC"),
                        messages=rows(db, "SELECT id,sender,sent,text,status,source,model FROM messages ORDER BY rowid"),
                        calls=rows(db, "SELECT * FROM calls ORDER BY seq DESC"), audit=audits,
                        rules=rule(db), settings=self.settings.public(), clock=CLOCK, period=LABEL)

    def message(self, data, retry=False):
        mid = field(data, "message_id", 100)
        target = None
        with self.settings.lock, connect(self.path, True) as db:
            cfg, epoch = self.settings.active, self.settings.epoch
            old = one(db, "SELECT * FROM messages WHERE id=?", (mid,))
            if retry:
                if not old or old["status"] != "待重试":
                    return {"status": old["status"] if old else "消息不存在"}
                body, sender, bind = old["text"], old["sender"], json.loads(old["binding"])
                intent = None
            else:
                sender, body = field(data, "sender_id", 50), field(data, "text", 2000)
                if data.get("chat_id") != CHAT:
                    raise ValueError("未知模拟会话")
                if old:
                    if old["text"] != body or old["sender"] != sender:
                        raise ValueError("该消息编号已被使用")
                    return {"status": old["status"]}
                if sender != "manager" and not one(db, "SELECT id FROM employees WHERE id=?", (sender,)):
                    raise ValueError("未知发言人")
                for c in (cfg, self.settings.tested):
                    if c and c.key in body:
                        raise ValueError("消息含已配置的凭据，请移除后重发")
                bind = binding(db, sender)
                intent = data.get("action")
                if intent is not None:
                    if intent not in ("申请请假", "确认请假", "接受邀约", "拒绝邀约", "询问班表"):
                        raise ValueError("未知快捷操作")
                    if intent in ("接受邀约", "拒绝邀约", "确认请假"):
                        target = field(data, "target", 100)
                db.execute("INSERT INTO messages(id,chat,sender,sent,text,binding) VALUES(?,?,?,?,?,?)",
                           (mid, CHAT, sender, data.get("sent_at") or now(), body, dump(bind)))
            attempt = uid()
            source = "快捷按钮" if intent else "真实模型" if cfg else "离线指令"
            model = cfg.model if cfg and not intent else ""
            db.execute("UPDATE messages SET attempt=?,status='处理中',source=?,model=? WHERE id=?",
                       (attempt, source, model, mid))
        t = time.monotonic()
        parsed, error = None, None
        try:
            if intent:
                parsed = language.result(intent)
            else:
                parsed = language.model_call(cfg, body, bind) if cfg else language.offline(body, bind)
                parsed = language.guard(parsed, body)
        except ValueError as ex:
            error = str(ex)
        elapsed = round((time.monotonic() - t) * 1000)
        with self.settings.lock, connect(self.path, True) as db:
            msg = one(db, "SELECT * FROM messages WHERE id=?", (mid,))
            if not msg:
                return {"status": "样例已重置"}
            if msg["attempt"] != attempt or (not intent and epoch != self.settings.epoch):
                db.execute("INSERT INTO calls(message,source,model,ms,intent,result) VALUES(?,?,?,?,?,?)",
                           (mid, source, model, elapsed, "", "旧响应已忽略"))
                return {"status": msg["status"]}
            if error:
                status = "待重试"
                outcome = error
            else:
                act(db, msg, parsed, target)
                status, outcome = "已解析", "成功"
            db.execute("UPDATE messages SET status=? WHERE id=?", (status, mid))
            db.execute("INSERT INTO calls(message,source,model,ms,intent,result) VALUES(?,?,?,?,?,?)",
                       (mid, source, model, elapsed, parsed["intent"] if parsed else "", outcome))
            return dict(status=status, result=outcome)

    def apply(self, data):
        with self.settings.lock, connect(self.path, True) as db:
            mode = data.get("mode")
            if mode not in ("offline", "online"):
                raise ValueError("未知解析模式")
            self.settings.apply(None if mode == "offline" else field(data, "ticket", 100))
            db.execute("UPDATE messages SET status='待重试',attempt='' WHERE status='处理中' AND source!='快捷按钮'")
        return self.settings.public()

    def review(self, data):
        if data.get("sender_id") != "manager":
            raise ValueError("请切换至店长身份审批")
        if type(data.get("approve")) is not bool:
            raise ValueError("请明确选择批准或驳回")
        with connect(self.path, True) as db:
            a = one(db, "SELECT * FROM approvals WHERE id=?", (field(data, "id", 100),))
            if not a or a["status"] != "待审批":
                return {"status": "审批已处理或不存在"}
            status = "借调已批准，待落实" if data.get("approve") is True else "借调未批准，仍待补"
            db.execute("UPDATE approvals SET status=? WHERE id=?", (status, a["id"]))
            db.execute("UPDATE cases SET status=? WHERE id=?", (status, a["case_id"]))
            log(db, a["case_id"], a["id"], "店长审批", dict(status=status, rule=rule(db)["version"]))
            say(db, status + "。当前岗位仍有缺口。")
        return {"status": status}

    def change_rules(self, data):
        if data.get("sender_id") != "manager":
            raise ValueError("请切换至店长身份维护规则")
        threshold, cap = data.get("threshold"), data.get("cap")
        try:
            multiplier = Decimal(str(data.get("multiplier")))
        except InvalidOperation:
            raise ValueError("倍率无效") from None
        if (type(cap) != int or type(threshold) != int or not 0 <= threshold <= cap <= 10080 or
            not multiplier.is_finite() or not 1 <= multiplier <= 10 or multiplier.as_tuple().exponent < -3):
            raise ValueError("请核对阈值、周上限和倍率")
        with connect(self.path, True) as db:
            current = rule(db)
            if current["version"] != data.get("version"):
                raise ValueError("规则已更新，请刷新后重试")
            v = current["version"] + 1
            db.execute("INSERT INTO rules VALUES(?,?,?,?)", (v, threshold, cap, str(multiplier)))
            log(db, None, uid(), "规则更新", rule(db))
        return {"version": v}

    def restart_demo(self):
        with self.settings.lock, connect(self.path, True) as db:
            reset(db)
            self.settings.epoch = uid()
        return {"status": "已重置"}
