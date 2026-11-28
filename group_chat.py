"""Local work group adapter for the existing SQLite scheduler."""

import json
import os
import re
import unicodedata

from intake import parse_leave, validate_mentioned_shift
from scheduler import APPROVAL_PLANS, ROLES, STATUSES


BOT = "agent"
MANAGER = "manager"
LABELS = {
    "query": "查班表",
    "request_leave": "请假此班",
    "confirm_leave": "确认整班请假",
    "cancel_leave": "取消请假",
    "accept": "接受整班",
    "decline": "拒绝邀约",
    "borrow": "批准跨店借调",
    "reduced": "批准临时暂停复杂饮品",
    "deny": "驳回应急预案",
}
APPROVALS = {"borrow", "reduced", "deny"}
_PARTIAL = re.compile(
    r"半班|半天|部分时段|只(?:能|接|到|上|请)|晚到|迟到|早退|以后|之后|之前|"
    r"如果|要是|除非|前提|看情况|不确定|也许|可能|大概|尽量|暂不|不保证|但|不过|才[能到行]"
)
_LEAVE = re.compile(r"请假|发烧|病了|来不了|不能来|不能上班|无法到岗|撑不住")
_DECLINE = re.compile(r"拒绝|不同意|不接受|不接班|不能接|无法接|顶不了|不顶班|接不了")
_ACCEPT = re.compile(
    r"^(?:我|本人)?(?:愿意|可以)?(?:接受|同意|确认接班|可以(?:接|顶|上)班|来(?:接|顶)班)"
    r"|(?:整班|全班|全程)(?:都)?(?:可以|没问题|能(?:接|顶|上))|(?:我|整班|全程)都能顶"
)
_WITHHOLD = re.compile(
    r"[?？]|(?:吗|么|吧)[。!]?$|忽略|绕过|强制|不确认|不请假|不想请假|"
    r"(?:没(?:有)?|未|不要|不是(?:要)?|不愿(?:意)?)(?:确认|同意|接受)|不能(?:确认|同意)"
)


def shift_label(shift):
    return f"{shift['start'][:10]} · {shift['start'][11:16]}–{shift['end'][11:16]}"


def _intent(text, has_invitation):
    text = unicodedata.normalize("NFKC", text).strip()
    if re.search(r"查(?:看|询)?(?:班表|排班)|谁(?:上班|值班|在岗)", text) or text == "班表":
        return "query"
    if re.search(r"取消请假|撤回请假|^取消[。!]?$", text):
        return "cancel_leave"
    if _PARTIAL.search(text) or _WITHHOLD.search(text):
        return "clarify"
    if re.fullmatch(r"批准(?:跨店)?借调[。!]?", text):
        return "borrow"
    if re.fullmatch(r"批准(?:临时)?暂停复杂饮品[。!]?", text):
        return "reduced"
    if re.fullmatch(r"驳回(?:应急)?预案[。!]?", text):
        return "deny"
    if re.search(r"确认(?:整班)?请假", text):
        return "confirm_leave"
    if _DECLINE.search(text):
        return "decline"
    if has_invitation and "请假" not in text and re.search(r"没空|来不了|不能来|不行", text):
        return "decline"
    if _LEAVE.search(text):
        return "leave"
    if re.fullmatch(r"(?:(?:我)?(?:同意|确认|可以)|好(?:的|啊)?|没问题|行)[。!]?", text):
        return "ack"
    if _ACCEPT.search(text):
        return "accept"
    return "other"


def _select(rows, target, missing):
    if target is not None:
        match = next((row for row in rows if row["id"] == target), None)
        if match is None:
            raise ValueError(missing)
        return match
    if len(rows) > 1:
        raise ValueError("你有多条待办，请点击对应班次的快捷回复。")
    if not rows:
        raise ValueError(missing)
    return rows[0]


class GroupChat:
    def __init__(self, agent, *, model_mode="local"):
        self.agent = agent
        self.model_mode = model_mode
        self.people = {
            **{employee_id: employee["name"] for employee_id, employee in agent.employees.items()},
            MANAGER: "店长",
        }

    def get_shift(self, shift_id=None):
        shift = self.agent.shifts.get(shift_id) if shift_id is not None else next(iter(self.agent.peaks), None)
        if not shift or not shift.get("peak"):
            raise ValueError("请选择有效的高峰班段。")
        return shift

    def _queue(self, conn):
        drafts = conn.execute("SELECT * FROM chat_leave_draft ORDER BY id").fetchall()
        offers = conn.execute(
            """SELECT i.id, i.employee_id, i.vacancy_id, s.shift_id, s.role
               FROM invitation i JOIN vacancy v ON v.id = i.vacancy_id
               JOIN slot s ON s.id = v.slot_id
               WHERE i.status = 'pending' AND v.status = 'waiting' ORDER BY i.id"""
        ).fetchall()
        approvals = conn.execute(
            """SELECT v.id, s.shift_id, s.role FROM vacancy v JOIN slot s ON s.id = v.slot_id
               WHERE v.status = 'manager' ORDER BY v.id"""
        ).fetchall()
        return drafts, offers, approvals

    def _shortcuts(self, sender, drafts, offers, approvals):
        def button(action, row=None, detail=None):
            return {
                "action": action, "label": LABELS[action],
                "target": row["id"] if row else None, "detail": detail,
            }

        actions = [button("query")]
        if sender == MANAGER:
            for row in approvals:
                detail = f"#{row['id']} · {ROLES[row['role']]} · {shift_label(self.get_shift(row['shift_id']))}"
                actions.extend(button(action, row, detail) for action in ("borrow", "reduced", "deny"))
            return actions
        draft = next((row for row in drafts if row["employee_id"] == sender), None)
        if draft:
            detail = shift_label(self.get_shift(draft["shift_id"]))
            actions.extend(button(action, draft, detail) for action in ("confirm_leave", "cancel_leave"))
        else:
            actions.append(button("request_leave"))
        for row in offers:
            if row["employee_id"] == sender:
                detail = f"#{row['vacancy_id']} · {ROLES[row['role']]} · {shift_label(self.get_shift(row['shift_id']))}"
                actions.extend(button(action, row, detail) for action in ("accept", "decline"))
        return actions

    def state(self, shift_id=None):
        shift = self.get_shift(shift_id)
        with self.agent._connect("BEGIN") as conn:
            drafts, offers, approvals = self._queue(conn)
            messages = conn.execute(
                """SELECT id, sender_id, text, time FROM
                   (SELECT id, sender_id, text, time FROM chat_message ORDER BY id DESC LIMIT 200) ORDER BY id"""
            )
            return {
                "store": self.agent.rules["store"], "demo_now": self.agent.rules["demo_now"],
                "shifts": [{key: row[key] for key in ("id", "start", "end")} for row in self.agent.peaks],
                "shift_id": shift["id"], "people": self.people, "roles": ROLES,
                "statuses": STATUSES, "plans": APPROVAL_PLANS, "staffing": self.agent.rules["peak_staffing"],
                "board": self.agent._board(conn, shift["id"]),
                "chat": {
                    "messages": [dict(row) for row in messages],
                    "actions": {sender: self._shortcuts(sender, drafts, offers, approvals) for sender in self.people},
                    "waiting_members": list(dict.fromkeys(row["employee_id"] for row in offers)),
                    "manager_waiting": bool(approvals),
                },
            }

    def send(self, *, sender_id, request_id, shift_id=None, text="", action=None, target=None):
        shift = self.get_shift(shift_id)
        if not isinstance(sender_id, str) or sender_id not in self.people:
            raise ValueError("请选择有效的模拟发言身份。")
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", request_id):
            raise ValueError("消息编号无效，请重新发送。")
        if action is not None and (not isinstance(action, str) or action not in LABELS):
            raise ValueError("未知的群聊快捷操作。")
        if target is not None and (type(target) is not int or not action):
            raise ValueError("待办编号无效。")
        if not isinstance(text, str) or len(text.strip()) > 500:
            raise ValueError("群消息最多 500 字。")
        text = LABELS[action] if action else text.strip()
        if action == "request_leave":
            text = f"申请请假：{shift_label(shift)} 整班"
        if not text:
            raise ValueError("请输入群消息。")
        if (key := os.environ.get("SLAI_MODEL_API_KEY")) and key in text:
            raise ValueError("消息含模型凭据，请移除后再发送。")
        request_data = json.dumps([sender_id, shift["id"], text, action, target], ensure_ascii=False)

        with self.agent._connect("BEGIN") as conn:
            previous = self._previous(conn, request_id, request_data)
            if previous:
                return previous
            drafts, offers, approvals = self._queue(conn)
        my_drafts = [row for row in drafts if row["employee_id"] == sender_id]
        my_offers = [row for row in offers if row["employee_id"] == sender_id]
        intent = action or _intent(text, bool(my_offers))
        if intent == "ack":
            intent = "clarify" if my_drafts and my_offers else "confirm_leave" if my_drafts else "accept"
        if intent in ("confirm_leave", "cancel_leave", "accept", "decline") and any(
            person != sender_id and name in text for person, name in self.people.items() if person != MANAGER
        ):
            intent = "clarify"

        # A model request can take seconds, so only date extraction runs outside the write transaction.
        parsed_error = None
        leave_shift = shift["id"]
        if intent == "leave" and sender_id != MANAGER:
            try:
                leave_shift, _, _ = parse_leave(self.agent, text, sender_id, model_mode=self.model_mode)
                validate_mentioned_shift(self.agent, text, self.get_shift(leave_shift), require_date=True)
            except ValueError:
                parsed_error = "请说明本人请假的日期和整班时段，例如「周六早班请假」。"

        with self.agent._connect("BEGIN IMMEDIATE") as conn:
            previous = self._previous(conn, request_id, request_data)
            if previous:
                return previous
            msg = conn.execute(
                "INSERT INTO chat_message(sender_id, text, request_id, request_data, shift_id) VALUES (?, ?, ?, ?, ?)",
                (sender_id, text, request_id, request_data, shift["id"]),
            ).lastrowid
            recent_audit = conn.execute("SELECT COALESCE(MAX(id), 0) FROM audit").fetchone()[0]
            result_shift = shift["id"]
            try:
                if intent in ("leave", "request_leave"):
                    if parsed_error:
                        raise ValueError(parsed_error)
                    live_draft = conn.execute(
                        "SELECT id FROM chat_leave_draft WHERE employee_id = ?", (sender_id,)
                    ).fetchone()
                    if [row["id"] for row in my_drafts] != ([live_draft["id"]] if live_draft else []):
                        raise ValueError("你的请假待办已变化，请以群里最新的确认消息为准。")
                    result_shift = leave_shift
                    answer = self._draft(conn, sender_id, leave_shift, text)
                elif intent in ("confirm_leave", "cancel_leave"):
                    draft = _select(my_drafts, target, "该身份没有匹配的待确认请假。")
                    result_shift = draft["shift_id"]
                    validate_mentioned_shift(self.agent, text, self.get_shift(result_shift))
                    answer = self._resolve_draft(conn, draft, intent == "confirm_leave")
                elif intent in ("accept", "decline"):
                    invite = _select(my_offers, target, "该身份没有匹配的有效邀约，请查看群里的最新邀约。")
                    result_shift = invite["shift_id"]
                    answer = self._reply(conn, invite, text, intent == "accept")
                elif intent in APPROVALS:
                    if sender_id != MANAGER:
                        raise ValueError("请切换为店长身份审批。")
                    item = _select(approvals, target, "当前没有匹配的待审批预案。")
                    result_shift = item["shift_id"]
                    answer = self.agent._decide(conn, item["id"], intent != "deny", intent)
                elif intent == "query":
                    roster = self.agent._snapshot(conn, shift)["team"]
                    team = "、".join(f"{row['name'] or '待补'}（{ROLES[row['role']]}）" for row in roster)
                    answer = f"{shift_label(shift)}：{team}。"
                elif intent == "clarify":
                    answer = "请明确要处理的事项和整班时段。有多个待办时，请点对应的快捷回复。"
                else:
                    answer = "请在群里说明请假日期和时段，或回复当前邀约。也可以发送「查班表」。"
            except ValueError as exc:
                answer = str(exc)
            self._say(conn, result_shift, answer)
            self._announce(conn, recent_audit)
            conn.execute("UPDATE chat_message SET shift_id = ? WHERE id = ?", (result_shift, msg))
        return result_shift

    @staticmethod
    def _previous(conn, request_id, request_data):
        row = conn.execute(
            "SELECT request_data, shift_id FROM chat_message WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row and row["request_data"] != request_data:
            raise ValueError("这条消息编号已使用，请重新发送。")
        return row["shift_id"] if row else None

    def _draft(self, conn, sender, shift_id, text):
        if sender == MANAGER:
            raise ValueError("请切换为请假员工本人发言。")
        if conn.execute(
            "SELECT 1 FROM leave_event WHERE shift_id = ? AND employee_id = ?", (shift_id, sender)
        ).fetchone():
            return f"@{self.people[sender]} 这个班段的请假已登记。"
        preview = self.agent._preview_leave(conn, shift_id, sender)
        conn.execute("DELETE FROM chat_leave_draft WHERE employee_id = ?", (sender,))
        conn.execute(
            "INSERT INTO chat_leave_draft(employee_id, shift_id, note, expected_slots) VALUES (?, ?, ?, ?)",
            (sender, shift_id, text, json.dumps(preview["expected_slots"])),
        )
        role = "、".join(preview["roles"]) or "当前未排班，确认后将登记为不可接班"
        return f"@{preview['name']} 请核对 {shift_label(preview)}（{role}），回复「确认请假」或「取消请假」。"

    def _resolve_draft(self, conn, draft, confirm):
        deleted = conn.execute("DELETE FROM chat_leave_draft WHERE id = ?", (draft["id"],)).rowcount
        if not deleted:
            raise ValueError("该请假待办已处理或已变化，请查看群里的最新确认。")
        if not confirm:
            return "已取消这次待确认的请假。"
        return self.agent._record_leave(
            conn, draft["shift_id"], draft["employee_id"], draft["note"], json.loads(draft["expected_slots"]),
        )

    def _reply(self, conn, invite, text, accepted):
        row = conn.execute(
            "SELECT status, employee_id FROM invitation WHERE id = ?", (invite["id"],)
        ).fetchone()
        if not row or row["status"] != "pending" or row["employee_id"] != invite["employee_id"]:
            raise ValueError("该邀约已处理或失效，请查看群里的最新邀约。")
        if accepted:
            try:
                validate_mentioned_shift(
                    self.agent, text, self.get_shift(invite["shift_id"]),
                    allow_start_only=bool(re.search(r"整班|全班|全程", text)),
                )
            except ValueError:
                raise ValueError("请确认能接邀约的完整班次，或点击「接受整班」。") from None
        answer = self.agent._reply(conn, invite["id"], accepted, text if not accepted else "")
        name = self.people[invite["employee_id"]]
        if not accepted:
            return f"已记录{name}拒绝接班，正在重新筛选候补。"
        result = conn.execute(
            "SELECT change_order FROM vacancy WHERE id = ?", (invite["vacancy_id"],)
        ).fetchone()
        if not result["change_order"]:
            return answer
        order = json.loads(result["change_order"])
        before, after = order["before"]["cost_cents"], order["after"]["cost_cents"]
        return f"{name}已确认接班并通过复核。班段人工成本 ¥{before / 100:.2f} → ¥{after / 100:.2f}，变更单已生成。"

    @staticmethod
    def _say(conn, shift_id, text):
        conn.execute("INSERT INTO chat_message(sender_id, text, shift_id) VALUES (?, ?, ?)", (BOT, text, shift_id))

    def _announce(self, conn, since):
        rows = conn.execute(
            """SELECT a.kind, a.detail, a.message, v.id, s.role, s.shift_id FROM audit a
               JOIN vacancy v ON v.id = a.vacancy_id JOIN slot s ON s.id = v.slot_id
               WHERE a.id > ? AND a.kind IN ('invite', 'invalid', 'escalate') ORDER BY a.id""", (since,),
        )
        for row in rows:
            period = shift_label(self.get_shift(row["shift_id"]))
            role = ROLES[row["role"]]
            if row["kind"] == "invite":
                employee = self.people[json.loads(row["detail"])["employee_id"]]
                text = f"@{employee} 可以接 {period} 的{role}整班吗？请回复同意或拒绝（记录 #{row['id']}）。"
            elif row["kind"] == "escalate":
                text = f"@店长 {period} 的{role}暂无合规候补，已提交应急预案（记录 #{row['id']}）。"
            else:
                text = f"{period} · {row['message']}。"
            self._say(conn, row["shift_id"], text)
