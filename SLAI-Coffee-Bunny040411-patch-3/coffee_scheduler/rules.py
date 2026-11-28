"""Deterministic qualifications and marginal wages. All money is in fen."""
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from store import LEAD, PART, rows


def rule(db):
    return dict(db.execute("SELECT * FROM rules ORDER BY version DESC LIMIT 1").fetchone())


def can_fill_role(employee, role, policy):
    qualified_senior = employee["role"] == LEAD and bool(employee["senior"] and employee["cert"])
    if role == LEAD:
        return qualified_senior
    return employee["role"] == role or (role == PART and qualified_senior and bool(policy["senior_covers_part"]))


def minutes(start, end):
    return int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() // 60)


def hours(value):
    return f"{value // 60} 小时" + (f" {value % 60} 分" if value % 60 else "")


def money(fen):
    return f"{Decimal(fen) / 100:.2f}"


def quote(before, added, rate, policy):
    ot = max(0, before + added - policy["threshold"]) - max(0, before - policy["threshold"])
    base = Decimal(rate) * added / 60
    premium = Decimal(rate) * ot * (Decimal(policy["multiplier"]) - 1) / 60
    def cents(value):
        return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return dict(before=before, after=before + added, added=added, overtime=ot,
                regular=added - ot, base=cents(base), premium=cents(premium),
                pay=cents(base + premium), rate=rate)


def weekly(db, employee, start):
    day = datetime.fromisoformat(start).date()
    monday = day - timedelta(days=day.weekday())
    base = db.execute("SELECT minutes FROM week_base WHERE employee=? AND week=?",
                      (employee, monday.isoformat())).fetchone()
    if not base or base[0] is None or base[0] < 0:
        return None
    left, right = monday.isoformat() + "T00:00", (monday + timedelta(days=7)).isoformat() + "T00:00"
    shifts = rows(db, "SELECT start,end FROM shifts WHERE employee=? AND status='在岗' AND start<? AND end>?",
                  (employee, right, left))
    return base[0] + sum(minutes(max(left, s["start"]), min(right, s["end"])) for s in shifts)


def evaluate(db, shift, case_id, own_offer=None):
    policy = rule(db)
    start, end = shift["start"], shift["end"]
    added = minutes(start, end)
    entries = []
    for emp in rows(db, "SELECT * FROM employees ORDER BY id"):
        eid = emp["id"]
        before = weekly(db, eid, start)
        reasons = []
        if (before is None or emp["rate"] is None or emp["rate"] < 0 or
            any(emp[k] is None for k in ("role", "senior", "cert", "free_start", "free_end"))):
            reasons.append("资料待核实")
        if not can_fill_role(emp, shift["role"], policy):
            reasons.append("岗位或资质不符")
        if emp["free_start"] and emp["free_end"]:
            base_available = emp["free_start"] <= start and emp["free_end"] >= end
            extra_available = db.execute(
                "SELECT 1 FROM availability WHERE employee=? AND start<=? AND end>=?", (eid, start, end)
            ).fetchone()
            if not (base_available or extra_available):
                reasons.append("空闲时段未覆盖待补时段")
        for s in rows(db, """SELECT DISTINCT status FROM shifts WHERE employee=? AND start<? AND end>?
                             AND status IN ('在岗','请假')""", (eid, end, start)):
            reasons.append("本人已请假" if s["status"] == "请假" else "已有重叠班次")
        past = db.execute("""SELECT status FROM offers WHERE case_id=? AND employee=?
                             AND status IN ('已拒绝','超时未回复')""", (case_id, eid)).fetchone()
        if past:
            reasons.append("本次邀约超时未回复" if past["status"] == "超时未回复" else "已拒绝本次邀约")
        if db.execute("""SELECT 1 FROM offers o JOIN cases c ON c.id=o.case_id JOIN shifts s ON s.id=c.shift
                         WHERE o.employee=? AND o.status='待回复' AND o.id!=? AND s.start<? AND s.end>?""",
                      (eid, own_offer or "", end, start)).fetchone():
            reasons.append("同时段另有待回复邀约")
        if before is not None and before + added > policy["cap"]:
            reasons.append(f"周上限拦截：{hours(before)} + {hours(added)} = {hours(before + added)} > {hours(policy['cap'])}")
        item = dict(id=eid, name=emp["name"], before=before, reasons=reasons)
        if not reasons:
            item.update(quote(before, added, emp["rate"], policy))
            item["sort_key"] = [item["pay"], item["overtime"], eid]
        entries.append(item)
    return sorted(entries, key=lambda e: (bool(e["reasons"]), e.get("sort_key", [e["id"]])))
