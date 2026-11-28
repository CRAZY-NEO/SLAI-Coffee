import json
import os
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from fractions import Fraction
from pathlib import Path


ROOT = Path(__file__).resolve().parent
STORE_TZ = timezone(timedelta(hours=8))
ROLES = {"senior": "持证资深咖啡师", "part_time": "兼职", "barista": "普通咖啡师"}
STATUSES = {
    "waiting": "待员工回复", "manager": "待店长审批", "approved": "预案已批，缺口待补",
    "denied": "预案驳回，待处置", "filled": "已补班",
}
APPROVAL_PLANS = {
    "borrow": {
        "title": "跨店借调",
        "action": "联系邻店，协调具备资质、整段可用且工时合规的借调人员。",
    },
    "reduced": {
        "title": "临时暂停复杂饮品",
        "action": "由店长确认限售饮品和时段。班表继续显示缺口，仍按最低岗位配置检查。",
    },
}


def demo_database(demo_id="default"):
    return Path(os.environ.get("SLAI_RUNTIME_DIR", ROOT / ".runtime")) / f"{demo_id}.sqlite3"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def shift_minutes(shift):
    return minutes_between(shift["start"], shift["end"])


def minutes_between(start, end):
    return int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() // 60)

def overlaps(start, end, window):
    return start < window["end"] and window["start"] < end

def deadline(now, start):
    stamp = datetime.fromisoformat(now)
    remaining = minutes_between(now, start)
    return (stamp + timedelta(minutes=max(0, (remaining + 2) // 3))).isoformat(timespec="minutes")

def utc_stamp(now):
    return datetime.fromisoformat(now).replace(tzinfo=STORE_TZ).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def pay_cents(employee, minutes):
    return (employee["hourly_rate"] * 100 * minutes + 30) // 60


def cover_blockers(candidate):
    messages = []
    for reason in candidate["reasons"]:
        if reason.startswith("补班后 "):
            reason = "补班后超过周工时上限"
        elif reason.startswith("替补成本 "):
            reason = "超过补班成本上限"
        messages.append(reason)
    return "、".join(messages)


class Scheduler:
    def __init__(self, database, data_dir=ROOT / "data"):
        self.database = Path(database)
        self.rules = read_json(data_dir / "rules.json")
        self.employees = {row["id"]: row for row in read_json(data_dir / "employees.json")}
        self.shifts = {row["id"]: row for row in read_json(data_dir / "schedule.json")}
        self.peaks = sorted((shift for shift in self.shifts.values() if shift.get("peak")), key=lambda row: row["start"])
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
            conn.execute("BEGIN IMMEDIATE")
            self._upgrade_chat_channels(conn)
            self._upgrade_intervals(conn)
            self._seed(conn)

    def _upgrade_intervals(self, conn):
        columns = {
            "slot": ("start_at", "end_at"), "vacancy": ("start_at", "end_at"),
            "chat_leave_draft": ("start_at", "end_at"),
            "invitation": ("invited_at", "expires_at", "closed_at"),
        }
        for table, names in columns.items():
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name in names:
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} TEXT")
        clock_columns = {row["name"] for row in conn.execute("PRAGMA table_info(demo_clock)")}
        if "generation" not in clock_columns:
            conn.execute("ALTER TABLE demo_clock ADD COLUMN generation INTEGER NOT NULL DEFAULT 0")
        conn.execute("INSERT OR IGNORE INTO demo_clock(id, now_at) VALUES (1, ?)", (self.rules["demo_now"],))
        now = self._now(conn)
        for row in conn.execute(
            """SELECT i.id, s.shift_id, v.start_at FROM invitation i JOIN vacancy v ON v.id = i.vacancy_id
               JOIN slot s ON s.id = v.slot_id WHERE i.status = 'pending' AND i.expires_at IS NULL"""
        ).fetchall():
            start = row["start_at"] or self.shifts[row["shift_id"]]["start"]
            conn.execute("UPDATE invitation SET invited_at = ?, expires_at = ? WHERE id = ?",
                         (now, deadline(now, start), row["id"]))
        conn.execute("CREATE INDEX IF NOT EXISTS pending_invitation_deadlines ON invitation(expires_at) WHERE status = 'pending'")

    @staticmethod
    def _clock(conn):
        return conn.execute("SELECT now_at, generation FROM demo_clock WHERE id = 1").fetchone()

    def clock(self):
        with self._connect() as conn:
            return tuple(self._clock(conn))

    def _now(self, conn):
        return self._clock(conn)["now_at"]

    def now(self):
        return self.clock()[0]

    def active_shift(self, now):
        return next((row for row in self.peaks if now < row["end"]), None)

    def _window(self, row, shift=None):
        shift = shift if shift is not None else self.shifts[row["shift_id"]]
        return {**shift, "start": row["start_at"] or shift["start"], "end": row["end_at"] or shift["end"]}

    def _event_time(self, conn):
        return datetime.fromisoformat(self._now(conn)).replace(tzinfo=STORE_TZ)

    @staticmethod
    def _upgrade_chat_channels(conn):
        if not any(row["name"] == "channel" for row in conn.execute("PRAGMA table_info(chat_message)")):
            conn.execute(
                """ALTER TABLE chat_message ADD COLUMN channel TEXT NOT NULL DEFAULT 'group'
                   CHECK (channel IN ('group', 'manager'))"""
            )
            conn.execute(
                """UPDATE chat_message SET channel = 'manager'
                   WHERE sender_id = 'manager' OR (sender_id = 'agent' AND (
                       text LIKE '@店长 %' OR text LIKE '%已确认接班并通过复核。班段人工成本 %'
                       OR text LIKE '店长已批准%' OR text LIKE '店长驳回%' OR text LIKE '该预案已处理%'
                   ))"""
            )
        conn.execute("CREATE INDEX IF NOT EXISTS recent_chat_by_channel ON chat_message(channel, id)")

    @contextmanager
    def _connect(self, begin=None):
        conn = sqlite3.connect(self.database)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                if begin:
                    conn.execute(begin)
                yield conn
        finally:
            conn.close()

    def _seed(self, conn):
        existing = {row[0] for row in conn.execute("SELECT DISTINCT shift_id FROM slot")}
        for shift in self.shifts.values():
            if shift["id"] in existing:
                continue
            staff = shift["assignments"]
            if shift.get("peak"):
                counts = Counter({role: len(people) for role, people in staff.items()})
                if counts != Counter(self.rules["peak_staffing"]):
                    raise ValueError("样例高峰班段岗位数应与最低配置一致。")
            conn.executemany(
                "INSERT INTO slot(shift_id, role, employee_id) VALUES (?, ?, ?)",
                [(shift["id"], role, person) for role, people in staff.items() for person in people],
            )

    def _reset_case(self, conn):
        for table in (
            "chat_message", "chat_leave_draft", "chat_leave_question", "audit", "cover_volunteer",
            "invitation", "vacancy", "leave_period", "leave_event", "slot",
        ):
            conn.execute(f"DELETE FROM {table}")
        self._seed(conn)
        conn.execute("UPDATE demo_clock SET now_at = ?, generation = generation + 1 WHERE id = 1",
                     (self.rules["demo_now"],))

    def _log(self, conn, kind, message, vacancy_id=None, detail=None):
        conn.execute(
            "INSERT INTO audit (vacancy_id, kind, message, detail, time) VALUES (?, ?, ?, ?, ?)",
            (vacancy_id, kind, message, json.dumps(detail, ensure_ascii=False) if detail is not None else None,
             utc_stamp(self._now(conn))),
        )

    def _weekly(self, conn, employee_id, shift):
        start_day = datetime.fromisoformat(shift["start"]).date()
        monday = datetime.combine(start_day - timedelta(days=start_day.weekday()), time.min)
        week_start = monday.isoformat(timespec="minutes")
        week_end = (monday + timedelta(days=7)).isoformat(timespec="minutes")
        assigned = conn.execute("SELECT shift_id, start_at, end_at FROM slot WHERE employee_id = ?", (employee_id,))
        total = 0
        for row in assigned:
            assigned_shift = self._window(row)
            start = max(week_start, assigned_shift["start"])
            end = min(week_end, assigned_shift["end"])
            if start < end:
                total += minutes_between(start, end)
        return total

    def _snapshot(self, conn, shift):
        team = []
        for row in conn.execute("SELECT * FROM slot WHERE shift_id = ? ORDER BY id", (shift["id"],)):
            employee = self.employees.get(row["employee_id"])
            window = self._window(row, shift)
            duration = shift_minutes(window)
            team.append({
                "slot_id": row["id"], "role": row["role"], "employee_id": row["employee_id"],
                "name": employee["name"] if employee else None,
                "cost_cents": pay_cents(employee, duration) if employee else 0,
                "start": window["start"], "end": window["end"],
            })
        team.sort(key=lambda row: (row["role"] != "senior", row["start"], row["slot_id"]))
        return {
            "team": team,
            "cost_cents": sum(person["cost_cents"] for person in team),
            "staff_minutes": sum(shift_minutes(person) for person in team if person["employee_id"]),
        }

    def _candidates(self, conn, shift, vacancy):
        shift_id = shift["id"]
        role = vacancy["role"]
        unavailable = {row["employee_id"] for row in conn.execute(
            """SELECT l.employee_id, p.start_at, p.end_at FROM leave_event l
               LEFT JOIN leave_period p ON p.leave_id = l.id WHERE l.shift_id = ?""", (shift_id,)
        ) if not row["start_at"] or overlaps(row["start_at"], row["end_at"], shift)}
        refused = {row["employee_id"] for row in conn.execute(
            """SELECT i.employee_id, v.start_at, v.end_at FROM invitation i JOIN vacancy v ON v.id = i.vacancy_id
               JOIN slot s ON s.id = v.slot_id WHERE s.shift_id = ? AND i.status IN ('declined', 'expired')""",
            (shift_id,),
        ) if not row["start_at"] or overlaps(row["start_at"], row["end_at"], shift)}
        busy = set()
        for row in conn.execute("SELECT * FROM slot WHERE employee_id IS NOT NULL"):
            other = self._window(row)
            if overlaps(other["start"], other["end"], shift):
                busy.add(row["employee_id"])

        duration = shift_minutes(shift)
        allowed_increase = self.rules.get("max_cover_cost_increase_cents")
        budget = None
        if allowed_increase is not None:
            baseline = json.loads(vacancy["baseline"])
            budget = baseline.get("vacated_cost_cents")
            if budget is None:
                budget = next(person["cost_cents"] for person in baseline["team"] if person["slot_id"] == vacancy["slot_id"])
            budget += allowed_increase
        results = []
        for employee_id, employee in self.employees.items():
            cap = self.rules["weekly_max_minutes"][employee["type"]]
            current = self._weekly(conn, employee_id, shift)
            projected = current + duration
            cost = pay_cents(employee, duration)
            reasons = []
            if role == "senior" and (
                employee["skill"] != "senior" or employee.get("certificate_until", "") < shift["end"][:10]
            ):
                reasons.append("缺少有效的资深咖啡师资质")
            if role == "part_time" and employee["type"] != "part_time":
                reasons.append("岗位要求兼职身份")
            if employee_id in unavailable:
                reasons.append("该班段已请假")
            if shift_id not in employee["available_peak_ids"]:
                reasons.append("可用时段未覆盖整班")
            if employee_id in busy:
                reasons.append("与已排班次冲突")
            if employee_id in refused:
                reasons.append("已拒绝或超时未回复该时段")
            if projected > cap:
                reasons.append(f"补班后 {projected / 60:g} 小时，超过上限 {cap / 60:g} 小时")
            if budget is not None and cost > budget:
                reasons.append(f"替补成本 ¥{cost / 100:.2f}，超过该缺口上限 ¥{budget / 100:.2f}")
            results.append({
                "id": employee_id, "name": employee["name"], "current_minutes": current,
                "projected_minutes": projected, "cap_minutes": cap,
                "cost_cents": cost, "reasons": reasons,
            })
        return sorted(results, key=lambda row: (
            bool(row["reasons"]), row["cost_cents"],
            Fraction(row["current_minutes"], row["cap_minutes"]), row["id"],
        ))

    def _advance(self, conn, shift, vacancy):
        shift = self._window(vacancy, shift)
        now = self._now(conn)
        vacancy_id = vacancy["id"]
        ranking = self._candidates(conn, shift, vacancy)
        candidates = {row["id"]: row for row in ranking}
        passed = [row for row in ranking if not row["reasons"]]
        self._log(conn, "ranking", "校验并排序候补", vacancy_id, ranking)
        volunteers = set()
        for row in conn.execute(
            "SELECT employee_id FROM cover_volunteer WHERE vacancy_id = ? AND status = 'queued'", (vacancy_id,),
        ).fetchall():
            employee_id = row["employee_id"]
            candidate = candidates[employee_id]
            if not candidate["reasons"]:
                volunteers.add(employee_id)
            else:
                conn.execute(
                    "UPDATE cover_volunteer SET status = 'invalid' WHERE vacancy_id = ? AND employee_id = ?",
                    (vacancy_id, employee_id),
                )
                self._log(conn, "volunteer_invalid", f"{candidate['name']}的主动顶班资格已失效", vacancy_id, {
                    "employee_id": employee_id, "reason": cover_blockers(candidate),
                })
        pending = conn.execute(
            "SELECT * FROM invitation WHERE vacancy_id = ? AND status = 'pending'", (vacancy_id,)
        ).fetchone()
        if pending and now < shift["start"] and not candidates[pending["employee_id"]]["reasons"]:
            return False
        if pending:
            conn.execute(
                "UPDATE invitation SET status = 'invalid', note = ?, closed_at = ? WHERE id = ?",
                ("班表或可用状态已变化", now, pending["id"]),
            )
            self._log(conn, "invalid", f"{self.employees[pending['employee_id']]['name']}的邀请已失效", vacancy_id)
        if passed and now < shift["start"]:
            candidate = passed[0]
            expires = deadline(now, shift["start"])
            invitation = conn.execute(
                "INSERT INTO invitation(vacancy_id, employee_id, invited_at, expires_at) VALUES (?, ?, ?, ?)",
                (vacancy_id, candidate["id"], now, expires),
            ).lastrowid
            if candidate["id"] in volunteers:
                self._assign(conn, shift, vacancy, invitation, candidate, ranking, automatic=True)
                return True
            conn.execute("UPDATE vacancy SET status = 'waiting' WHERE id = ?", (vacancy_id,))
            self._log(conn, "invite", f"模拟邀请 {candidate['name']} 接班", vacancy_id, {
                "invitation_id": invitation, "employee_id": candidate["id"], "expires_at": expires,
            })
        else:
            conn.execute("UPDATE vacancy SET status = 'manager' WHERE id = ?", (vacancy_id,))
            conn.execute("UPDATE cover_volunteer SET status = 'closed' WHERE vacancy_id = ? AND status = 'queued'",
                         (vacancy_id,))
            plan = {
                "role": vacancy["role"], "start": shift["start"], "end": shift["end"],
                "options": list(APPROVAL_PLANS),
                "fallback": "开班前仍无人可补时，推迟该班段营业。",
                "reason": "缺岗时段已到开始时间" if now >= shift["start"] else "本店暂无合规候补",
            }
            self._log(conn, "escalate", "候补已用尽，生成应急预案并提交店长审批", vacancy_id, plan)
        return False

    def _refresh_open(self, conn, shift):
        # Automatic assignments can change eligibility for earlier vacancies on the same shift.
        while self._advance_open(conn, shift):
            pass

    def _advance_open(self, conn, shift):
        rows = conn.execute(
            """SELECT v.*, s.role, l.employee_id AS departed FROM vacancy v
               JOIN slot s ON s.id = v.slot_id JOIN leave_event l ON l.id = v.leave_id
               WHERE s.shift_id = ? AND v.status IN ('searching', 'waiting')
               ORDER BY CASE s.role WHEN 'senior' THEN 0 ELSE 1 END, v.id""",
            (shift["id"],),
        ).fetchall()
        for row in rows:
            if self._advance(conn, shift, row):
                return True
        return False

    def _volunteer(self, conn, vacancy_id, employee_id):
        vacancy = conn.execute(
            """SELECT v.*, s.shift_id, s.role, i.employee_id AS invitee FROM vacancy v
               JOIN slot s ON s.id = v.slot_id
               JOIN invitation i ON i.vacancy_id = v.id AND i.status = 'pending'
               WHERE v.id = ? AND v.status = 'waiting' AND s.employee_id IS NULL""", (vacancy_id,),
        ).fetchone()
        if not vacancy:
            raise ValueError("这个缺口当前没有待回复的邀约。")
        if vacancy["invitee"] == employee_id:
            raise ValueError("当前邀约已发给你，可以直接回复同意或拒绝。")
        shift = self._window(vacancy)
        candidate = next(row for row in self._candidates(conn, shift, vacancy) if row["id"] == employee_id)
        if candidate["reasons"]:
            raise ValueError(f"无法顶班：{cover_blockers(candidate)}。")
        added = conn.execute(
            """INSERT INTO cover_volunteer(vacancy_id, employee_id) VALUES (?, ?)
               ON CONFLICT(vacancy_id, employee_id) DO UPDATE SET status = 'queued' WHERE status = 'invalid'""",
            (vacancy_id, employee_id),
        ).rowcount
        if added:
            self._log(conn, "volunteer", f"{candidate['name']}已加入主动顶班队列", vacancy_id, {
                "employee_id": employee_id,
            })
        return bool(added)

    def _advance_clock(self, conn, *, minutes=None, at=None, expected=None):
        before = self._now(conn)
        if expected is not None and before != expected:
            raise ValueError("演示时间已变化，请刷新后再推进。")
        if minutes is not None and at is None and type(minutes) is int and 1 <= minutes <= 10080:
            try:
                at = (datetime.fromisoformat(before) + timedelta(minutes=minutes)).isoformat(timespec="minutes")
            except OverflowError:
                raise ValueError("演示时间超出范围。") from None
        elif minutes is not None or not isinstance(at, str):
            raise ValueError("请推进 1–10080 分钟，或指定新的演示时间。")
        try:
            if datetime.fromisoformat(at).isoformat(timespec="minutes") != at:
                raise ValueError
        except ValueError:
            raise ValueError("请填写有效的门店本地日期和时间。") from None
        if at <= before:
            raise ValueError("演示时间只能向前推进。")
        while True:
            first = conn.execute(
                "SELECT MIN(expires_at) FROM invitation WHERE status = 'pending' AND expires_at <= ?", (at,)
            ).fetchone()[0]
            if first is None:
                break
            stamp = max(before, first)
            conn.execute("UPDATE demo_clock SET now_at = ? WHERE id = 1", (stamp,))
            rows = conn.execute(
                """SELECT i.id, i.employee_id, i.expires_at, i.vacancy_id, s.shift_id, v.start_at
                   FROM invitation i JOIN vacancy v ON v.id = i.vacancy_id JOIN slot s ON s.id = v.slot_id
                   WHERE i.status = 'pending' AND i.expires_at <= ? ORDER BY i.expires_at, i.id""", (stamp,)
            ).fetchall()
            for row in rows:
                start = row["start_at"] or self.shifts[row["shift_id"]]["start"]
                reason = "缺岗时段开始仍未回复" if stamp >= start else "超过回复截止时间"
                conn.execute("UPDATE invitation SET status = 'expired', note = ?, closed_at = ? WHERE id = ?",
                             (reason, stamp, row["id"]))
                self._log(conn, "expired", f"{self.employees[row['employee_id']]['name']}的邀约已超时", row["vacancy_id"],
                          {"reason": reason, "employee_id": row["employee_id"]})
            for shift_id in dict.fromkeys(row["shift_id"] for row in rows):
                self._refresh_open(conn, self.shifts[shift_id])
        conn.execute("UPDATE demo_clock SET now_at = ? WHERE id = 1", (at,))
        self._log(conn, "clock", "推进演示时间", detail={"before": before, "after": at})
        return at

    def _leave_target(self, shift_id, employee_id):
        shift = self.shifts.get(shift_id)
        if not shift or not shift.get("peak") or employee_id not in self.employees:
            raise ValueError("请选择演示高峰班段和有效员工。")
        return shift

    def _leave_window(self, conn, shift_id, employee_id, window):
        shift = self._leave_target(shift_id, employee_id)
        if window:
            start, end = window
            if not shift["start"] <= start < end <= shift["end"]:
                raise ValueError("请假起止时间必须在同一个高峰班次内。")
            shift = {**shift, "start": start, "end": end}
        if shift["start"] < self._now(conn):
            raise ValueError("该请假时段已开始，请选择尚未开始的时段。")
        return shift

    def _assigned_roles(self, conn, shift, employee_id):
        rows = conn.execute("SELECT * FROM slot WHERE shift_id = ? AND employee_id = ? ORDER BY id",
                            (shift["id"], employee_id))
        assigned = []
        for row in rows:
            window = self._window(row)
            if overlaps(window["start"], window["end"], shift):
                assigned.append({**dict(row), "start": window["start"], "end": window["end"]})
        return assigned

    def preview_leave(self, shift_id, employee_id, *, window=None):
        """Capture the affected slots without changing the roster."""
        with self._connect() as conn:
            return self._preview_leave(conn, shift_id, employee_id, window)

    def _preview_leave(self, conn, shift_id, employee_id, window=None):
        shift = self._leave_window(conn, shift_id, employee_id, window)
        assigned = self._assigned_roles(conn, shift, employee_id)
        return {
            "shift_id": shift_id, "employee_id": employee_id, "name": self.employees[employee_id]["name"],
            "start": shift["start"], "end": shift["end"],
            "expected_slots": [row["id"] for row in assigned],
            "roles": [ROLES[row["role"]] for row in assigned],
        }

    def record_leave(self, shift_id, employee_id, note="", *, expected_slots=None, window=None):
        with self._connect("BEGIN IMMEDIATE") as conn:
            return self._record_leave(conn, shift_id, employee_id, note, expected_slots, window)

    def _record_leave(self, conn, shift_id, employee_id, note, expected_slots, window=None):
        shift = self._leave_window(conn, shift_id, employee_id, window)
        name = self.employees[employee_id]["name"]
        leave = conn.execute("SELECT id FROM leave_event WHERE shift_id = ? AND employee_id = ?",
                             (shift_id, employee_id)).fetchone()
        if leave:
            periods = conn.execute("SELECT * FROM leave_period WHERE leave_id = ?", (leave["id"],)).fetchall()
            if not periods or any(row["start_at"] == shift["start"] and row["end_at"] == shift["end"] for row in periods):
                return f"{name}在该时段的请假已登记。"
            if any(overlaps(row["start_at"], row["end_at"], shift) for row in periods):
                raise ValueError("该时段与已登记的请假重叠，请只提交剩余需要请假的时段。")
        assigned = self._assigned_roles(conn, shift, employee_id)
        if expected_slots is not None:
            if [row["id"] for row in assigned] != expected_slots:
                raise ValueError("班表已变化，请重新预览后确认请假。")
        leave_id = leave["id"] if leave else conn.execute(
            "INSERT INTO leave_event(shift_id, employee_id, note) VALUES (?, ?, ?)",
            (shift_id, employee_id, note.strip()),
        ).lastrowid
        conn.execute("INSERT INTO leave_period VALUES (?, ?, ?, ?)", (leave_id, shift["start"], shift["end"], note.strip()))
        self._log(conn, "leave", f"{name}的请假已登记", detail={
            "shift": shift_id, "note": note.strip(), "start": shift["start"], "end": shift["end"],
        })
        parent = self.shifts[shift_id]
        baseline = self._snapshot(conn, parent)
        weekly = self._weekly(conn, employee_id, shift)
        for person in assigned:
            start, end = max(person["start"], shift["start"]), min(person["end"], shift["end"])
            conn.executemany(
                "INSERT INTO slot(shift_id, role, employee_id, start_at, end_at) VALUES (?, ?, ?, ?, ?)",
                [(shift_id, person["role"], employee_id, left, right)
                 for left, right in ((person["start"], start), (end, person["end"])) if left < right],
            )
            conn.execute("UPDATE slot SET employee_id = NULL, start_at = ?, end_at = ? WHERE id = ?",
                         (start, end, person["id"]))
            original_cost = pay_cents(self.employees[employee_id], minutes_between(start, end))
            vacancy = conn.execute(
                """INSERT INTO vacancy(slot_id, leave_id, baseline, departed_minutes, start_at, end_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (person["id"], leave_id, json.dumps({**baseline, "vacated_cost_cents": original_cost}, ensure_ascii=False),
                 weekly, start, end),
            )
            self._log(conn, "vacancy", f"缺少 1 名{ROLES[person['role']]}", vacancy.lastrowid)
        self._refresh_open(conn, parent)
        return f"已登记{name}的请假。"

    def reply(self, invitation_id, accepted, note=""):
        with self._connect("BEGIN IMMEDIATE") as conn:
            return self._reply(conn, invitation_id, accepted, note)

    def _reply(self, conn, invitation_id, accepted, note):
        entry = conn.execute(
            """SELECT v.*, i.status AS invitation_status, i.employee_id, i.expires_at,
                      s.shift_id, s.role, s.employee_id AS assigned, l.employee_id AS departed
               FROM invitation i JOIN vacancy v ON v.id = i.vacancy_id
               JOIN slot s ON s.id = v.slot_id JOIN leave_event l ON l.id = v.leave_id WHERE i.id = ?""",
            (invitation_id,),
        ).fetchone()
        if not entry:
            raise ValueError("找不到这条邀请。")
        current_result = {
            "accepted": "这条邀请已同意，班表已保存。", "declined": "这条邀请已记录为拒绝。",
            "invalid": "这条邀请已失效，请查看当前候补。", "expired": "这条邀请已超时。",
        }
        if entry["invitation_status"] != "pending":
            return current_result[entry["invitation_status"]]
        if entry["status"] != "waiting" or entry["assigned"] is not None:
            return current_result["invalid"]

        parent = self.shifts[entry["shift_id"]]
        shift = self._window(entry, parent)
        now = self._now(conn)
        if now >= entry["expires_at"]:
            return current_result["expired"]
        vacancy_id = entry["id"]
        employee_id = entry["employee_id"]
        name = self.employees[employee_id]["name"]
        if not accepted:
            conn.execute("UPDATE invitation SET status = 'declined', note = ?, closed_at = ? WHERE id = ?",
                         (note.strip(), now, invitation_id))
            self._log(conn, "declined", f"{name}拒绝接班", vacancy_id, {"reason": note.strip()})
            self._refresh_open(conn, parent)
            return current_result["declined"]

        ranking = self._candidates(conn, shift, entry)
        candidate = next(row for row in ranking if row["id"] == employee_id)
        if candidate["reasons"]:
            self._refresh_open(conn, parent)
            return current_result["invalid"]

        self._assign(conn, shift, entry, invitation_id, candidate, ranking)
        self._refresh_open(conn, parent)
        return current_result["accepted"]

    def _assign(self, conn, shift, vacancy, invitation_id, candidate, ranking, *, automatic=False):
        vacancy_id = vacancy["id"]
        employee_id, name = candidate["id"], candidate["name"]
        conn.execute("UPDATE slot SET employee_id = ? WHERE id = ?", (employee_id, vacancy["slot_id"]))
        now = self._now(conn)
        conn.execute("UPDATE invitation SET status = 'accepted', closed_at = ? WHERE id = ?", (now, invitation_id))
        invited_at = conn.execute("SELECT invited_at FROM invitation WHERE id = ?", (invitation_id,)).fetchone()[0]
        conn.execute(
            """UPDATE cover_volunteer SET status = CASE WHEN employee_id = ? THEN 'assigned' ELSE 'closed' END
               WHERE vacancy_id = ? AND status = 'queued'""", (employee_id, vacancy_id),
        )
        result = "主动顶班，已复核并写入班表" if automatic else "同意接班，已复核并写入班表"
        self._log(conn, "accepted", f"{name}{result}", vacancy_id, ranking)
        order = {
            "store": self.rules["store"], "start": shift["start"], "end": shift["end"],
            "vacancy_id": vacancy_id, "invitation_id": invitation_id,
            "confirmed_at": self._event_time(conn).isoformat(timespec="seconds"),
            "invited_at": invited_at, "replied_at": now, "reply_wait_minutes": minutes_between(invited_at, now),
            "role": vacancy["role"], "source": "volunteer" if automatic else "invitation",
            "before": json.loads(vacancy["baseline"]), "after": self._snapshot(conn, self.shifts[shift["id"]]),
            "weekly": [
                {"name": self.employees[vacancy["departed"]]["name"], "before": vacancy["departed_minutes"],
                 "after": self._weekly(conn, vacancy["departed"], shift)},
                {"name": name, "before": candidate["current_minutes"], "after": candidate["projected_minutes"]},
            ],
            "candidate": candidate,
        }
        conn.execute(
            "UPDATE vacancy SET status = 'filled', change_order = ? WHERE id = ?",
            (json.dumps(order, ensure_ascii=False), vacancy_id),
        )

    def decide(self, vacancy_id, approved, plan="borrow"):
        with self._connect("BEGIN IMMEDIATE") as conn:
            return self._decide(conn, vacancy_id, approved, plan)

    def _decide(self, conn, vacancy_id, approved, plan):
        if approved and plan not in APPROVAL_PLANS:
            raise ValueError("请选择有效的应急预案。")
        status = "approved" if approved else "denied"
        changed = conn.execute(
            "UPDATE vacancy SET status = ? WHERE id = ? AND status = 'manager'", (status, vacancy_id)
        )
        if changed.rowcount:
            message = (
                f"店长已批准「{APPROVAL_PLANS[plan]['title']}」，缺口仍待补"
                if approved else "店长驳回应急预案，缺口仍待处理"
            )
            self._log(conn, status, message, vacancy_id, {"plan": plan} if approved else None)
            return message
        return "该预案已处理或不在待审批状态。"

    def board(self, shift_id):
        with self._connect("BEGIN") as conn:
            return self._board(conn, shift_id)

    def _board(self, conn, shift_id):
        shift = self.shifts.get(shift_id)
        audit = [dict(row) for row in conn.execute("SELECT * FROM audit ORDER BY id DESC")]
        if shift is None:
            return {"current": {"team": [], "cost_cents": 0, "staff_minutes": 0},
                    "cases": [], "weekly": {}, "audit": audit, "coverage": {}}
        cases = []
        for row in conn.execute(
            """SELECT v.*, s.role, l.employee_id AS departed, COALESCE(p.note, l.note) AS note FROM vacancy v
               JOIN slot s ON s.id = v.slot_id JOIN leave_event l ON l.id = v.leave_id
               LEFT JOIN leave_period p ON p.leave_id = l.id AND p.start_at <= v.start_at AND v.end_at <= p.end_at
               WHERE s.shift_id = ? ORDER BY v.id DESC""",
            (shift_id,),
        ):
            case = dict(row)
            window = self._window(row, shift)
            case["start"], case["end"] = window["start"], window["end"]
            case["baseline"] = json.loads(row["baseline"])
            case["change_order"] = json.loads(row["change_order"]) if row["change_order"] else None
            case["invitations"] = [dict(invite) for invite in conn.execute(
                "SELECT * FROM invitation WHERE vacancy_id = ? ORDER BY id", (row["id"],)
            )]
            case["volunteers"] = [dict(person) for person in conn.execute(
                "SELECT employee_id, status FROM cover_volunteer WHERE vacancy_id = ? ORDER BY employee_id",
                (row["id"],),
            )]
            last_ranking = conn.execute(
                "SELECT detail FROM audit WHERE vacancy_id = ? AND kind IN ('ranking', 'accepted') ORDER BY id DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            case["ranking"] = json.loads(last_ranking["detail"]) if last_ranking else []
            plan = conn.execute(
                "SELECT detail FROM audit WHERE vacancy_id = ? AND kind = 'escalate'", (row["id"],)
            ).fetchone()
            case["contingency"] = json.loads(plan["detail"]) if plan and plan["detail"] else None
            case["approved_plan"] = None
            if row["status"] == "approved":
                approval = conn.execute(
                    "SELECT detail FROM audit WHERE vacancy_id = ? AND kind = 'approved' ORDER BY id DESC LIMIT 1",
                    (row["id"],),
                ).fetchone()
                # Older approvals had only one option and stored no plan key.
                case["approved_plan"] = json.loads(approval["detail"])["plan"] if approval and approval["detail"] else "borrow"
            cases.append(case)
        current = self._snapshot(conn, shift)
        team = current["team"]
        boundaries = sorted({shift["start"], *(row["start"] for row in team), *(row["end"] for row in team)})
        coverage = {
            role: min(sum(1 for row in team if row["employee_id"] and row["role"] == role
                          and row["start"] <= point < row["end"]) for point in boundaries if point < shift["end"])
            for role in self.rules["peak_staffing"]
        }
        return {
            "current": current, "cases": cases, "coverage": coverage,
            "weekly": {employee_id: self._weekly(conn, employee_id, shift) for employee_id in self.employees},
            "audit": audit,
        }
