import json
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

import parser as language
from explanations import facts_for, local_explanation
from rules import can_fill_role, rule, weekly
from schedule import coverage, current_window, label, roster, week_schedule
from store import CHAT, LEAD, MANAGER_CHAT, PART, TZ, connect, demo_time, dump, initialize, log, reset, rows, say, uid
from workflow import act, binding, one, process_expired_offers, time_intent


def field(data, key, limit):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"字段 {key} 为空或过长")
    return value.strip()


class Agent:
    def __init__(self, path):
        self.path = path
        initialize(path)
        with connect(path, True) as db:
            process_expired_offers(db, demo_time(db))
        self.settings = language.Settings()

    def state(self, week=None):
        with self.settings.lock, connect(self.path) as db:
            clock = demo_time(db)
            window = current_window(db)
            display = {**window, "start": max(window["start"], clock[:16])} if window else None
            policy = rule(db)
            people = rows(db, "SELECT * FROM employees ORDER BY id")
            for person in people:
                person["minutes"] = weekly(db, person["id"], window["start"] if window else clock[:16])
                person["cover_roles"] = [role for role in (LEAD, PART) if can_fill_role(person, role, policy)]
            cases = rows(db, """SELECT c.*,s.start AS shift_start,s.end AS shift_end
                                FROM cases c JOIN shifts s ON s.id=c.shift ORDER BY c.rowid DESC""")
            for case in cases:
                for key in ("order_json", "before_json", "original_json"):
                    case[key.removesuffix("_json")] = json.loads(case.pop(key) or "null")
                case["period"] = label(case["requested_start"] or case["shift_start"],
                                       case["requested_end"] or case["shift_end"])
            audits = rows(db, "SELECT * FROM audit ORDER BY seq DESC")
            for event in audits:
                event["data"] = json.loads(event["data"])
            result = dict(people=people, roster=roster(db, display), coverage=coverage(db, display), cases=cases,
                        offers=rows(db, "SELECT * FROM offers ORDER BY rowid DESC"),
                        volunteers=rows(db, "SELECT * FROM volunteers ORDER BY rowid"),
                        approvals=rows(db, "SELECT * FROM approvals ORDER BY rowid DESC"),
                        messages=rows(db, "SELECT id,chat,sender,sent,text,status,source,model FROM messages ORDER BY rowid"),
                        calls=rows(db, "SELECT * FROM calls ORDER BY seq DESC"), audit=audits,
                        rules=policy, settings=self.settings.public(), clock=clock,
                        period=label(window["start"], window["end"]) if window else "后续暂无演示班次",
                        shift_start=window["start"] if window else None,
                        shift_current=bool(window and window["current"]),
                        before_opening=(datetime.fromisoformat(window["start"])
                                        - timedelta(minutes=15)).isoformat(timespec="minutes") if window else None)
            if week is not None:
                result["week"] = week_schedule(db, week, clock, [person["id"] for person in people])
            return result

    def advance_clock(self, data):
        if set(data) not in ({"minutes"}, {"at"}):
            raise ValueError("请选择推进分钟数或指定模拟时间。")
        with connect(self.path, True) as db:
            before = demo_time(db)
            current = datetime.fromisoformat(before)
            if "minutes" in data:
                minutes = data["minutes"]
                if type(minutes) is not int or not 1 <= minutes <= 10080:
                    raise ValueError("推进分钟数须为 1 至 10080 的整数。")
                try:
                    target = current + timedelta(minutes=minutes)
                except OverflowError:
                    raise ValueError("模拟时间超出可用范围。") from None
            else:
                value = field(data, "at", 16)
                try:
                    local = datetime.fromisoformat(value)
                    if local.isoformat(timespec="minutes") != value:
                        raise ValueError
                except ValueError:
                    raise ValueError("请选择有效的上海本地日期与时间。") from None
                target = local.replace(tzinfo=TZ)
            if target <= current:
                raise ValueError("请选择晚于当前时钟的时间。")
            after = target.isoformat(timespec="seconds")
            process_expired_offers(db, after)
            log(db, None, uid(), "推进演示时钟", {"before": before, "after": after})
        return {"clock": after}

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
                chat = old["chat"]
                bind.setdefault("clock", demo_time(db))
                intent = None
            else:
                sender, body = field(data, "sender_id", 50), field(data, "text", 2000)
                chat = data.get("chat_id")
                if chat not in (CHAT, MANAGER_CHAT):
                    raise ValueError("未知模拟会话")
                if (chat == MANAGER_CHAT) != (sender == "manager"):
                    raise ValueError("请使用与发言身份对应的会话")
                if old:
                    if old["text"] != body or old["sender"] != sender or old["chat"] != chat:
                        raise ValueError("该消息编号已被使用")
                    return {"status": old["status"]}
                if sender != "manager" and not one(db, "SELECT id FROM employees WHERE id=?", (sender,)):
                    raise ValueError("未知发言人")
                for c in (cfg, self.settings.tested):
                    if c and c.key in body:
                        raise ValueError("消息含已配置的凭据，请移除后重发")
                sent = demo_time(db)
                bind = {**binding(db, sender), "clock": sent}
                if chat == MANAGER_CHAT:
                    bind["approvals"] = [a["id"] for a in rows(db, "SELECT id FROM approvals WHERE status='待审批'")]
                intent = data.get("action")
                if intent is not None:
                    if intent == "主动顶班":
                        intent = language.VOLUNTEER
                    if intent not in ("申请请假", "确认请假", "接受邀约", "拒绝邀约", "询问班表", language.VOLUNTEER):
                        raise ValueError("未知快捷操作")
                    if intent in ("接受邀约", "拒绝邀约", "确认请假", language.VOLUNTEER):
                        target = field(data, "target", 100)
                db.execute("INSERT INTO messages(id,chat,sender,sent,text,binding) VALUES(?,?,?,?,?,?)",
                           (mid, chat, sender, sent, body, dump(bind)))
            attempt = uid()
            names = [employee["name"] for employee in rows(db, "SELECT name FROM employees")]
            social = not intent and language.is_social_message(body)
            context_intent = None
            if not intent and not social:
                if chat == MANAGER_CHAT:
                    context_intent = {
                        "批准借调": "批准借调", "批准跨店借调": "批准借调",
                        "驳回借调": "驳回借调", "驳回": "驳回借调",
                    }.get(body.rstrip("。！!"))
                else:
                    context_intent = (language.timed_availability_intent(body, bind)
                                      or language.withdrawal_intent(body, bind)
                                      or language.volunteer_intent(body, bind))
                if not context_intent and language.is_date_reply(body, bind):
                    context_intent = "申请请假"
                elif not context_intent and bind.get("question_kind") == "end" and language.end_time_reply(body):
                    context_intent = "申请请假"
                elif not context_intent and (times := language.time_fragment(body)):
                    context_intent = time_intent(db, sender, body, times, bind)
            if intent:
                source = "快捷按钮"
            elif social:
                source = "本地过滤"
            elif context_intent:
                source = "本地规则"
            else:
                source = "真实模型" if cfg else "离线指令"
            model = cfg.model if source == "真实模型" else ""
            db.execute("UPDATE messages SET attempt=?,status='处理中',source=?,model=? WHERE id=?",
                       (attempt, source, model, mid))
        t = time.monotonic()
        parsed, error = None, None
        explanation = None
        outcome = "成功"
        try:
            if intent:
                parsed = language.result(intent)
            elif social:
                parsed = language.result("其他")
            elif context_intent:
                parsed = language.result(context_intent)
                if context_intent == language.VOLUNTEER:
                    parsed = language.guard(parsed, body, names)
            elif language.wants_explanation(body, names):
                parsed = language.result(language.EXPLAIN)
            else:
                parsed = language.model_call(cfg, body, bind) if cfg else language.offline(body, bind, names)
                if parsed["intent"] == language.WITHDRAW:
                    effective = bind.get("effective_leave")
                    if bind.get("leave_draft") or (effective and effective["offer_status"] == "待回复"):
                        parsed = language.result(language.WITHDRAW_PROMPT)
                    elif not (bind.get("effective_leave") or bind.get("multiple_effective_leaves")):
                        parsed = language.result("其他")
                if cfg and parsed["intent"] in ("待澄清", "其他"):
                    literal = language.offline(body, bind, names)
                    if literal["intent"] == "申请请假":
                        parsed = literal
                parsed = language.guard(parsed, body, names)
            if parsed["intent"] == language.EXPLAIN:
                with connect(self.path) as db:
                    facts = facts_for(db, body, sender)
                explanation = local_explanation(facts, body)
                if cfg:
                    try:
                        explanation = language.explain(cfg, body, facts)
                        outcome = "已根据排班记录生成解释"
                    except ValueError as ex:
                        outcome = f"已使用本地排班记录解释（{ex}）"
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
            elif parsed["intent"] == "其他":
                status, outcome = "已忽略", "非排班消息，未回复"
            else:
                if chat == MANAGER_CHAT and parsed["intent"] in ("批准借调", "驳回借调"):
                    approvals = bind.get("approvals", [])
                    if len(approvals) == 1:
                        self._review(db, approvals[0], parsed["intent"] == "批准借调", mid)
                    else:
                        say(db, "请点击对应缺口的借调审批按钮，当前没有唯一的待审批事项。", MANAGER_CHAT)
                elif chat == MANAGER_CHAT and parsed["intent"] not in ("询问班表", language.EXPLAIN):
                    say(db, "可查询班表、询问排班原因，或处理待审批的跨店借调。", MANAGER_CHAT)
                elif explanation is None:
                    act(db, msg, parsed, target)
                else:
                    say(db, explanation, chat)
                status = "已解析"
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
            return self._review(db, field(data, "id", 100), data["approve"])

    def _review(self, db, approval_id, approve, mid=None):
        a = one(db, "SELECT * FROM approvals WHERE id=?", (approval_id,))
        if not a or a["status"] != "待审批":
            return {"status": "审批已处理或不存在"}
        if mid is None:
            mid = uid()
            db.execute("INSERT INTO messages(id,chat,sender,sent,text,status) VALUES(?,?,?,?,?,'已解析')",
                       (mid, MANAGER_CHAT, "manager", demo_time(db), "批准借调" if approve else "驳回借调"))
        status = "借调已批准，待落实" if approve else "借调未批准，仍待补"
        db.execute("UPDATE approvals SET status=? WHERE id=?", (status, a["id"]))
        db.execute("UPDATE cases SET status=? WHERE id=?", (status, a["case_id"]))
        log(db, a["case_id"], mid, "店长审批", dict(status=status, rule=rule(db)["version"]))
        say(db, status + "。当前岗位仍有缺口。", MANAGER_CHAT)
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
        if "senior_covers_part" in data and type(data["senior_covers_part"]) is not bool:
            raise ValueError("请选择是否允许持证资深代兼职")
        with connect(self.path, True) as db:
            current = rule(db)
            if current["version"] != data.get("version"):
                raise ValueError("规则已更新，请刷新后重试")
            v = current["version"] + 1
            senior_covers_part = data.get("senior_covers_part", current["senior_covers_part"])
            db.execute("""INSERT INTO rules(version,threshold,cap,multiplier,senior_covers_part)
                          VALUES(?,?,?,?,?)""", (v, threshold, cap, str(multiplier), senior_covers_part))
            log(db, None, uid(), "规则更新", rule(db))
        return {"version": v}

    def restart_demo(self):
        with self.settings.lock, connect(self.path, True) as db:
            reset(db)
            self.settings.epoch = uid()
        return {"status": "已重置"}
