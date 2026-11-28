"""Read the roster and coverage for the clock or for a particular vacancy."""
from datetime import date

from store import STORE, demo_time, rows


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
