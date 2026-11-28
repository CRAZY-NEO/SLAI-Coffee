import json
import re

from rules import evaluate, hours, minutes, money, quote, rule, weekly
from schedule import coverage, current_window, label, roster
from store import (
    STORE, demo_time, dump, log, offer_deadline, rows, say, set_demo_time, shift_timestamp, uid,
)
from times import dates_in, periods_in, range_in, single_clock


def one(db, sql, args=()):
    result = db.execute(sql, args).fetchone()
    return dict(result) if result else None


def binding(db, sender):
    leaves = rows(db, "SELECT id FROM cases WHERE employee=? AND status='待本人确认' ORDER BY id", (sender,))
    offers = rows(db, """SELECT o.id,s.start,s.end FROM offers o JOIN cases c ON c.id=o.case_id
                         JOIN shifts s ON s.id=c.shift WHERE o.employee=? AND o.status='待回复'
                         ORDER BY o.id""", (sender,))
    question = one(db, "SELECT body FROM leave_questions WHERE employee=?", (sender,))
    window = offers[0] if len(offers) == 1 else current_window(db)
    shifts = rows(db, """SELECT id FROM shifts WHERE employee=? AND store=? AND status='在岗'
                         AND end>? ORDER BY id""", (sender, STORE, demo_time(db)[:16]))
    return dict(shifts=[s["id"] for s in shifts], leaves=[c["id"] for c in leaves],
                offers=[o["id"] for o in offers], leave_question=question["body"] if question else None,
                period=label(window["start"], window["end"]) if window else "暂无可排班次")


def shift_of(db, case):
    return one(db, "SELECT * FROM shifts WHERE id=?", (case["shift"],))


def case_window(db, case):
    shift = shift_of(db, case)
    return {"start": case["requested_start"] or shift["start"],
            "end": case["requested_end"] or shift["end"]}


def name(db, eid):
    return db.execute("SELECT name FROM employees WHERE id=?", (eid,)).fetchone()[0]


def assess(db, case, mid, offer=None):
    policy = rule(db)
    ranking = evaluate(db, shift_of(db, case), case["id"], offer)
    log(db, case["id"], mid, "提交前复核" if offer else "候选筛选",
        dict(rule=policy["version"], ranking=ranking, offer=offer))
    return ranking


def escalate(db, case, mid, reason):
    cid = case["id"]
    period = label(**case_window(db, case))
    db.execute("INSERT INTO approvals VALUES(?,?,'待审批')", (uid(), cid))
    db.execute("UPDATE cases SET status='待店长审批' WHERE id=?", (cid,))
    log(db, cid, mid, "申请跨店借调", dict(period=period, role=case["role"], reason=reason))
    say(db, f"{reason}。{period} 缺 1 名{case['role']}，已提交跨店借调申请。")


def invite(db, case, mid):
    window = case_window(db, case)
    start = window["start"]
    invited_at = demo_time(db)
    if invited_at >= shift_timestamp(start):
        escalate(db, case, mid, "已到开班时间，仍未确定接班人")
        return
    ranked = assess(db, case, mid)
    cid = case["id"]
    first = next((r for r in ranked if not r["reasons"]), None)
    if first:
        oid = uid()
        expires = offer_deadline(invited_at, start)
        db.execute("""INSERT INTO offers(id,case_id,employee,status,reason,invited_at,expires_at)
                      VALUES(?,?,?,'待回复','',?,?)""", (oid, cid, first["id"], invited_at, expires))
        db.execute("UPDATE cases SET status='邀约中' WHERE id=?", (cid,))
        log(db, cid, mid, "发出邀约", dict(offer=oid, employee=first["id"], expires_at=expires))
        say(db, f"@{first['name']} 可以接 {label(**window)} 的{case['role']}班段吗？请在 "
                f"{expires[11:16]} 前回复接受或拒绝。")
    else:
        escalate(db, case, mid, "本店暂无合格候选")


def process_expired_offers(db, through):
    while offer := one(db, """SELECT * FROM offers WHERE status='待回复' AND expires_at<=?
                              ORDER BY expires_at,rowid LIMIT 1""", (through,)):
        at = max(demo_time(db), offer["expires_at"])
        set_demo_time(db, at)
        cid = offer["case_id"]
        case = one(db, "SELECT * FROM cases WHERE id=?", (cid,))
        at_opening = at >= shift_timestamp(shift_of(db, case)["start"])
        reason = "到开班仍未收到回复" if at_opening else "到回复截止时间仍未收到回复"
        db.execute("UPDATE offers SET status='超时未回复',reason=?,closed_at=? WHERE id=?",
                   (reason, at, offer["id"]))
        mid = uid()
        log(db, cid, mid, "邀约超时", dict(offer=offer["id"], employee=offer["employee"], reason=reason,
                                         expires_at=offer["expires_at"]))
        say(db, f"@{name(db, offer['employee'])}，{reason}，已关闭这条邀约。")
        invite(db, case, mid)
    set_demo_time(db, through)
    db.execute("""UPDATE cases SET status='时段已过' WHERE status='待本人确认'
                  AND COALESCE(requested_start,(SELECT start FROM shifts WHERE id=cases.shift))<?""",
               (through[:16],))


def match_leave(db, sender, body, pending, sent):
    days = dates_in(body, sent)
    if not days:
        return None
    if len(days) != 1:
        raise ValueError("消息里有多个日期，请明确是哪一天。")
    day = days.pop().isoformat()
    times = range_in(body)
    source = body
    if times is None and pending:
        source = body + " " + pending
        times = range_in(source)
    if times is None and re.search(r"半班|半天|部分|一会|晚到|早退|以后|以前|之前|之后|(?:半|几|\d+|[一二两三四五六七八九十])\s*个?\s*小时", source):
        raise ValueError("请说明请假的起止时间，例如「七点到九点」。")
    slots = rows(db, """SELECT * FROM shifts WHERE employee=? AND store=? AND status='在岗'
                        AND substr(start,1,10)=? ORDER BY start""", (sender, STORE, day))
    if times:
        start, end = (f"{day}T{time}" for time in times)
        if start < demo_time(db)[:16]:
            raise ValueError(f"{label(start, end)} 已开始或结束，请提供尚未开始的请假时段。")
        slots = [slot for slot in slots if slot["start"] <= start and end <= slot["end"]]
    else:
        periods = periods_in(source)
        if len(periods) > 1:
            raise ValueError("消息里有多个时段，请明确请假的起止时间。")
        if periods:
            low, high = periods[0]
            slots = [slot for slot in slots if low <= int(slot["start"][11:13]) < high]
        slots = [slot for slot in slots if slot["start"] >= demo_time(db)[:16]]
    if len(slots) != 1:
        raise ValueError("未匹配到唯一的可请假班段，请核对日期、员工和起止时间。")
    shift = slots[0]
    if not times:
        start, end = shift["start"], shift["end"]
    return shift, start, end


def start_leave(db, sender, mid, bind, sent, body, reason):
    if bind["leaves"]:
        case = one(db, "SELECT * FROM cases WHERE id=?", (bind["leaves"][0],))
        say(db, f"@{name(db, sender)} 你有一条待确认请假，请核对 {label(**case_window(db, case))}。")
        return
    try:
        matched = match_leave(db, sender, body, bind.get("leave_question"), sent)
    except (ValueError, OverflowError) as error:
        say(db, f"暂未登记请假。{error}")
        return
    if matched is None:
        db.execute("INSERT OR REPLACE INTO leave_questions(employee,body) VALUES(?,?)", (sender, body))
        say(db, f"@{name(db, sender)} 请问是哪一天请假？可以回复「今天」「明天」或具体日期。")
        return
    shift, start, end = matched
    db.execute("DELETE FROM leave_questions WHERE employee=?", (sender,))
    cid = uid()
    db.execute("""INSERT INTO cases(id,shift,employee,role,status,reason,requested_start,requested_end,shift_version)
                  VALUES(?,?,?,?,'待本人确认',?,?,?,?)""",
               (cid, shift["id"], sender, shift["role"], bind.get("leave_question") or reason, start, end, shift["version"]))
    log(db, cid, mid, "申请请假", dict(shift=shift["id"], reason=reason, start=start, end=end))
    remainder = "，原班其他时段照常" if (start, end) != (shift["start"], shift["end"]) else ""
    say(db, f"@{name(db, sender)} 请确认 {label(start, end)} 请假{remainder}。")


def confirm_leave(db, case, mid):
    shift = shift_of(db, case)
    window = case_window(db, case)
    start, end = window["start"], window["end"]
    if (shift["status"] != "在岗" or not (shift["start"] <= start < end <= shift["end"])
            or (case["shift_version"] is not None and shift["version"] != case["shift_version"])):
        db.execute("UPDATE cases SET status='班次已变化' WHERE id=?", (case["id"],))
        say(db, "原班次状态已变更，请重新核对班表。")
        return
    if start < demo_time(db)[:16]:
        db.execute("UPDATE cases SET status='时段已过' WHERE id=?", (case["id"],))
        say(db, "待确认的请假时段已经开始，请重新提交尚未开始的时段。")
        return
    staff = one(db, "SELECT * FROM employees WHERE id=?", (case["employee"],))
    current = weekly(db, staff["id"], shift["start"])
    if current is None or staff["rate"] is None:
        say(db, "原班员工的工时或时薪待核实，请核对档案。")
        return
    added = minutes(start, end)
    policy = rule(db)
    original = quote(current - added, added, staff["rate"], policy)
    db.execute("UPDATE cases SET before_json=?,original_json=?,rule=? WHERE id=?",
               (dump(roster(db, window)), dump(original), policy["version"], case["id"]))
    fragments = [(shift["start"], start), (end, shift["end"])]
    for left, right in fragments:
        if left < right:
            db.execute("INSERT INTO shifts VALUES(?,?,?,?,?,?,?,?)",
                       (uid(), shift["store"], shift["employee"], shift["role"], left, right, "在岗", shift["version"] + 1))
    db.execute("UPDATE shifts SET start=?,end=?,status='请假',version=version+1 WHERE id=?", (start, end, shift["id"]))
    log(db, case["id"], mid, "请假生效", dict(employee=staff["id"], start=start, end=end,
                                             before=current, after=current-added, rule=policy["version"]))
    active_case = {**case, "requested_start": start, "requested_end": end}
    if any(d["role"] == shift["role"] and d["filled"] < d["needed"] for d in coverage(db, window)):
        invite(db, active_case, mid)
    else:
        db.execute("UPDATE cases SET status='无需补位' WHERE id=?", (case["id"],))
        say(db, "请假已登记，本班在岗人数仍满足最低配置。")


def reply(db, oid, sender, mid, sent, accept, reason):
    offer = one(db, "SELECT * FROM offers WHERE id=? AND employee=? AND status='待回复'", (oid, sender))
    if not offer:
        say(db, "没有与本人匹配的有效邀约。")
        return
    case = one(db, "SELECT * FROM cases WHERE id=?", (offer["case_id"],))
    cid = case["id"]
    db.execute("UPDATE offers SET replied_at=? WHERE id=?", (sent, oid))
    if not accept:
        db.execute("UPDATE offers SET status='已拒绝',reason=? WHERE id=?", (reason, oid))
        log(db, cid, mid, "拒绝邀约", dict(employee=sender, offer=oid, reason=reason, replied_at=sent))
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
    window = case_window(db, case)
    slot = next((d for d in coverage(db, window) if d["role"] == case["role"]), None)
    if slot is None or slot["filled"] >= slot["needed"]:
        db.execute("UPDATE offers SET status='缺口已消除' WHERE id=?", (oid,))
        db.execute("UPDATE cases SET status='无需补位' WHERE id=?", (cid,))
        log(db, cid, mid, "缺口已消除", slot or {})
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
    order = dict(case_id=cid, time=label(**window), old_shift=old_shift, new_shift=new_id, old_name=name(db, case["employee"]),
                 new_name=result["name"], role=case["role"], original=original, replacement=result, delta=delta,
                 before=before_roster, after=roster(db, window), coverage=coverage(db, window),
                 original_rule=case["rule"], rule=policy, message=mid, offer=oid, status="已补位",
                 invited_at=offer["invited_at"], replied_at=sent,
                 reply_wait_minutes=minutes(offer["invited_at"], sent) if offer["invited_at"] else None,
                 audit=[dict(kind=r["kind"], message=r["message"], at=r["at"], data=json.loads(r["data"])) for r in
                        rows(db, "SELECT * FROM audit WHERE case_id=? ORDER BY seq", (cid,))])
    db.execute("UPDATE cases SET status='已补位',order_json=? WHERE id=?", (dump(order), cid))
    log(db, cid, mid, "提交排班变更单", dict(shift=new_id, offer=oid, rule=policy["version"], pay=result["pay"], delta=delta))
    diff = ("节省 " if delta < 0 else "增加 ") + money(abs(delta)) + " 元" if delta else "持平"
    say(db, f"已由{result['name']}接班，周工时为{hours(result['after'])}。补班工资 {money(result['pay'])} 元，相对原班{diff}。")


def accepts_window(db, offer_id, text, sent):
    offer = one(db, "SELECT case_id FROM offers WHERE id=?", (offer_id,))
    case = one(db, "SELECT * FROM cases WHERE id=?", (offer["case_id"],))
    window = case_window(db, case)
    try:
        days = dates_in(text, sent)
    except (ValueError, OverflowError):
        return False
    if days and {day.isoformat() for day in days} != {window["start"][:10]}:
        return False
    try:
        times = range_in(text)
    except ValueError:
        try:
            return (bool(re.search(r"整班|全班|全程|整个时段", text))
                    and single_clock(text) == window["start"][11:16])
        except ValueError:
            return False
    if times:
        return times == (window["start"][11:16], window["end"][11:16])
    periods = periods_in(text)
    return not periods or (len(periods) == 1 and periods[0][0] <= int(window["start"][11:13]) < periods[0][1])


def act(db, msg, parsed, target=None):
    mid, sender, body = msg["id"], msg["sender"], msg["text"]
    intent, reason = parsed["intent"], parsed["reason_text"] or body
    bind = json.loads(msg["binding"])
    live = binding(db, sender)
    sent = bind.get("clock") or demo_time(db)
    if intent == "询问班表":
        window = current_window(db)
        if window:
            people = "，".join(f"{s['name']}（{s['role']} {s['start'][11:16]}–{s['end'][11:16]}）" for s in roster(db, window))
            say(db, f"{label(window['start'], window['end'])} 在岗安排：{people or '暂无人员'}。")
        else:
            say(db, "当前时钟之后暂无演示班次。")
    elif (intent == "申请请假" and sender != "manager" and bind["shifts"] == live["shifts"]
          and bind["leaves"] == live["leaves"] and bind.get("leave_question") == live["leave_question"]):
        start_leave(db, sender, mid, live, sent, body, reason)
    elif intent == "确认请假" and len(bind["leaves"]) == 1 and bind["leaves"] == live["leaves"] and target in (None, live["leaves"][0]):
        confirm_leave(db, one(db, "SELECT * FROM cases WHERE id=?", (live["leaves"][0],)), mid)
    elif intent in ("接受邀约", "拒绝邀约") and len(bind["offers"]) == 1 and bind["offers"] == live["offers"] and target in (None, live["offers"][0]):
        offer_id = live["offers"][0]
        if intent == "接受邀约" and not accepts_window(db, offer_id, body, sent):
            say(db, "请核对邀约时段。需要能覆盖该待补时段，才能确认接班。")
        else:
            reply(db, offer_id, sender, mid, sent, intent == "接受邀约", reason)
    elif intent == "待澄清":
        say(db, "这条消息还未登记。请说明日期与起止时间，或核对你要确认的请假及邀约时段。")
    else:
        log(db, None, mid, "身份或待办不匹配", dict(sender=sender, intent=intent, target=target))
        say(db, "该发言身份没有匹配的有效待办，或原待办已变化。请查看当前邀约与班表。")
