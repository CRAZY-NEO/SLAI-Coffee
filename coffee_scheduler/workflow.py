import json
from rules import evaluate, hours, minutes, money, quote, rule, weekly
from store import END, LABEL, START, dump, log, rows, say, uid


def one(db, sql, args=()):
    result = db.execute(sql, args).fetchone()
    return dict(result) if result else None


def binding(db, sender):
    def ids(sql):
        return [r[0] for r in db.execute(sql, (sender,))]
    return dict(shifts=ids("SELECT id FROM shifts WHERE employee=? AND status='在岗' AND start='" + START + "' AND end='" + END + "' ORDER BY id"),
                leaves=ids("SELECT id FROM cases WHERE employee=? AND status='待本人确认' ORDER BY id"),
                offers=ids("SELECT id FROM offers WHERE employee=? AND status='待回复' ORDER BY id"))


def roster(db):
    return rows(db, """SELECT s.*,e.name FROM shifts s JOIN employees e ON s.employee=e.id
                       WHERE s.start<=? AND s.end>=? AND s.store='上海梧桐店' AND s.status='在岗' ORDER BY s.role,s.employee""", (START, END))


def coverage(db):
    team = roster(db)
    return [dict(**d, filled=len({s["employee"] for s in team if s["role"] == d["role"]}))
            for d in rows(db, "SELECT * FROM demand ORDER BY role")]


def shift_of(db, case):
    return one(db, "SELECT * FROM shifts WHERE id=?", (case["shift"],))


def name(db, eid):
    return db.execute("SELECT name FROM employees WHERE id=?", (eid,)).fetchone()[0]


def assess(db, case, mid, offer=None):
    policy = rule(db)
    ranking = evaluate(db, shift_of(db, case), case["id"], offer)
    log(db, case["id"], mid, "提交前复核" if offer else "候选筛选",
        dict(rule=policy["version"], ranking=ranking, offer=offer))
    return ranking


def invite(db, case, mid):
    ranked = assess(db, case, mid)
    cid = case["id"]
    first = next((r for r in ranked if not r["reasons"]), None)
    if first:
        oid = uid()
        db.execute("INSERT INTO offers VALUES(?,?,?,'待回复','')", (oid, cid, first["id"]))
        db.execute("UPDATE cases SET status='邀约中' WHERE id=?", (cid,))
        log(db, cid, mid, "发出邀约", dict(offer=oid, employee=first["id"], rule=rule(db)["version"]))
        say(db, f"@{first['name']} 可以接 {LABEL} 的{case['role']}整班吗？请回复接受或拒绝。")
    else:
        db.execute("INSERT INTO approvals VALUES(?,?,'待审批')", (uid(), cid))
        db.execute("UPDATE cases SET status='待店长审批' WHERE id=?", (cid,))
        log(db, cid, mid, "申请跨店借调", dict(period=LABEL, role=case["role"], rule=rule(db)["version"]))
        say(db, f"本店暂无合格候选。{LABEL} 缺 1 名{case['role']}，已提交跨店借调申请。")


def start_leave(db, sender, mid, bind, reason):
    if bind["leaves"]:
        say(db, f"@{name(db, sender)} 请确认是否请假 {LABEL} 整班。")
        return
    if len(bind["shifts"]) != 1:
        say(db, "该身份没有唯一匹配的周六早班，请核对工作台的有效班表和发言人。")
        return
    shift = one(db, "SELECT * FROM shifts WHERE id=?", (bind["shifts"][0],))
    cid = uid()
    db.execute("INSERT INTO cases(id,shift,employee,role,status,reason) VALUES(?,?,?,?,'待本人确认',?)",
               (cid, shift["id"], sender, shift["role"], reason))
    log(db, cid, mid, "申请请假", dict(shift=shift["id"], reason=reason))
    say(db, f"@{name(db, sender)} 确认请假 {LABEL} 的{shift['role']}整班吗？")


def confirm_leave(db, case, mid):
    shift = shift_of(db, case)
    if shift["status"] != "在岗":
        say(db, "原班次状态已变更，请重新核对班表。")
        return
    staff = one(db, "SELECT * FROM employees WHERE id=?", (case["employee"],))
    current = weekly(db, staff["id"], shift["start"])
    if current is None or staff["rate"] is None:
        say(db, "原班员工的工时或时薪待核实，请核对档案。")
        return
    added = minutes(shift["start"], shift["end"])
    policy = rule(db)
    original = quote(current - added, added, staff["rate"], policy)
    db.execute("UPDATE cases SET before_json=?,original_json=?,rule=? WHERE id=?",
               (dump(roster(db)), dump(original), policy["version"], case["id"]))
    db.execute("UPDATE shifts SET status='请假',version=version+1 WHERE id=?", (shift["id"],))
    log(db, case["id"], mid, "请假生效", dict(employee=staff["id"], before=current, after=current-added, rule=policy["version"]))
    if any(d["role"] == shift["role"] and d["filled"] < d["needed"] for d in coverage(db)):
        invite(db, case, mid)
    else:
        db.execute("UPDATE cases SET status='无需补位' WHERE id=?", (case["id"],))
        say(db, "请假已登记，本班在岗人数仍满足最低配置。")


def reply(db, oid, sender, mid, accept, reason):
    offer = one(db, "SELECT * FROM offers WHERE id=? AND employee=? AND status='待回复'", (oid, sender))
    if not offer:
        say(db, "没有与本人匹配的有效邀约。")
        return
    case = one(db, "SELECT * FROM cases WHERE id=?", (offer["case_id"],))
    cid = case["id"]
    if not accept:
        db.execute("UPDATE offers SET status='已拒绝',reason=? WHERE id=?", (reason, oid))
        log(db, cid, mid, "拒绝邀约", dict(employee=sender, offer=oid, reason=reason))
        invite(db, case, mid)
        return
    result = next(r for r in assess(db, case, mid, oid) if r["id"] == sender)
    if result["reasons"]:
        why = "、".join(result["reasons"])
        db.execute("UPDATE offers SET status='复核拦截',reason=? WHERE id=?", (why, oid))
        say(db, f"@{name(db, sender)} 复核未通过：{why}。")
        invite(db, case, mid)
        return
    shift = shift_of(db, case)
    slot = next(d for d in coverage(db) if d["role"] == case["role"])
    if slot["filled"] >= slot["needed"]:
        db.execute("UPDATE offers SET status='缺口已消除' WHERE id=?", (oid,))
        db.execute("UPDATE cases SET status='无需补位' WHERE id=?", (cid,))
        log(db, cid, mid, "缺口已消除", slot)
        say(db, "最新班表已满足该岗位配置，邀约已关闭。")
        return
    new_id = uid()
    db.execute("INSERT INTO shifts VALUES(?,?,?,?,?,?,'在岗',?)",
               (new_id, shift["store"], sender, shift["role"], shift["start"], shift["end"], shift["version"]+1))
    db.execute("UPDATE offers SET status='已接受' WHERE id=?", (oid,))
    original = json.loads(case["original_json"])
    policy = rule(db)
    delta = result["pay"] - original["pay"]
    before_roster = json.loads(case["before_json"])
    old_shift = next(s for s in before_roster if s["id"] == shift["id"])
    order = dict(case_id=cid, time=LABEL, old_shift=old_shift, new_shift=new_id, old_name=name(db, case["employee"]),
                 new_name=result["name"], role=case["role"], original=original, replacement=result, delta=delta,
                 before=before_roster, after=roster(db), coverage=coverage(db),
                 original_rule=case["rule"], rule=policy, message=mid, offer=oid, status="已补位",
                 audit=[dict(kind=r["kind"], message=r["message"], data=json.loads(r["data"])) for r in
                        rows(db, "SELECT * FROM audit WHERE case_id=? ORDER BY seq", (cid,))])
    db.execute("UPDATE cases SET status='已补位',order_json=? WHERE id=?", (dump(order), cid))
    log(db, cid, mid, "提交排班变更单", dict(shift=new_id, offer=oid, rule=policy["version"], pay=result["pay"], delta=delta))
    diff = ("节省 " if delta < 0 else "增加 ") + money(abs(delta)) + " 元" if delta else "持平"
    say(db, f"已由{result['name']}接班，周工时为{hours(result['after'])}。补班工资 {money(result['pay'])} 元，相对原班{diff}。")


def act(db, msg, parsed, target=None):
    mid, sender, body = msg["id"], msg["sender"], msg["text"]
    intent, reason = parsed["intent"], parsed["reason_text"] or body
    bind = json.loads(msg["binding"])
    live = binding(db, sender)
    if intent == "询问班表":
        say(db, LABEL + "：" + "，".join(s["name"] + "（" + s["role"] + "）" for s in roster(db)) + "。")
    elif intent == "申请请假" and sender != "manager" and bind["shifts"] == live["shifts"] and bind["leaves"] == live["leaves"]:
        start_leave(db, sender, mid, live, reason)
    elif intent == "确认请假" and len(bind["leaves"]) == 1 and bind["leaves"] == live["leaves"] and target in (None, live["leaves"][0]):
        confirm_leave(db, one(db, "SELECT * FROM cases WHERE id=?", (live["leaves"][0],)), mid)
    elif intent in ("接受邀约", "拒绝邀约") and len(bind["offers"]) == 1 and bind["offers"] == live["offers"] and target in (None, live["offers"][0]):
        reply(db, live["offers"][0], sender, mid, intent == "接受邀约", reason)
    elif intent == "待澄清":
        say(db, f"请核对时段。本次可处理 {LABEL} 整班。若只覆盖部分时段，请保留原安排；确认整班可使用对应快捷按钮。")
    elif intent == "其他":
        say(db, "可以查询班表，或说明请假日期与时段。有待办时可直接回复邀约。")
    else:
        log(db, None, mid, "身份或待办不匹配", dict(sender=sender, intent=intent, target=target))
        say(db, "该发言身份没有匹配的有效待办，或原待办已变化。请查看当前邀约与班表。")
