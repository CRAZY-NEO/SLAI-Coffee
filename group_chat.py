"""Local work group adapter for the existing SQLite scheduler."""

import json
import os
import re
import unicodedata
from dataclasses import replace
from datetime import datetime, timedelta

from intake import is_date_reply, leave_window, mentioned_dates, parse_leave, validate_mentioned_shift
from model_api import ModelConfig, ModelSettings
from scheduler import APPROVAL_PLANS, ROLES, STATUSES, cover_blockers, utc_stamp


BOT = "agent"
GROUP = "group"
MANAGER = "manager"
LABELS = {
    "query": "查班表",
    "request_leave": "请假此班",
    "confirm_leave": "确认整班请假",
    "cancel_leave": "取消请假",
    "accept": "接受整班",
    "decline": "拒绝邀约",
    "volunteer": "主动顶班",
    "borrow": "批准跨店借调",
    "reduced": "批准临时暂停复杂饮品",
    "deny": "驳回应急预案",
}
APPROVALS = {"borrow", "reduced", "deny"}
_PARTIAL = re.compile(
    r"半班|半天|部分时段|只(?:能|接|到|上|请)|晚到|迟到|早退|以后|之后|之前|才[能到行]"
)
_CONDITIONAL = re.compile(r"如果|要是|除非|前提|看情况|不确定|也许|可能|大概|尽量|暂不|不保证|但|不过")
_SCHEDULE_TOPIC = re.compile(r"请假|排班|班表|班次|值班|早班|午班|晚班|补班|接班|替班|顶班|补位|候补|工时|加班|借调|邀约|整班|半班|在岗")
_OFFER_CONTEXT = re.compile(r"几点|\d{1,2}:\d{2}|[一二两三四五六七八九十\d][点时]|来不了|没空|才[能到行]")
_THANKS = re.compile(r"^(?:谢谢|多谢|感谢|辛苦|收到)")
_LEAVE = re.compile(r"请假|发烧|病了|来不了|不能来|不能上班|无法到岗|撑不住")
_DECLINE = re.compile(r"拒绝|不同意|不接受|不接班|不能接|无法接|顶不了|不顶班|不能顶|无法顶|接不了")
_VOLUNTEER = re.compile(
    r"^(?:(?:我|本人)(?:来|愿意|可以|能|想|要)?(?:主动|报名|申请)?顶班|(?:主动|报名|申请)?顶班)"
    r"(?=$|[\s#。!,.，：:]|[明今本周下])"
)
_VACANCY_NUMBER = re.compile(r"#([0-9]{1,9})(?![0-9])")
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
    if _CONDITIONAL.search(text) or _WITHHOLD.search(text):
        return "clarify"
    if re.fullmatch(r"批准(?:跨店)?借调[。!]?", text):
        return "borrow"
    if re.fullmatch(r"批准(?:临时)?暂停复杂饮品[。!]?", text):
        return "reduced"
    if re.fullmatch(r"驳回(?:应急)?预案[。!]?", text):
        return "deny"
    if re.search(r"确认(?:整班|该时段)?请假", text):
        return "confirm_leave"
    if _PARTIAL.search(text) and not _LEAVE.search(text):
        return "clarify"
    if _DECLINE.search(text):
        return "decline"
    if has_invitation and "请假" not in text and re.search(r"没空|来不了|不能来|不行", text):
        return "decline"
    if _LEAVE.search(text):
        return "leave"
    if _VOLUNTEER.search(text) and (
        not has_invitation or re.search(r"主动|申请|报名", text) or _VACANCY_NUMBER.search(text)
    ):
        return "volunteer"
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
    def __init__(self, agent, *, model_mode="local", model_settings=None):
        self.agent = agent
        self.model_settings = model_settings or (
            ModelSettings.from_environment() if model_mode == "auto" else ModelSettings()
        )
        self.people = {
            **{employee_id: employee["name"] for employee_id, employee in agent.employees.items()},
            MANAGER: "店长",
        }

    def configure_model(self, data):
        mode = data.get("mode")
        if mode not in ("offline", "online"):
            raise ValueError("请选择模型解析或离线解析。")
        config = None
        if mode == "online":
            config = ModelConfig.create(data.get("endpoint"), data.get("name"), data.get("api_key", ""))
            current, _ = self.model_settings.snapshot()
            if not config.api_key and current and current.endpoint == config.endpoint:
                config = replace(config, api_key=current.api_key)
        self.model_settings.apply(config, self._verify_model)
        return self.model_settings.public()

    def _verify_model(self, config):
        now = self.agent.now()
        reference = datetime.fromisoformat(now).date()
        tomorrow = (reference + timedelta(days=1)).isoformat()
        early = [row for row in self.agent.peaks if row["start"][:10] == tomorrow and row["start"][11:16] < "12:00"]
        employee = next(iter(self.agent.employees))
        if len(early) == 1:
            shift, text = early[0], "我明早要请假"
        else:
            shift = self.get_shift()
            text = f"{shift_label(shift)} 请假。"
        parsed, sender, _ = parse_leave(self.agent, text, employee, model_mode="required", model_config=config, now=now)
        if (parsed, sender) != (shift["id"], employee):
            raise ValueError("模型未匹配测试消息中的员工和完整班次。")

    def get_shift(self, shift_id=None):
        shift = self.agent.shifts.get(shift_id) if shift_id is not None else next(iter(self.agent.peaks), None)
        if not shift or not shift.get("peak"):
            raise ValueError("请选择有效的高峰班段。")
        return shift

    def _queue(self, conn):
        drafts = conn.execute("SELECT * FROM chat_leave_draft ORDER BY id").fetchall()
        offers = conn.execute(
            """SELECT i.id, i.employee_id, i.vacancy_id, i.expires_at, s.shift_id, s.role, v.start_at, v.end_at
               FROM invitation i JOIN vacancy v ON v.id = i.vacancy_id
               JOIN slot s ON s.id = v.slot_id
               WHERE i.status = 'pending' AND v.status = 'waiting' ORDER BY i.id"""
        ).fetchall()
        approvals = conn.execute(
            """SELECT v.id, s.shift_id, s.role, v.start_at, v.end_at FROM vacancy v JOIN slot s ON s.id = v.slot_id
               WHERE v.status = 'manager' ORDER BY v.id"""
        ).fetchall()
        return drafts, offers, approvals

    def _shortcuts(self, sender, drafts, offers, approvals, queued, shift, now):
        def button(action, row=None, detail=None, label=None):
            return {
                "action": action, "label": label or LABELS[action],
                "target": row["id"] if row else None, "detail": detail,
            }

        actions = [button("query")] if shift else []
        if sender == MANAGER:
            for row in approvals:
                detail = f"#{row['id']} · {ROLES[row['role']]} · {shift_label(self.agent._window(row))}"
                actions.extend(button(action, row, detail) for action in ("borrow", "reduced", "deny"))
            return actions
        draft = next((row for row in drafts if row["employee_id"] == sender), None)
        if draft:
            window = self.agent._window(draft)
            detail = shift_label(window)
            label = "确认该时段请假" if window != self.get_shift(draft["shift_id"]) else LABELS["confirm_leave"]
            if now <= window["start"]:
                actions.append(button("confirm_leave", draft, detail, label))
            actions.append(button("cancel_leave", draft, detail))
        elif shift and now <= shift["start"]:
            actions.append(button("request_leave"))
        for row in offers:
            window = self.agent._window(row)
            detail = f"#{row['vacancy_id']} · {ROLES[row['role']]} · {shift_label(window)}"
            if row["employee_id"] == sender:
                label = "接受该时段" if window != self.get_shift(row["shift_id"]) else LABELS["accept"]
                actions.extend((button("accept", row, detail, label), button("decline", row, detail)))
            elif (sender, row["vacancy_id"]) not in queued:
                actions.append({**button("volunteer", detail=detail), "target": row["vacancy_id"]})
        return actions

    def state(self, shift_id=None, *, channel=GROUP):
        if channel not in (GROUP, MANAGER):
            raise ValueError("请选择有效会话。")
        with self.agent._connect("BEGIN") as conn:
            now, generation = self.agent._clock(conn)
            active = self.agent.active_shift(now)
            shift = self.get_shift(shift_id) if shift_id is not None else active
            shift_id = shift["id"] if shift else None
            drafts, offers, approvals = self._queue(conn)
            queued = {tuple(row) for row in conn.execute(
                "SELECT employee_id, vacancy_id FROM cover_volunteer WHERE status = 'queued'"
            )}
            messages = conn.execute(
                """SELECT id, sender_id, text, time FROM
                   (SELECT id, sender_id, text, time FROM chat_message WHERE channel = ?
                    ORDER BY id DESC LIMIT 200) ORDER BY id""", (channel,),
            )
            speakers = (MANAGER,) if channel == MANAGER else self.agent.employees
            return {
                "store": self.agent.rules["store"], "demo_now": now, "generation": generation,
                "active_shift_id": active["id"] if active else None,
                "shifts": [{key: row[key] for key in ("id", "start", "end")} for row in self.agent.peaks],
                "shift_id": shift_id, "people": self.people, "roles": ROLES,
                "statuses": STATUSES, "plans": APPROVAL_PLANS, "staffing": self.agent.rules["peak_staffing"],
                "model": self.model_settings.public(),
                "board": self.agent._board(conn, shift_id),
                "chat": {
                    "channel": channel,
                    "messages": [dict(row) for row in messages],
                    "actions": {sender: self._shortcuts(sender, drafts, offers, approvals, queued, shift, now)
                                for sender in speakers},
                    "waiting_members": list(dict.fromkeys(row["employee_id"] for row in offers)) if channel == GROUP else [],
                    "manager_waiting": bool(approvals),
                },
            }

    @staticmethod
    def _check_generation(expected, current):
        if type(expected) is not int or expected != current:
            raise ValueError("案例已变化，请刷新后再试。")

    def reset_case(self, *, confirmed, generation):
        if confirmed is not True:
            raise ValueError("请先确认清空当前案例。")
        with self.agent._connect("BEGIN IMMEDIATE") as conn:
            self._check_generation(generation, self.agent._clock(conn)["generation"])
            self.agent._reset_case(conn)

    def advance_clock(self, data, *, generation=None):
        if not data.keys() <= {"at", "minutes", "expected"}:
            raise ValueError("演示时钟请求格式有误。")
        with self.agent._connect("BEGIN IMMEDIATE") as conn:
            if generation is not None:
                self._check_generation(generation, self.agent._clock(conn)["generation"])
            recent = conn.execute("SELECT COALESCE(MAX(id), 0) FROM audit").fetchone()[0]
            now = self.agent._advance_clock(conn, **data)
            self._announce(conn, recent)
            return now

    def send(self, *, sender_id, request_id, shift_id=None, text="", action=None, target=None, channel=None,
             generation=None):
        if not isinstance(sender_id, str) or sender_id not in self.people:
            raise ValueError("请选择有效的模拟发言身份。")
        speaker_channel = MANAGER if sender_id == MANAGER else GROUP
        if channel is not None and channel != speaker_channel:
            raise ValueError("请在对应会话里发言。")
        channel = speaker_channel
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", request_id):
            raise ValueError("消息编号无效，请重新发送。")
        if action is not None and (not isinstance(action, str) or action not in LABELS):
            raise ValueError("未知的群聊快捷操作。")
        if target is not None and (type(target) is not int or not action):
            raise ValueError("待办编号无效。")
        if not isinstance(text, str) or len(text.strip()) > 500:
            raise ValueError("群消息最多 500 字。")
        text = LABELS[action] if action else text.strip()
        if not text:
            raise ValueError("请输入群消息。")
        model, model_revision = self.model_settings.snapshot()
        keys = (os.environ.get("SLAI_MODEL_API_KEY"), os.environ.get("OPENAI_API_KEY"), model.api_key if model else None)
        if any(key and key in text for key in keys):
            raise ValueError("消息含模型凭据，请移除后再发送。")
        request_data = json.dumps([sender_id, shift_id, text, action, target], ensure_ascii=False)
        with self.agent._connect("BEGIN") as conn:
            now, received_generation = self.agent._clock(conn)
            if generation is not None:
                self._check_generation(generation, received_generation)
            shift = self.get_shift(shift_id) if shift_id is not None else self.agent.active_shift(now) or self.get_shift()
            if action == "request_leave":
                text = f"申请请假：{shift_label(shift)} 整班"
            legacy_data = json.dumps([sender_id, shift["id"], text, action, target], ensure_ascii=False)
            previous = self._previous(conn, request_id, request_data, legacy_data)
            if previous:
                return previous
            drafts, offers, approvals = self._queue(conn)
            question = conn.execute("SELECT text FROM chat_leave_question WHERE employee_id = ?", (sender_id,)).fetchone()
        my_drafts = [row for row in drafts if row["employee_id"] == sender_id]
        my_offers = [row for row in offers if row["employee_id"] == sender_id]
        intent = action or _intent(text, bool(my_offers))
        answering_date = action is None and question and is_date_reply(text)
        if answering_date:
            intent = "leave"
        if intent == "ack":
            intent = "clarify" if my_drafts and my_offers else "confirm_leave" if my_drafts else "accept" if my_offers else "other"
        if channel == GROUP and intent in ("other", "clarify") and not (
            _SCHEDULE_TOPIC.search(text) or (my_offers or my_drafts) and _OFFER_CONTEXT.search(text)
        ):
            intent = "quiet"
        if channel == GROUP and not action and (
            intent == "other" and _THANKS.search(text)
            or intent in ("accept", "decline") and not my_offers and not _SCHEDULE_TOPIC.search(text)
        ):
            intent = "quiet"
        if intent in ("confirm_leave", "cancel_leave", "accept", "decline", "volunteer") and any(
            person != sender_id and name in text for person, name in self.people.items() if person != MANAGER
        ):
            intent = "clarify"

        # A model request can take seconds, so only date extraction runs outside the write transaction.
        parsed_error = None
        parsed_summary = None
        model_failures = []
        leave_shift = shift["id"]
        window = None
        if intent == "leave" and sender_id != MANAGER:
            leave_text = f"{text} {question['text']}" if answering_date else text
            try:
                if not mentioned_dates(leave_text, now):
                    intent = "ask_date"
                else:
                    leave_shift, _, parsed_summary = parse_leave(
                        self.agent, leave_text, sender_id, model_mode="auto" if model else "local", model_config=model,
                        on_model_failure=model_failures.append, now=now, allow_partial=True,
                    )
                    parent = self.get_shift(leave_shift)
                    window = leave_window(parent, leave_text)
                    validate_mentioned_shift(self.agent, leave_text, {**parent, "start": window[0], "end": window[1]},
                                             require_date=True, now=now)
            except ValueError as exc:
                parsed_error = str(exc)

        with self.agent._connect("BEGIN IMMEDIATE") as conn:
            self._check_generation(received_generation, self.agent._clock(conn)["generation"])
            previous = self._previous(conn, request_id, request_data, legacy_data)
            if previous:
                return previous
            if action in ("confirm_leave", "accept"):
                rows = my_drafts if action == "confirm_leave" else my_offers
                picked = next((row for row in rows if row["id"] == target), None)
                if picked and self.agent._window(picked) != self.get_shift(picked["shift_id"]):
                    text = "确认该时段请假" if action == "confirm_leave" else "接受该时段"
            msg = conn.execute(
                """INSERT INTO chat_message(sender_id, text, request_id, request_data, shift_id, channel, time)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (sender_id, text, request_id, request_data, shift["id"], channel, utc_stamp(now)),
            ).lastrowid
            recent_audit = conn.execute("SELECT COALESCE(MAX(id), 0) FROM audit").fetchone()[0]
            result_shift = shift["id"]
            try:
                if intent == "quiet":
                    answer = None
                elif intent == "ask_date":
                    conn.execute("INSERT OR REPLACE INTO chat_leave_question VALUES (?, ?)", (sender_id, text))
                    answer = f"@{self.people[sender_id]} 请问是哪一天请假？可以回复「今天」「明天」或具体日期。"
                elif intent in ("leave", "request_leave"):
                    if intent == "leave" and model and self.model_settings.snapshot()[1] != model_revision:
                        raise ValueError("解析模式已切换，请重新发送这条请假消息。")
                    if model_failures:
                        self.agent._log(conn, "model_fallback", "模型请假识别失败", detail={
                            "shift": leave_shift, "model": model.name, "reason": model_failures[0],
                        })
                    if parsed_error:
                        raise ValueError(parsed_error)
                    live_draft = conn.execute(
                        "SELECT id FROM chat_leave_draft WHERE employee_id = ?", (sender_id,)
                    ).fetchone()
                    if [row["id"] for row in my_drafts] != ([live_draft["id"]] if live_draft else []):
                        raise ValueError("你的请假待办已变化，请以群里最新的确认消息为准。")
                    if answering_date:
                        latest = conn.execute("SELECT text FROM chat_leave_question WHERE employee_id = ?",
                                              (sender_id,)).fetchone()
                        if latest != question:
                            raise ValueError("请假待补信息已变化，请重新说明需要请假的日期和时间。")
                    result_shift = leave_shift
                    answer = self._draft(conn, sender_id, leave_shift, leave_text if intent == "leave" else text, window)
                    conn.execute("DELETE FROM chat_leave_question WHERE employee_id = ?", (sender_id,))
                    if model and parsed_summary:
                        answer = f"{parsed_summary}\n{answer}"
                elif intent in ("confirm_leave", "cancel_leave"):
                    if intent == "cancel_leave" and not my_drafts and question:
                        conn.execute("DELETE FROM chat_leave_question WHERE employee_id = ?", (sender_id,))
                        answer = "已取消这次待补日期的请假。"
                    else:
                        draft = _select(my_drafts, target, "该身份没有匹配的待确认请假。")
                        result_shift = draft["shift_id"]
                        draft_window = self.agent._window(draft)
                        validate_mentioned_shift(self.agent, text, draft_window, now=now)
                        if not action and intent == "confirm_leave" and "整班" in text and draft_window != self.get_shift(result_shift):
                            raise ValueError("这条请假仅覆盖所示时段，请回复「确认请假」或使用对应按钮。")
                        answer = self._resolve_draft(conn, draft, intent == "confirm_leave")
                elif intent in ("accept", "decline"):
                    invite = _select(my_offers, target, "该身份没有匹配的有效邀约，请查看群里的最新邀约。")
                    result_shift = invite["shift_id"]
                    answer = self._reply(conn, invite, text, intent == "accept", now)
                elif intent == "volunteer":
                    if sender_id == MANAGER:
                        raise ValueError("请以接班员工本人身份在工作群报名。")
                    item = self._volunteer_offer(offers, sender_id, target, text)
                    result_shift = item["shift_id"]
                    cover_window = self.agent._window(item)
                    validate_mentioned_shift(self.agent, text, cover_window, now=now)
                    joined = self.agent._volunteer(conn, item["id"], sender_id)
                    label = shift_label(cover_window)
                    status = "已加入顶班队列" if joined else "已在顶班队列"
                    answer = f"@{self.people[sender_id]} {label} 的缺口 #{item['id']} {status}。轮到你时复核通过后会自动排班。"
                elif intent in APPROVALS:
                    if sender_id != MANAGER:
                        raise ValueError("请在店长会话中处理审批。")
                    item = _select(approvals, target, "当前没有匹配的待审批预案。")
                    result_shift = item["shift_id"]
                    answer = self.agent._decide(conn, item["id"], intent != "deny", intent)
                elif intent == "query":
                    roster = self.agent._snapshot(conn, shift)["team"]
                    answer = f"{shift_label(shift)}\n{self._roster_text(roster, shift)}"
                elif intent == "clarify":
                    answer = "请明确要处理的事项和起止时段。有多个待办时，请点对应的快捷回复。"
                elif sender_id == MANAGER:
                    answer = "可以发送「查班表」，或使用对应缺口的快捷操作处理待审批事项。"
                else:
                    answer = "可以发送请假日期和时段，回复当前邀约，或发送「我来顶班」「查班表」。"
            except ValueError as exc:
                answer = str(exc)
            if answer:
                self._say(conn, result_shift, answer, channel)
            self._announce(conn, recent_audit)
            conn.execute("UPDATE chat_message SET shift_id = ? WHERE id = ?", (result_shift, msg))
        return result_shift

    @staticmethod
    def _previous(conn, request_id, request_data, legacy_data):
        row = conn.execute(
            "SELECT request_data, shift_id FROM chat_message WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row and row["request_data"] not in (request_data, legacy_data):
            raise ValueError("这条消息编号已使用，请重新发送。")
        return row["shift_id"] if row else None

    def _draft(self, conn, sender, shift_id, text, window):
        if sender == MANAGER:
            raise ValueError("请切换为请假员工本人发言。")
        preview = self.agent._preview_leave(conn, shift_id, sender, window)
        conn.execute("DELETE FROM chat_leave_draft WHERE employee_id = ?", (sender,))
        conn.execute(
            """INSERT INTO chat_leave_draft(employee_id, shift_id, note, expected_slots, start_at, end_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (sender, shift_id, text, json.dumps(preview["expected_slots"]), preview["start"], preview["end"]),
        )
        role = "、".join(preview["roles"]) or "当前未排班，确认后将登记为不可接班"
        parent = self.get_shift(shift_id)
        remainder = "。原班其他时段照常" if (preview["start"], preview["end"]) != (parent["start"], parent["end"]) else ""
        return f"@{preview['name']} 请核对 {shift_label(preview)}（{role}）{remainder}，回复「确认请假」或「取消请假」。"

    def _resolve_draft(self, conn, draft, confirm):
        deleted = conn.execute("DELETE FROM chat_leave_draft WHERE id = ?", (draft["id"],)).rowcount
        if not deleted:
            raise ValueError("该请假待办已处理或已变化，请查看群里的最新确认。")
        if not confirm:
            return "已取消这次待确认的请假。"
        return self.agent._record_leave(
            conn, draft["shift_id"], draft["employee_id"], draft["note"], json.loads(draft["expected_slots"]),
            (draft["start_at"], draft["end_at"]) if draft["start_at"] else None,
        )

    @staticmethod
    def _volunteer_offer(offers, sender_id, target, text):
        numbers = _VACANCY_NUMBER.findall(unicodedata.normalize("NFKC", text))
        if len(numbers) > 1:
            raise ValueError("请一次报名一个缺口。")
        if target is None and numbers:
            target = int(numbers[0])
        rows = [{**dict(row), "id": row["vacancy_id"]} for row in offers]
        if target is None:
            rows = [row for row in rows if row["employee_id"] != sender_id] or rows
        return _select(rows, target, "当前没有匹配的待回复邀约可报名。")

    def _reply(self, conn, invite, text, accepted, now):
        row = conn.execute(
            "SELECT status, employee_id FROM invitation WHERE id = ?", (invite["id"],)
        ).fetchone()
        if not row or row["status"] != "pending" or row["employee_id"] != invite["employee_id"]:
            raise ValueError("该邀约已处理或失效，请查看群里的最新邀约。")
        if accepted:
            try:
                validate_mentioned_shift(
                    self.agent, text, self.agent._window(invite),
                    allow_start_only=bool(re.search(r"整班|全班|全程", text)), now=now,
                )
            except ValueError:
                raise ValueError("请确认能接邀约中的完整时段，或点击对应的接受按钮。") from None
        answer = self.agent._reply(conn, invite["id"], accepted, text if not accepted else "")
        if not accepted:
            return f"已记录{self.people[invite['employee_id']]}拒绝接班。"
        return answer

    def _say(self, conn, shift_id, text, channel=GROUP, *, stamp=None):
        conn.execute(
            "INSERT INTO chat_message(sender_id, text, shift_id, channel, time) VALUES (?, ?, ?, ?, ?)",
            (BOT, text, shift_id, channel, stamp or utc_stamp(self.agent._now(conn))),
        )

    @staticmethod
    def _roster_text(team, shift):
        lines = []
        for row in team:
            start, end = row.get("start", shift["start"]), row.get("end", shift["end"])
            interval = "" if (start, end) == (shift["start"], shift["end"]) else f" · {start[11:16]}–{end[11:16]}"
            lines.append(f"{ROLES[row['role']]} · {row['name'] or '待补'}{interval}")
        return "\n".join(lines)

    def _report_change(self, conn, shift_id, order, stamp):
        before, after = order["before"], order["after"]
        parent = self.get_shift(shift_id)
        period = shift_label(parent)
        roster = self._roster_text(after["team"], parent)
        self._say(conn, shift_id, f"更新后的排班表 · {period}\n{roster}", stamp=stamp)
        heading = "最终排班表" if all(person["employee_id"] for person in after["team"]) else "排班进度 · 仍有缺口"
        weekly = "\n".join(f"{row['name']} · {row['before'] / 60:g} → {row['after'] / 60:g} 小时" for row in order["weekly"])
        change = "主动顶班" if order.get("source") == "volunteer" else "接受邀约"
        text = (
            f"{heading} · {period}\n{roster}\n\n"
            f"{order['candidate']['name']} · {change} · 变更单 #{order['vacancy_id']}\n"
            f"补位时段 · {shift_label(order)}\n"
            f"班段人工成本 · ¥{before['cost_cents'] / 100:.2f} → ¥{after['cost_cents'] / 100:.2f}\n"
            f"班段总工时 · {before['staff_minutes'] / 60:g} → {after['staff_minutes'] / 60:g} 人时\n"
            f"员工周工时\n{weekly}"
        )
        self._say(conn, shift_id, text, MANAGER, stamp=stamp)

    def _announce(self, conn, since):
        rows = conn.execute(
            """SELECT a.kind, a.detail, a.message, a.time, v.id, v.change_order, v.start_at, v.end_at, s.role, s.shift_id FROM audit a
               JOIN vacancy v ON v.id = a.vacancy_id JOIN slot s ON s.id = v.slot_id
               WHERE a.id > ? AND a.kind IN ('invite', 'invalid', 'expired', 'escalate', 'accepted', 'volunteer_invalid')
               ORDER BY a.id""", (since,),
        )
        for row in rows:
            shift_id = row["shift_id"]
            period = shift_label(self.agent._window(row))
            stamp = row["time"]
            role = ROLES[row["role"]]
            if row["kind"] == "invite":
                invite = json.loads(row["detail"])
                employee = self.people[invite["employee_id"]]
                text = (
                    f"@{employee} 可以接 {period} 的{role}吗？请在 {invite['expires_at'].replace('T', ' ')} 前回复。\n"
                    f"其他员工可以报名「主动顶班」（缺口 #{row['id']}）。"
                )
                self._say(conn, shift_id, text, stamp=stamp)
            elif row["kind"] == "escalate":
                reason = json.loads(row["detail"])["reason"]
                text = (
                    f"跨店借调待审批 · 缺口 #{row['id']}\n"
                    f"{period} 缺 1 名{role}。{reason}。\n"
                    f"{APPROVAL_PLANS['borrow']['action']} 请处理对应的审批。"
                )
                self._say(conn, shift_id, text, MANAGER, stamp=stamp)
            elif row["kind"] == "accepted":
                self._report_change(conn, shift_id, json.loads(row["change_order"]), stamp)
            elif row["kind"] == "expired":
                self._say(conn, shift_id, f"{period} · {row['message']}，已关闭。", stamp=stamp)
            elif row["kind"] == "volunteer_invalid":
                detail = json.loads(row["detail"])
                employee = self.people[detail["employee_id"]]
                self._say(conn, shift_id, f"@{employee} {period} 的缺口 #{row['id']} 无法顶班：{detail['reason']}。", stamp=stamp)
            else:
                self._say(conn, shift_id, f"{period} · {row['message']}。", stamp=stamp)
