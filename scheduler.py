import json
import os
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from fractions import Fraction
from pathlib import Path


ROOT = Path(__file__).resolve().parent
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


def pay_cents(employee, minutes):
    return (employee["hourly_rate"] * 100 * minutes + 30) // 60


class Scheduler:
    def __init__(self, database, data_dir=ROOT / "data"):
        self.database = Path(database)
        self.rules = read_json(data_dir / "rules.json")
        self.employees = {row["id"]: row for row in read_json(data_dir / "employees.json")}
        self.shifts = {row["id"]: row for row in read_json(data_dir / "schedule.json")}
        self.peaks = [shift for shift in self.shifts.values() if shift.get("peak")]
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM slot LIMIT 1").fetchone():
                self._seed(conn)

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
        for shift in self.shifts.values():
            staff = shift["assignments"]
            if shift.get("peak"):
                counts = Counter({role: len(people) for role, people in staff.items()})
                if counts != Counter(self.rules["peak_staffing"]):
                    raise ValueError("样例高峰班段岗位数应与最低配置一致。")
            conn.executemany(
                "INSERT INTO slot(shift_id, role, employee_id) VALUES (?, ?, ?)",
                [(shift["id"], role, person) for role, people in staff.items() for person in people],
            )

    def _log(self, conn, kind, message, vacancy_id=None, detail=None):
        conn.execute(
            "INSERT INTO audit (vacancy_id, kind, message, detail) VALUES (?, ?, ?, ?)",
            (vacancy_id, kind, message, json.dumps(detail, ensure_ascii=False) if detail is not None else None),
        )

    def _weekly(self, conn, employee_id, shift):
        start_day = datetime.fromisoformat(shift["start"]).date()
        monday = datetime.combine(start_day - timedelta(days=start_day.weekday()), time.min)
        week_start = monday.isoformat(timespec="minutes")
        week_end = (monday + timedelta(days=7)).isoformat(timespec="minutes")
        assigned = conn.execute("SELECT shift_id FROM slot WHERE employee_id = ?", (employee_id,))
        total = 0
        for row in assigned:
            assigned_shift = self.shifts[row["shift_id"]]
            start = max(week_start, assigned_shift["start"])
            end = min(week_end, assigned_shift["end"])
            if start < end:
                total += minutes_between(start, end)
        return total

    def _snapshot(self, conn, shift):
        team = []
        duration = shift_minutes(shift)
        for row in conn.execute("SELECT * FROM slot WHERE shift_id = ? ORDER BY id", (shift["id"],)):
            employee = self.employees.get(row["employee_id"])
            team.append({
                "slot_id": row["id"], "role": row["role"], "employee_id": row["employee_id"],
                "name": employee["name"] if employee else None,
                "cost_cents": pay_cents(employee, duration) if employee else 0,
            })
        return {
            "team": team,
            "cost_cents": sum(person["cost_cents"] for person in team),
            "staff_minutes": duration * sum(bool(person["employee_id"]) for person in team),
        }

    def _candidates(self, conn, shift, role):
        shift_id = shift["id"]
        unavailable = {row["employee_id"] for row in conn.execute(
            "SELECT employee_id FROM leave_event WHERE shift_id = ?", (shift_id,)
        )}
        refused = {row["employee_id"] for row in conn.execute(
            """SELECT i.employee_id FROM invitation i JOIN vacancy v ON v.id = i.vacancy_id
               JOIN slot s ON s.id = v.slot_id WHERE s.shift_id = ? AND i.status = 'declined'""",
            (shift_id,),
        )}
        busy = set()
        for row in conn.execute("SELECT shift_id, employee_id FROM slot WHERE employee_id IS NOT NULL"):
            other = self.shifts[row["shift_id"]]
            if other["start"] < shift["end"] and shift["start"] < other["end"]:
                busy.add(row["employee_id"])

        duration = shift_minutes(shift)
        results = []
        for employee_id, employee in self.employees.items():
            cap = self.rules["weekly_max_minutes"][employee["type"]]
            current = self._weekly(conn, employee_id, shift)
            projected = current + duration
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
                reasons.append("已拒绝该班段")
            if projected > cap:
                reasons.append(f"补班后 {projected / 60:g} 小时，超过上限 {cap / 60:g} 小时")
            results.append({
                "id": employee_id, "name": employee["name"], "current_minutes": current,
                "projected_minutes": projected, "cap_minutes": cap,
                "cost_cents": pay_cents(employee, duration), "reasons": reasons,
            })
        return sorted(results, key=lambda row: (
            bool(row["reasons"]), row["cost_cents"],
            Fraction(row["current_minutes"], row["cap_minutes"]), row["id"],
        ))

    def _advance(self, conn, shift, vacancy):
        vacancy_id = vacancy["id"]
        ranking = self._candidates(conn, shift, vacancy["role"])
        passed = {row["id"]: row for row in ranking if not row["reasons"]}
        self._log(conn, "ranking", "校验并排序候补", vacancy_id, ranking)
        pending = conn.execute(
            "SELECT * FROM invitation WHERE vacancy_id = ? AND status = 'pending'", (vacancy_id,)
        ).fetchone()
        if pending and pending["employee_id"] in passed:
            return
        if pending:
            conn.execute(
                "UPDATE invitation SET status = 'invalid', note = ? WHERE id = ?",
                ("班表或可用状态已变化", pending["id"]),
            )
            self._log(conn, "invalid", f"{self.employees[pending['employee_id']]['name']}的邀请已失效", vacancy_id)
        if passed:
            candidate = next(iter(passed.values()))
            invitation = conn.execute(
                "INSERT INTO invitation(vacancy_id, employee_id) VALUES (?, ?)", (vacancy_id, candidate["id"])
            )
            conn.execute("UPDATE vacancy SET status = 'waiting' WHERE id = ?", (vacancy_id,))
            self._log(conn, "invite", f"模拟邀请 {candidate['name']} 接班", vacancy_id, {
                "invitation_id": invitation.lastrowid, "employee_id": candidate["id"],
            })
        else:
            conn.execute("UPDATE vacancy SET status = 'manager' WHERE id = ?", (vacancy_id,))
            plan = {
                "role": vacancy["role"], "start": shift["start"], "end": shift["end"],
                "options": list(APPROVAL_PLANS),
                "fallback": "开班前仍无人可补时，推迟该班段营业。",
            }
            self._log(conn, "escalate", "候补已用尽，生成应急预案并提交店长审批", vacancy_id, plan)

    def _refresh_open(self, conn, shift):
        rows = conn.execute(
            """SELECT v.*, s.role FROM vacancy v JOIN slot s ON s.id = v.slot_id
               WHERE s.shift_id = ? AND v.status IN ('searching', 'waiting')
               ORDER BY CASE s.role WHEN 'senior' THEN 0 ELSE 1 END, v.id""",
            (shift["id"],),
        ).fetchall()
        for row in rows:
            self._advance(conn, shift, row)

    def _leave_target(self, shift_id, employee_id):
        shift = self.shifts.get(shift_id)
        if not shift or not shift.get("peak") or employee_id not in self.employees:
            raise ValueError("请选择演示高峰班段和有效员工。")
        return shift

    def _assigned_roles(self, conn, shift_id, employee_id):
        return conn.execute(
            "SELECT id, role FROM slot WHERE shift_id = ? AND employee_id = ? ORDER BY id",
            (shift_id, employee_id),
        ).fetchall()

    def preview_leave(self, shift_id, employee_id):
        """Capture the affected slots without changing the roster."""
        with self._connect() as conn:
            return self._preview_leave(conn, shift_id, employee_id)

    def _preview_leave(self, conn, shift_id, employee_id):
        shift = self._leave_target(shift_id, employee_id)
        assigned = self._assigned_roles(conn, shift_id, employee_id)
        return {
            "shift_id": shift_id, "employee_id": employee_id, "name": self.employees[employee_id]["name"],
            "start": shift["start"], "end": shift["end"],
            "expected_slots": [row["id"] for row in assigned],
            "roles": [ROLES[row["role"]] for row in assigned],
        }

    def record_leave(self, shift_id, employee_id, note="", *, expected_slots=None):
        with self._connect("BEGIN IMMEDIATE") as conn:
            return self._record_leave(conn, shift_id, employee_id, note, expected_slots)

    def _record_leave(self, conn, shift_id, employee_id, note, expected_slots):
        shift = self._leave_target(shift_id, employee_id)
        name = self.employees[employee_id]["name"]
        if conn.execute(
            "SELECT 1 FROM leave_event WHERE shift_id = ? AND employee_id = ?", (shift_id, employee_id)
        ).fetchone():
            return f"{name}在该班段的请假已登记。"
        if expected_slots is not None:
            assigned = [row["id"] for row in self._assigned_roles(conn, shift_id, employee_id)]
            if assigned != expected_slots:
                raise ValueError("班表已变化，请重新预览后确认请假。")
        result = conn.execute(
            "INSERT INTO leave_event(shift_id, employee_id, note) VALUES (?, ?, ?)",
            (shift_id, employee_id, note.strip()),
        )
        self._log(conn, "leave", f"{name}的请假已登记", detail={"shift": shift_id, "note": note.strip()})
        baseline = self._snapshot(conn, shift)
        for person in baseline["team"]:
            if person["employee_id"] == employee_id:
                weekly = self._weekly(conn, employee_id, shift)
                conn.execute("UPDATE slot SET employee_id = NULL WHERE id = ?", (person["slot_id"],))
                vacancy = conn.execute(
                    "INSERT INTO vacancy(slot_id, leave_id, baseline, departed_minutes) VALUES (?, ?, ?, ?)",
                    (person["slot_id"], result.lastrowid, json.dumps(baseline, ensure_ascii=False), weekly),
                )
                self._log(conn, "vacancy", f"缺少 1 名{ROLES[person['role']]}", vacancy.lastrowid)
        self._refresh_open(conn, shift)
        return f"已登记{name}的请假。"

    def reply(self, invitation_id, accepted, note=""):
        with self._connect("BEGIN IMMEDIATE") as conn:
            return self._reply(conn, invitation_id, accepted, note)

    def _reply(self, conn, invitation_id, accepted, note):
        entry = conn.execute(
            """SELECT i.*, v.baseline, v.departed_minutes, v.slot_id, v.status AS vacancy_status,
                      s.shift_id, s.role, s.employee_id AS assigned, l.employee_id AS departed
               FROM invitation i JOIN vacancy v ON v.id = i.vacancy_id
               JOIN slot s ON s.id = v.slot_id JOIN leave_event l ON l.id = v.leave_id WHERE i.id = ?""",
            (invitation_id,),
        ).fetchone()
        if not entry:
            raise ValueError("找不到这条邀请。")
        current_result = {
            "accepted": "这条邀请已同意，班表已保存。", "declined": "这条邀请已记录为拒绝。",
            "invalid": "这条邀请已失效，请查看当前候补。",
        }
        if entry["status"] != "pending":
            return current_result[entry["status"]]
        if entry["vacancy_status"] != "waiting" or entry["assigned"] is not None:
            return current_result["invalid"]

        shift = self.shifts[entry["shift_id"]]
        vacancy_id = entry["vacancy_id"]
        employee_id = entry["employee_id"]
        name = self.employees[employee_id]["name"]
        if not accepted:
            conn.execute("UPDATE invitation SET status = 'declined', note = ? WHERE id = ?", (note.strip(), invitation_id))
            self._log(conn, "declined", f"{name}拒绝接班", vacancy_id, {"reason": note.strip()})
            self._refresh_open(conn, shift)
            return current_result["declined"]

        ranking = self._candidates(conn, shift, entry["role"])
        candidate = next(row for row in ranking if row["id"] == employee_id)
        if candidate["reasons"]:
            self._refresh_open(conn, shift)
            return current_result["invalid"]

        conn.execute("UPDATE slot SET employee_id = ? WHERE id = ?", (employee_id, entry["slot_id"]))
        conn.execute("UPDATE invitation SET status = 'accepted' WHERE id = ?", (invitation_id,))
        self._log(conn, "accepted", f"{name}同意接班，已复核并写入班表", vacancy_id, ranking)
        order = {
            "store": self.rules["store"], "start": shift["start"], "end": shift["end"],
            "vacancy_id": vacancy_id, "invitation_id": invitation_id,
            "confirmed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "role": entry["role"], "before": json.loads(entry["baseline"]), "after": self._snapshot(conn, shift),
            "weekly": [
                {"name": self.employees[entry["departed"]]["name"], "before": entry["departed_minutes"],
                 "after": self._weekly(conn, entry["departed"], shift)},
                {"name": name, "before": candidate["current_minutes"], "after": candidate["projected_minutes"]},
            ],
            "candidate": candidate,
        }
        conn.execute(
            "UPDATE vacancy SET status = 'filled', change_order = ? WHERE id = ?",
            (json.dumps(order, ensure_ascii=False), vacancy_id),
        )
        self._refresh_open(conn, shift)
        return current_result["accepted"]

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
        shift = self.shifts[shift_id]
        cases = []
        for row in conn.execute(
            """SELECT v.*, s.role, l.employee_id AS departed, l.note FROM vacancy v
               JOIN slot s ON s.id = v.slot_id JOIN leave_event l ON l.id = v.leave_id
               WHERE s.shift_id = ? ORDER BY v.id DESC""",
            (shift_id,),
        ):
            case = dict(row)
            case["baseline"] = json.loads(row["baseline"])
            case["change_order"] = json.loads(row["change_order"]) if row["change_order"] else None
            case["invitations"] = [dict(invite) for invite in conn.execute(
                "SELECT * FROM invitation WHERE vacancy_id = ? ORDER BY id", (row["id"],)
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
        return {
            "current": self._snapshot(conn, shift), "cases": cases,
            "weekly": {employee_id: self._weekly(conn, employee_id, shift) for employee_id in self.employees},
            "audit": [dict(row) for row in conn.execute("SELECT * FROM audit ORDER BY id DESC")],
        }
