import json
import re

from parser import RESTORE_SEGMENT, TIME_PURPOSE, VOLUNTEER, WITHDRAW, WITHDRAW_PROMPT, end_time_reply
from rules import can_fill_role, evaluate, hours, minutes, money, quote, rule, weekly
from schedule import coverage, current_window, label, roster
from store import (
    MANAGER_CHAT, STORE, demo_time, dump, log, offer_deadline, rows, say, set_demo_time, shift_timestamp, uid,
)
from times import dates_in, normalized_clocks, periods_in, range_in, single_clock


def one(db, sql, args=()):
    result = db.execute(sql, args).fetchone()
    return dict(result) if result else None


def binding(db, sender):
    leaves = rows(db, """SELECT c.id,COALESCE(c.requested_start,s.start) AS start,
                         COALESCE(c.requested_end,s.end) AS end FROM cases c JOIN shifts s ON s.id=c.shift
                         WHERE c.employee=? AND c.status='待本人确认' ORDER BY c.id""", (sender,))
    draft = {key: leaves[0][key] for key in ("start", "end")} if len(leaves) == 1 else None
    offers = rows(db, """SELECT o.id,s.start,s.end FROM offers o JOIN cases c ON c.id=o.case_id
                         JOIN shifts s ON s.id=c.shift WHERE o.employee=? AND o.status='待回复'
                         ORDER BY o.id""", (sender,))
    question = one(db, "SELECT body,kind FROM leave_questions WHERE employee=?", (sender,))
    window = offers[0] if len(offers) == 1 else current_window(db)
    now = demo_time(db)[:16]
    shifts = rows(db, """SELECT id FROM shifts WHERE employee=? AND store=? AND status='在岗'
                         AND end>? ORDER BY id""", (sender, STORE, now))
    volunteer_cases = rows(db, """SELECT c.id,s.start,s.end FROM cases c JOIN shifts s ON s.id=c.shift
                                  JOIN offers o ON o.case_id=c.id AND o.status='待回复'
                                  WHERE c.status='邀约中' AND s.store=? AND s.start>?
                                  ORDER BY s.start,c.rowid""", (STORE, now))
    effective = rows(db, """SELECT c.id,s.start,s.end,c.status,o.status AS offer_status,e.name AS offer_name
                            FROM cases c JOIN shifts s ON s.id=c.shift
                            LEFT JOIN offers o ON o.rowid=(SELECT MAX(rowid) FROM offers WHERE case_id=c.id)
                            LEFT JOIN employees e ON e.id=o.employee
                            WHERE c.employee=? AND s.store=? AND c.before_json IS NOT NULL
                              AND c.status!='已恢复原班'
                              AND s.status='请假' AND s.end>?
                            ORDER BY s.start""", (sender, STORE, now))
    effective_windows = [{key: entry[key] for key in ("id", "start", "end")} for entry in effective]
    active = effective[0] if len(effective) == 1 else None
    active_id = active.pop("id") if active else None
    return dict(shifts=[s["id"] for s in shifts], leaves=[c["id"] for c in leaves], leave_draft=draft,
                effective_leave=active, effective_case=active_id, effective_windows=effective_windows,
                multiple_effective_leaves=len(effective) > 1,
                offers=[o["id"] for o in offers], volunteer_cases=volunteer_cases,
                leave_question=question["body"] if question else None,
                question_kind=question["kind"] if question else None,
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


def close_volunteers(db, cid, assigned=None, reason="补位流程已结束"):
    db.execute("""UPDATE volunteers SET status=CASE WHEN employee=? THEN '已接班' ELSE '已关闭' END,
                  reason=? WHERE case_id=? AND status='排队中'""", (assigned, reason, cid))


def check_volunteers(db, case, mid, ranking):
    candidates = {candidate["id"]: candidate for candidate in ranking}
    for entry in rows(db, "SELECT employee FROM volunteers WHERE case_id=? AND status='排队中'", (case["id"],)):
        candidate = candidates[entry["employee"]]
        if candidate["reasons"]:
            reason = "、".join(candidate["reasons"])
            db.execute("UPDATE volunteers SET status='已失效',reason=? WHERE case_id=? AND employee=?",
                       (reason, case["id"], entry["employee"]))
            log(db, case["id"], mid, "主动顶班失效", dict(employee=entry["employee"], reason=reason))
            say(db, f"@{candidate['name']} {label(**case_window(db, case))} 的主动顶班无法继续：{reason}。")


def refresh_volunteers(db, mid):
    for case in rows(db, """SELECT DISTINCT c.* FROM cases c JOIN volunteers v ON v.case_id=c.id
                           WHERE v.status='排队中'"""):
        if case["status"] != "邀约中":
            close_volunteers(db, case["id"])
        else:
            check_volunteers(db, case, mid, evaluate(db, shift_of(db, case), case["id"]))


def register_volunteer(db, window, sender, mid, sent):
    case = one(db, """SELECT c.*,o.employee AS invitee FROM cases c JOIN offers o ON o.case_id=c.id
                       WHERE c.id=? AND c.status='邀约中' AND o.status='待回复'""", (window["id"],))
    if not case:
        say(db, "当前没有可报名的待回复缺口。")
        return
    if case["invitee"] == sender:
        say(db, f"@{name(db, sender)} 当前邀约已发给你，请直接回复接受或拒绝。")
        return
    if demo_time(db) >= shift_timestamp(case_window(db, case)["start"]):
        say(db, "该补班时段已经开始，无法再报名顶班。")
        return
    candidate = next(entry for entry in assess(db, case, mid) if entry["id"] == sender)
    if candidate["reasons"]:
        reason = "、".join(candidate["reasons"])
        log(db, case["id"], mid, "主动顶班拦截", dict(employee=sender, reason=reason))
        say(db, f"@{candidate['name']} 无法顶班：{reason}。")
        return
    changed = db.execute("""INSERT INTO volunteers(case_id,employee,status,message,registered_at,reason)
                            VALUES(?,?,'排队中',?,?,'') ON CONFLICT(case_id,employee) DO UPDATE SET
                            status='排队中',message=excluded.message,registered_at=excluded.registered_at,reason=''
                            WHERE status='已失效'""", (case["id"], sender, mid, sent)).rowcount
    if changed:
        log(db, case["id"], mid, "主动顶班报名", dict(employee=sender, registered_at=sent,
                                                 start=window["start"], end=window["end"]))
    say(db, f"@{candidate['name']} {'已加入' if changed else '已在'} {label(**case_window(db, case))} 的顶班队列。"
            "先等当前受邀员工回复。对方拒绝或超时后，程序会按候补顺位复核已报名员工并安排接班。")


def escalate(db, case, mid, reason):
    cid = case["id"]
    period = label(**case_window(db, case))
    db.execute("INSERT INTO approvals VALUES(?,?,'待审批')", (uid(), cid))
    db.execute("UPDATE cases SET status='待店长审批' WHERE id=?", (cid,))
    close_volunteers(db, cid, reason="缺口已转店长审批")
    log(db, cid, mid, "申请跨店借调", dict(period=period, role=case["role"], reason=reason))
    say(db, f"{reason}。{period} 缺 1 名{case['role']}，已提交跨店借调申请。", chat=MANAGER_CHAT)


def invite(db, case, mid):
    window = case_window(db, case)
    starts_at = shift_timestamp(window["start"])
    invited_at = demo_time(db)
    if invited_at > starts_at:
        escalate(db, case, mid, "已到开班时间，仍未确定接班人")
        return
    ranked = assess(db, case, mid)
    cid = case["id"]
    check_volunteers(db, case, mid, ranked)
    queued = {item["employee"]: item for item in rows(db,
              "SELECT * FROM volunteers WHERE case_id=? AND status='排队中'", (cid,))}
    volunteer = next((r for r in ranked if not r["reasons"] and r["id"] in queued), None)
    if volunteer:
        complete_coverage(db, case, mid, volunteer, registration=queued[volunteer["id"]])
        return
    if invited_at == starts_at:
        escalate(db, case, mid, "已到开班时间，仍未确定接班人")
        return
    first = next((r for r in ranked if not r["reasons"]), None)
    if first:
        oid = uid()
        expires = offer_deadline(invited_at, window["start"])
        db.execute("""INSERT INTO offers(id,case_id,employee,status,reason,invited_at,expires_at)
                      VALUES(?,?,?,'待回复','',?,?)""", (oid, cid, first["id"], invited_at, expires))
        db.execute("UPDATE cases SET status='邀约中' WHERE id=?", (cid,))
        log(db, cid, mid, "发出邀约", dict(offer=oid, employee=first["id"], expires_at=expires))
        say(db, f"@{first['name']} 可以接 {label(**window)} 的{case['role']}班段吗？请在 "
                f"{expires[11:16]} 前回复接受或拒绝。其他员工可报名主动顶班。")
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


def match_leave(db, sender, body, pending, dates, inferred_day=None):
    days = {day.isoformat() for day in dates}
    if not days and inferred_day:
        days.add(inferred_day)
    if not days:
        return None
    if len(days) != 1:
        raise ValueError("消息里有多个日期，请明确是哪一天。")
    day = days.pop()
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
    old_case = one(db, "SELECT * FROM cases WHERE id=?", (bind["leaves"][0],)) if bind["leaves"] else None
    old_window = case_window(db, old_case) if old_case else None
    pending = bind.get("leave_question")
    kind = bind.get("question_kind")
    if kind == "purpose" and not re.search(r"请假|请个假|告个假", body):
        say(db, f"@{name(db, sender)} 请先明确这段时间是否要请假。")
        return
    try:
        dates = dates_in(body, sent)
        point = single_clock(body)
        if kind == "end":
            if not dates:
                if ending := end_time_reply(body):
                    body = f"{single_clock(pending)}–{ending}"
                    point = None
                elif point:
                    raise ValueError("请明确结束时间，例如「到十一点」，或重发完整起止时间。")
                dates = dates_in(pending, sent)
        times = None if point else range_in(body)
        if not dates and pending and kind == "purpose" and not times:
            dates = dates_in(pending, sent)
        point_source = body
        if not point and not times and pending:
            point_source = pending
            point = single_clock(point_source)
        if point:
            normalized, (clock,) = normalized_clocks(point_source)
            if (re.search(r"(?:到|至|截止)\s*(?:上午|早上|下午|晚上)?\s*$", normalized[:clock.start()])
                    or re.match(r"\s*(?:前|以前|之前|为止)", normalized[clock.end():])):
                raise ValueError("请补充请假的开始时间，并写出完整起止时间。")
            days = {day.isoformat() for day in dates}
            if not days and old_window:
                days.add(old_window["start"][:10])
            if len(days) > 1:
                raise ValueError("消息里有多个日期，请明确是哪一天。")
            if days:
                start = f"{days.pop()}T{point}"
                if start < demo_time(db)[:16]:
                    raise ValueError("这个开始时间已过，请提供尚未开始的请假时段。")
                if not one(db, """SELECT id FROM shifts WHERE employee=? AND store=? AND status='在岗'
                                   AND start<=? AND end>? LIMIT 1""", (sender, STORE, start, start)):
                    raise ValueError("这个时间未匹配到你的在岗班次，请核对日期和时间。")
                db.execute("INSERT OR REPLACE INTO leave_questions(employee,body,kind) VALUES(?,?,'end')",
                           (sender, start.replace("T", " ")))
                day = f"{int(start[5:7])} 月 {int(start[8:10])} 日"
                say(db, f"@{name(db, sender)} {day} {point} 开始请假，结束到几点？")
                return
        if old_window and not dates and not times:
            say(db, f"@{name(db, sender)} 请确认待处理的请假 {label(**old_window)}。")
            return
        matched = None if point else match_leave(db, sender, body, pending, dates,
                                               inferred_day=old_window["start"][:10] if old_window else None)
    except (ValueError, OverflowError) as error:
        old_prompt = f"原草稿 {label(**old_window)} 仍待确认。" if old_window else ""
        say(db, f"暂未登记这次请假。{error}{old_prompt}")
        return
    if matched is None:
        draft_text = body if times or single_clock(body) else pending or body
        db.execute("INSERT OR REPLACE INTO leave_questions(employee,body,kind) VALUES(?,?,'date')", (sender, draft_text))
        say(db, f"@{name(db, sender)} 请问是哪一天请假？可以回复「今天」「明天」或具体日期。")
        return
    shift, start, end = matched
    db.execute("DELETE FROM leave_questions WHERE employee=?", (sender,))
    if old_case and old_case["shift"] == shift["id"] and (start, end) == (old_window["start"], old_window["end"]):
        say(db, f"@{name(db, sender)} 请确认待处理的请假 {label(start, end)}。")
        return
    cid = uid()
    if old_case:
        db.execute("UPDATE cases SET status='已替换' WHERE id=?", (old_case["id"],))
        log(db, old_case["id"], mid, "替换请假草稿", dict(new_case=cid, start=start, end=end))
    db.execute("""INSERT INTO cases(id,shift,employee,role,status,reason,requested_start,requested_end,shift_version)
                  VALUES(?,?,?,?,'待本人确认',?,?,?,?)""",
               (cid, shift["id"], sender, shift["role"], pending or reason, start, end, shift["version"]))
    log(db, cid, mid, "申请请假", dict(shift=shift["id"], reason=reason, start=start, end=end))
    remainder = "，原班其他时段照常" if (start, end) != (shift["start"], shift["end"]) else ""
    revision = "已更新请假草稿。请确认新时段 " if old_case else "请确认 "
    say(db, f"@{name(db, sender)} {revision}{label(start, end)} 请假{remainder}。")


def time_intent(db, sender, body, times, bind):
    if sender == "manager":
        return "其他"
    kind = bind.get("question_kind")
    if bind["leaves"] or (bind.get("leave_question") and kind != "purpose"):
        return "申请请假"
    try:
        dates = {d.isoformat() for d in dates_in(body, bind["clock"])}
    except (ValueError, OverflowError):
        return "其他"
    now = demo_time(db)[:16]
    windows = rows(db, """SELECT start,end FROM shifts WHERE employee=? AND store=? AND status='在岗' AND end>?
                          UNION ALL SELECT s.start,s.end FROM offers o JOIN cases c ON c.id=o.case_id
                          JOIN shifts s ON s.id=c.shift WHERE o.employee=? AND o.status='待回复'""",
                   (sender, STORE, now, sender))
    for window in windows:
        day = window["start"][:10]
        if dates and day not in dates:
            continue
        start, end = (f"{day}T{clock}" for clock in times)
        if max(now, window["start"]) <= start and end <= window["end"]:
            return TIME_PURPOSE
    return "其他"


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
    refresh_volunteers(db, mid)


def restore_shift(db, case, shift):
    # Rejoin the original shift only if the fragments created by this leave are intact.
    original = next((s for s in json.loads(case["before_json"]) if s["id"] == shift["id"]), None)
    start, end = shift["start"], shift["end"]
    fragments = []
    if original:
        for left, right in ((original["start"], start), (end, original["end"])):
            if left >= right:
                continue
            fragment = one(db, """SELECT s.id FROM shifts s
                                  WHERE s.employee=? AND s.store=? AND s.role=? AND s.start=? AND s.end=?
                                    AND s.status='在岗' AND s.version=?
                                    AND NOT EXISTS (SELECT 1 FROM cases c WHERE c.shift=s.id)""",
                           (shift["employee"], shift["store"], shift["role"], left, right, shift["version"]))
            if not fragment:
                break
            fragments.append(fragment["id"])
        else:
            start, end = original["start"], original["end"]
            db.executemany("DELETE FROM shifts WHERE id=?", ((fid,) for fid in fragments))
    db.execute("UPDATE shifts SET start=?,end=?,status='在岗',version=version+1 WHERE id=?",
               (start, end, shift["id"]))


def split_restored_leave(db, case, shift, offer, mid, start, end, cost, policy):
    version = shift["version"] + 1
    db.execute("UPDATE shifts SET status='已拆分',version=? WHERE id=?", (version, shift["id"]))
    db.execute("UPDATE cases SET status='已调整请假时段' WHERE id=?", (case["id"],))
    db.execute("""UPDATE offers SET status='已取消',reason='原员工已恢复部分原班',closed_at=?
                  WHERE id=?""", (demo_time(db), offer["id"]))
    close_volunteers(db, case["id"], reason="待补时段已调整")
    db.execute("INSERT INTO shifts VALUES(?,?,?,?,?,?,'在岗',?)",
               (uid(), shift["store"], shift["employee"], shift["role"], start, end, version))

    before = json.loads(case["before_json"])
    original = json.loads(case["original_json"])
    original_policy = one(db, "SELECT * FROM rules WHERE version=?", (case["rule"],))
    remaining = []
    for left, right in ((shift["start"], start), (end, shift["end"])):
        if left >= right:
            continue
        sid, cid = uid(), uid()
        db.execute("INSERT INTO shifts VALUES(?,?,?,?,?,?,'请假',?)",
                   (sid, shift["store"], shift["employee"], shift["role"], left, right, version))
        baseline = [dict(item, id=sid, start=left, end=right) if item["id"] == shift["id"] else item
                    for item in before]
        step_cost = quote(original["before"] + minutes(shift["start"], left), minutes(left, right),
                          original["rate"], original_policy)
        db.execute("""INSERT INTO cases(id,shift,employee,role,status,reason,before_json,original_json,rule,
                                        requested_start,requested_end,shift_version)
                      VALUES(?,?,?,?,'无需补位',?,?,?,?,?,?,?)""",
                   (cid, sid, case["employee"], case["role"], case["reason"], dump(baseline), dump(step_cost),
                    case["rule"], left, right, version))
        remaining.append(dict(id=cid, start=left, end=right))
        log(db, cid, mid, "保留剩余请假", dict(previous_case=case["id"], start=left, end=right))

    log(db, case["id"], mid, "恢复部分原班", dict(start=start, end=end, offer=offer["id"],
                                                cost=cost, rule=policy["version"], remaining=remaining))
    periods = "、".join(label(slot["start"], slot["end"]) for slot in remaining)
    say(db, f"@{name(db, case['employee'])} 已恢复 {label(start, end)} 上班。{periods} 仍为请假。")
    say(db, f"@{name(db, offer['employee'])} {label(shift['start'], shift['end'])} 的原邀约已取消，待补时段已调整。")
    for slot in remaining:
        child = one(db, "SELECT * FROM cases WHERE id=?", (slot["id"],))
        if any(d["role"] == child["role"] and d["filled"] < d["needed"] for d in coverage(db, slot)):
            invite(db, child, mid)
    refresh_volunteers(db, mid)


def restore_leave(db, sender, mid, cid, segment=None):
    case = one(db, "SELECT * FROM cases WHERE id=? AND employee=? AND status='邀约中'", (cid, sender))
    offer = one(db, "SELECT * FROM offers WHERE case_id=? AND status='待回复'", (cid,))
    if not case or not offer:
        say(db, "这条请假或邀约的状态已变化，请核对班表。")
        return
    shift = shift_of(db, case)
    start, end = segment or (shift["start"], shift["end"])
    now = demo_time(db)
    staff = one(db, "SELECT * FROM employees WHERE id=?", (sender,))
    policy = rule(db)
    before = weekly(db, sender, start)
    added = minutes(start, end)
    if not shift["start"] <= start < end <= shift["end"]:
        reason = "恢复时段须在原请假范围内"
    elif now >= shift_timestamp(start):
        reason = "请假时段已开始"
    elif not can_fill_role(staff, shift["role"], policy):
        reason = "岗位或资质不符"
    elif before is None or staff["rate"] is None or staff["rate"] < 0:
        reason = "工时或时薪资料待核实"
    elif db.execute("SELECT 1 FROM shifts WHERE employee=? AND status='在岗' AND start<? AND end>?",
                    (sender, end, start)).fetchone():
        reason = "同一时段已有排班"
    elif before + added > policy["cap"]:
        reason = f"恢复后周工时为 {hours(before + added)}，超过 {hours(policy['cap'])}的上限"
    else:
        reason = None
    if reason:
        log(db, cid, mid, "恢复原班拦截", dict(reason=reason, rule=policy["version"]))
        say(db, f"@{staff['name']} 暂未恢复原班。{reason}。")
        return
    cost = quote(before, added, staff["rate"], policy)
    if (start, end) != (shift["start"], shift["end"]):
        split_restored_leave(db, case, shift, offer, mid, start, end, cost, policy)
        return
    restore_shift(db, case, shift)
    db.execute("UPDATE cases SET status='已恢复原班' WHERE id=?", (cid,))
    db.execute("UPDATE offers SET status='已取消',reason='原员工已恢复原班',closed_at=? WHERE id=?", (now, offer["id"]))
    close_volunteers(db, cid, reason="原员工已恢复原班")
    log(db, cid, mid, "恢复原班", dict(employee=sender, start=start, end=end, offer=offer["id"],
                                       rule=policy["version"], cost=cost))
    period = label(start, end)
    say(db, f"@{staff['name']} 已撤销 {period} 的请假，这段班仍由你上。")
    say(db, f"@{name(db, offer['employee'])} {period} 的补班邀约已取消，原员工已恢复上班。")
    refresh_volunteers(db, mid)


def return_for_segment(db, sender, mid, body, sent, bound, live):
    try:
        times = range_in(body)
        days = {day.isoformat() for day in dates_in(body, sent)}
    except (ValueError, OverflowError):
        times, days = None, set()
    matches = []
    if times and len(days) <= 1:
        for window in bound:
            day = window["start"][:10]
            if days and day not in days:
                continue
            start, end = (f"{day}T{clock}" for clock in times)
            if window["start"] <= start < end <= window["end"]:
                matches.append((window, (start, end)))
    if len(matches) != 1:
        say(db, f"@{name(db, sender)} 请注明日期和起止时间，恢复时段须与本人一条已生效的请假匹配。")
        return
    window, segment = matches[0]
    if window not in live:
        say(db, f"@{name(db, sender)} 原请假时段已变化，请核对班表后再回复。")
        return
    if not one(db, "SELECT id FROM offers WHERE case_id=? AND status='待回复'", (window["id"],)):
        say(db, f"@{name(db, sender)} {label(window['start'], window['end'])} 的补位已进入下一阶段。"
                "如需恢复上班，请联系店长协调。")
        return
    restore_leave(db, sender, mid, window["id"], segment)


def withdraw_leave(db, sender, mid, live):
    if len(live["leaves"]) != 1:
        if leave := live["effective_leave"]:
            if leave["status"] == "邀约中" and leave["offer_status"] == "待回复":
                restore_leave(db, sender, mid, live["effective_case"])
                return
            period = label(leave["start"], leave["end"])
            detail = ""
            if leave["status"] == "已补位":
                record = one(db, "SELECT order_json FROM cases WHERE id=?", (live["effective_case"],))
                replacement = json.loads(record["order_json"] or "{}").get("new_name")
                if replacement:
                    detail = f"{replacement}已确认补班。"
            elif leave["status"] == "待店长审批":
                detail = "补位方案正在等待店长审批。"
            say(db, f"@{name(db, sender)} 我理解你可以回来上班。{period} 的请假已生效。"
                    f"{detail}恢复上班请联系店长处理。")
            return
        if live["multiple_effective_leaves"]:
            say(db, f"@{name(db, sender)} 你有多条已生效的请假。请联系店长并说明要恢复的日期和时段。")
            return
        say(db, f"@{name(db, sender)} 当前没有可唯一匹配的待确认请假草稿。已生效的请假请联系店长处理。")
        return
    cid = live["leaves"][0]
    db.execute("UPDATE cases SET status='已撤回' WHERE id=? AND status='待本人确认'", (cid,))
    db.execute("DELETE FROM leave_questions WHERE employee=?", (sender,))
    log(db, cid, mid, "撤回请假草稿", dict(employee=sender, **live["leave_draft"]))
    say(db, f"@{name(db, sender)} 已撤回 {label(**live['leave_draft'])} 的请假草稿，原班照常。")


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
    complete_coverage(db, case, mid, result, offer=offer, sent=sent)


def complete_coverage(db, case, mid, result, *, offer=None, sent=None, registration=None):
    cid = case["id"]
    oid = offer["id"] if offer else None
    shift = shift_of(db, case)
    window = case_window(db, case)
    slot = next((d for d in coverage(db, window) if d["role"] == case["role"]), None)
    if slot is None or slot["filled"] >= slot["needed"]:
        if offer:
            db.execute("UPDATE offers SET status='缺口已消除' WHERE id=?", (oid,))
        db.execute("UPDATE cases SET status='无需补位' WHERE id=?", (cid,))
        close_volunteers(db, cid, reason="班表已满足岗位配置")
        log(db, cid, mid, "缺口已消除", slot or {})
        say(db, "最新班表已满足该岗位配置，补位流程已结束。")
        return
    new_id = uid()
    db.execute("INSERT INTO shifts VALUES(?,?,?,?,?,?,'在岗',?)",
               (new_id, shift["store"], result["id"], shift["role"], shift["start"], shift["end"], shift["version"]+1))
    if registration:
        log(db, cid, mid, "主动顶班落实", dict(employee=result["id"], message=registration["message"],
                                           registered_at=registration["registered_at"]))
    else:
        db.execute("UPDATE offers SET status='已接受' WHERE id=?", (oid,))
    close_volunteers(db, cid, assigned=result["id"], reason=f"已由{result['name']}补班")
    original = json.loads(case["original_json"])
    policy = rule(db)
    delta = result["pay"] - original["pay"]
    before_roster = json.loads(case["before_json"])
    old_shift = next(s for s in before_roster if s["id"] == shift["id"])
    order = dict(case_id=cid, time=label(**window), old_shift=old_shift, new_shift=new_id, old_name=name(db, case["employee"]),
                 new_name=result["name"], role=case["role"], original=original, replacement=result, delta=delta,
                 before=before_roster, after=roster(db, window), coverage=coverage(db, window),
                 original_rule=case["rule"], rule=policy, message=mid, offer=oid, status="已补位",
                 source=VOLUNTEER if registration else "接受邀约",
                 invited_at=offer["invited_at"] if offer else None, replied_at=sent,
                 reply_wait_minutes=minutes(offer["invited_at"], sent) if offer and offer["invited_at"] else None,
                 audit=[dict(kind=r["kind"], message=r["message"], at=r["at"], data=json.loads(r["data"])) for r in
                        rows(db, "SELECT * FROM audit WHERE case_id=? ORDER BY seq", (cid,))])
    if registration:
        order.update(registered_at=registration["registered_at"], volunteer_message=registration["message"])
    db.execute("UPDATE cases SET status='已补位',order_json=? WHERE id=?", (dump(order), cid))
    log(db, cid, mid, "提交排班变更单", dict(shift=new_id, offer=oid, rule=policy["version"], pay=result["pay"], delta=delta))
    report_change(db, case, order, bool(registration))
    refresh_volunteers(db, mid)


def report_change(db, case, order, automatic):
    window = case_window(db, case)
    full = one(db, """SELECT MIN(start) AS start,MAX(end) AS end FROM demand
                      WHERE store=? AND start<? AND end>?""", (STORE, window["end"], window["start"]))
    if full and full["start"]:
        window = full
    team = roster(db, window)
    lines = "\n".join(f"{item['name']} · {item['role']} · {item['start'][11:16]}–{item['end'][11:16]}" for item in team)
    period = label(**window)
    say(db, f"更新后的排班表 · {period}\n{lines or '暂无在岗人员'}")
    complete = all(item["filled"] >= item["needed"] for item in coverage(db, window))
    heading = "最终排班表" if complete else "排班进度 · 仍有缺口"
    original, result, delta = order["original"], order["replacement"], order["delta"]
    diff = ("节省 " if delta < 0 else "增加 ") + money(abs(delta)) + " 元" if delta else "持平"
    total = sum(minutes(max(window["start"], item["start"]), min(window["end"], item["end"])) for item in team)
    old_weekly = weekly(db, case["employee"], case_window(db, case)["start"])
    old_hours = hours(old_weekly) if old_weekly is not None else "待核实"
    say(db, f"{heading} · {period}\n{lines or '暂无在岗人员'}\n\n"
            f"{result['name']} · {'主动顶班' if automatic else '接受邀约'} · 变更单 {case['id']}\n"
            f"补位时段 · {order['time']}\n"
            f"原班工资 {money(original['pay'])} 元 → 补班工资 {money(result['pay'])} 元，相对原班{diff}。\n"
            f"员工周工时\n{order['old_name']} · {hours(original['after'])} → {old_hours}\n"
            f"{result['name']} · {hours(result['before'])} → {hours(result['after'])}\n"
            f"班段总工时 · {hours(total)}（员工工时合计）", chat=MANAGER_CHAT)


def accepts_window(window, text, sent):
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
    bound_question = bind.get("leave_question")
    bound_kind = bind.get("question_kind") or ("date" if bound_question else None)
    same_leave = (bind["shifts"] == live["shifts"] and bind["leaves"] == live["leaves"]
                  and (bound_question, bound_kind) == (live["leave_question"], live["question_kind"]))
    same_withdrawal = same_leave and (bool(live["leaves"]) or bind.get("effective_case") == live["effective_case"])
    reply_to = target or (bind["offers"][0] if len(bind["offers"]) == 1 else None)
    if intent == "询问班表":
        window = current_window(db)
        if window:
            people = "，".join(f"{s['name']}（{s['role']} {s['start'][11:16]}–{s['end'][11:16]}）" for s in roster(db, window))
            say(db, f"{label(window['start'], window['end'])} 在岗安排：{people or '暂无人员'}。", chat=msg["chat"])
        else:
            say(db, "当前时钟之后暂无演示班次。", chat=msg["chat"])
    elif intent == RESTORE_SEGMENT and sender != "manager":
        return_for_segment(db, sender, mid, body, sent, bind.get("effective_windows", []), live["effective_windows"])
    elif intent in (VOLUNTEER, "主动顶班") and sender != "manager":
        candidates = [window for window in bind.get("volunteer_cases", [])
                      if (target is None or target == window["id"]) and accepts_window(window, body, sent)]
        if len(candidates) > 1:
            say(db, f"@{name(db, sender)} 有多个待补班段，请注明日期和起止时间，或点击具体缺口的「主动顶班」按钮。")
        elif not candidates or candidates[0] not in live["volunteer_cases"]:
            say(db, f"@{name(db, sender)} 未找到与你的时段匹配且仍可报名的缺口，请核对最新邀约。")
        else:
            register_volunteer(db, candidates[0], sender, mid, sent)
    elif intent == "申请请假" and sender != "manager" and same_leave:
        start_leave(db, sender, mid, live, sent, body, reason)
    elif intent == WITHDRAW and sender != "manager" and same_withdrawal:
        withdraw_leave(db, sender, mid, live)
    elif intent == WITHDRAW_PROMPT and sender != "manager" and same_withdrawal:
        extra = " 如是在回复顶班邀约，请说「同意接班」。" if live["offers"] else ""
        if draft := live["leave_draft"]:
            say(db, f"@{name(db, sender)} 你是想撤回 {label(**draft)} 的请假草稿吗？请回复「撤回请假」。{extra}")
        elif leave := live["effective_leave"]:
            period = label(leave["start"], leave["end"])
            say(db, f"@{name(db, sender)} 你是想恢复 {period} 的原班吗？请回复「撤回请假」。{extra}")
    elif intent == TIME_PURPOSE and sender != "manager" and same_leave and bind["offers"] == live["offers"]:
        dates = dates_in(body, sent)
        if len(dates) == 1:
            start, end = range_in(body)
            body = f"{next(iter(dates)).isoformat()} {start}–{end}"
        db.execute("INSERT OR REPLACE INTO leave_questions(employee,body,kind) VALUES(?,?,'purpose')", (sender, body))
        if live["offers"]:
            say(db, f"@{name(db, sender)} 这段时间是想请假，还是在回复顶班邀约？请明确说「请假」或是否同意接班。")
        else:
            say(db, f"@{name(db, sender)} 你是想请这段时间的假吗？请回复「请假」。")
    elif intent == "确认请假" and len(bind["leaves"]) == 1 and bind["leaves"] == live["leaves"] and target in (None, live["leaves"][0]):
        if live["question_kind"] == "end":
            say(db, f"@{name(db, sender)} 新的请假时段还缺结束时间，请补充后再确认。")
        else:
            confirm_leave(db, one(db, "SELECT * FROM cases WHERE id=?", (live["leaves"][0],)), mid)
    elif intent in ("接受邀约", "拒绝邀约") and reply_to in bind["offers"] and reply_to in live["offers"]:
        window = one(db, """SELECT s.start,s.end FROM offers o JOIN cases c ON c.id=o.case_id
                            JOIN shifts s ON s.id=c.shift WHERE o.id=?""", (reply_to,))
        if intent == "接受邀约" and not accepts_window(window, body, sent):
            say(db, f"@{name(db, sender)} 请核对邀约时段。当前邀约为 {label(**window)}。"
                    "你回复的时段与邀约不完全一致，请确认能否接完整时段。")
        else:
            db.execute("DELETE FROM leave_questions WHERE employee=? AND kind='purpose'", (sender,))
            reply(db, reply_to, sender, mid, sent, intent == "接受邀约", reason)
    elif intent in ("接受邀约", "拒绝邀约") and (closed := one(
        db, """SELECT reason FROM offers WHERE id=? AND employee=? AND status='已取消'
               AND reason IN ('原员工已恢复原班','原员工已恢复部分原班')""",
        (reply_to, sender)
    )):
        if closed["reason"] == "原员工已恢复原班":
            say(db, "这条补班邀约已取消，原员工已恢复上班。")
        else:
            say(db, "这条补班邀约已取消，待补时段已调整。请核对群里的最新邀约。")
    elif intent in ("接受邀约", "拒绝邀约") and not target and len(live["offers"]) > 1:
        say(db, "你有多条待回复邀约，请使用对应时段的快捷按钮。")
    elif intent == "待澄清":
        say(db, "这条消息还未登记。请说明日期与起止时间，或核对你要确认的请假及邀约时段。")
    else:
        log(db, None, mid, "身份或待办不匹配", dict(sender=sender, intent=intent, target=target))
        say(db, "该发言身份没有匹配的有效待办，或原待办已变化。请查看当前邀约与班表。")
