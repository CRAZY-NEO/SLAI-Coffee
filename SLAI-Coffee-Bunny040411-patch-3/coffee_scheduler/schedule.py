"""Read the roster and coverage for the clock or for a particular vacancy."""
from datetime import date, datetime, time, timedelta

from rules import minutes, weekly
from store import CLOCK, LEAD, STORE, WEEK, demo_time, rows


def label(start, end):
    day = date.fromisoformat(start[:10])
    weekday = "一二三四五六日"[day.weekday()]
    end_time = end[11:16] if end[:10] == start[:10] else end.replace("T", " ")
    return f"{day.month} 月 {day.day} 日（周{weekday}）{start[11:16]}–{end_time}"


def current_window(db):
    now = demo_time(db)[:16]
    result = db.execute("""SELECT start,end FROM demand WHERE store=? AND end>?
                           ORDER BY start,end LIMIT 1""", (STORE, now)).fetchone()
    if not result:
        return None
    return {**dict(result), "current": result["start"] <= now}


def roster(db, window=None):
    window = window if window is not None else current_window(db)
    if window is None:
        return []
    return rows(db, """SELECT s.*,e.name FROM shifts s JOIN employees e ON s.employee=e.id
                       WHERE s.start<? AND s.end>? AND s.store=? AND s.status='在岗'
                       ORDER BY s.start,s.role,s.employee""", (window["end"], window["start"], STORE))


def free_intervals(start, end, booked):
    cursor = start
    for left, right in booked:
        if right <= cursor:
            continue
        if left >= end:
            break
        if cursor < left:
            yield cursor, left
        cursor = max(cursor, right)
        if cursor >= end:
            return
    if cursor < end:
        yield cursor, end


def sample_history(db, monday, shifts):
    """Give the demo's aggregate baseline a readable distribution before the initial clock."""
    history = []
    if monday.isoformat() != WEEK:
        return history

    initial_clock = datetime.fromisoformat(CLOCK[:16])
    weekdays = [monday + timedelta(days=day) for day in range(5)]
    baselines = rows(db, """SELECT e.id,e.role,w.minutes FROM week_base w JOIN employees e ON e.id=w.employee
                            WHERE w.week=? AND w.minutes>0 ORDER BY e.id""", (WEEK,))
    for index, employee in enumerate(baselines):
        remaining = employee["minutes"]
        nominal = 480 if employee["role"] == LEAD else 240
        week_hour_per_day = len(weekdays) * 60
        average_hours = (remaining + week_hour_per_day - 1) // week_hour_per_day
        daily_budget = max(nominal, average_hours * 60)
        booked = [(datetime.fromisoformat(s["start"]), datetime.fromisoformat(s["end"]))
                  for s in shifts if s["employee"] == employee["id"]]
        offset = index % len(weekdays)
        preferred_hour = (7, 9, 12)[index % 3]
        for day in weekdays[offset:] + weekdays[:offset]:
            preferred = datetime.combine(day, time(preferred_hour))
            opening = datetime.combine(day, time(7))
            closing = min(datetime.combine(day, time(21)), initial_clock)
            remaining_today = min(daily_budget, remaining)
            for start, end in ((preferred, closing), (opening, preferred)):
                for left, right in free_intervals(start, end, booked):
                    duration = min(remaining_today, int((right - left).total_seconds() // 60))
                    if duration <= 0:
                        break
                    history.append(dict(employee=employee["id"], role=employee["role"], status="在岗",
                                        start=left.isoformat(timespec="minutes"),
                                        end=(left + timedelta(minutes=duration)).isoformat(timespec="minutes"),
                                        sample_history=True))
                    remaining_today -= duration
                    remaining -= duration
            if remaining == 0:
                break
    return history


def week_schedule(db, anchor, clock, employees):
    value = clock[:10] if anchor == "current" else anchor
    try:
        day = date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError
    except ValueError:
        raise ValueError("周排班日期须为有效的 YYYY-MM-DD。") from None
    monday = day - timedelta(days=day.weekday())
    week = timedelta(days=7)
    if monday > date.max - week:
        raise ValueError("该日期超出周排班的显示范围。")
    following = monday + week
    shifts = rows(db, """SELECT employee,role,start,end,status FROM shifts
                         WHERE store=? AND start<? AND end>? AND status IN ('在岗','请假')
                         ORDER BY start,end,employee""", (STORE, f"{following}T00:00", f"{monday}T00:00"))
    shifts.extend(sample_history(db, monday, shifts))
    shifts.sort(key=lambda shift: (shift["start"], shift["end"], shift["employee"]))

    days = []
    visible_minutes = {}
    for offset in range(7):
        day = monday + timedelta(days=offset)
        start, end = f"{day}T00:00", f"{day + timedelta(days=1)}T00:00"
        segments = [dict(shift, start=max(start, shift["start"]), end=min(end, shift["end"]))
                    for shift in shifts if shift["start"] < end and shift["end"] > start]
        for segment in segments:
            if segment["status"] == "在岗":
                employee = segment["employee"]
                visible_minutes[employee] = visible_minutes.get(employee, 0) + minutes(segment["start"], segment["end"])
        days.append(dict(date=day.isoformat(), shifts=segments))
    totals = {employee: weekly(db, employee, monday.isoformat()) for employee in employees}
    other_minutes = {employee: total - visible_minutes.get(employee, 0) for employee, total in totals.items()
                     if total is not None and total > visible_minutes.get(employee, 0)}
    return dict(anchor=anchor, days=days,
                totals=totals, other_minutes=other_minutes,
                previous=(monday - week).isoformat() if monday.toordinal() > 7 else None,
                next=following.isoformat() if following <= date.max - week else None)


def coverage(db, window=None):
    window = window if window is not None else current_window(db)
    if window is None:
        return []
    team = roster(db, window)
    capacity = rows(db, """SELECT * FROM demand WHERE store=? AND start<? AND end>? ORDER BY role,start""",
                    (STORE, window["end"], window["start"]))
    for demand in capacity:
        start = max(window["start"], demand["start"])
        end = min(window["end"], demand["end"])
        people = [shift for shift in team if shift["role"] == demand["role"]]
        points = {start, *(shift["end"] for shift in people if start < shift["end"] < end)}
        demand["filled"] = min(len({s["employee"] for s in people if s["start"] <= point < s["end"]})
                               for point in points)
    return capacity
