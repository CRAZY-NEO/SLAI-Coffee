import json
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import streamlit as st

from group_chat import BOT, GROUP, MANAGER, GroupChat, shift_label
from model_api import OPENAI_MODEL, OPENAI_URL, ModelSettings
from scheduler import APPROVAL_PLANS, ROLES, STATUSES, Scheduler, demo_database


INVITATIONS = {"pending": "等待回复", "accepted": "已同意", "declined": "已拒绝", "invalid": "已失效", "expired": "超时未回复"}
LOCAL_TIME = timezone(timedelta(hours=8))


def money(cents):
    return f"¥{cents / 100:,.2f}"


def local_time(value):
    stamp = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
    return stamp.astimezone(LOCAL_TIME).strftime("%m-%d %H:%M")


def rows(team, weekly=None):
    return [
        {
            "岗位": ROLES[person["role"]], "员工": person["name"] or "待补班",
            "时段": shift_label(person).split(" · ")[-1] if "start" in person else "—",
            **({"本周已排": f"{weekly[person['employee_id']] / 60:g} 小时" if person["employee_id"] else "—"}
               if weekly is not None else {}),
            "班段成本": money(person["cost_cents"]),
        }
        for person in team
    ]


def table(data):
    st.dataframe(data, hide_index=True, width="stretch")


def show_roster(state):
    board = state["board"]
    current = board["current"]
    if not state["shift_id"]:
        st.caption("暂无后续演示班次，可选择历史班次。")
        return
    missing = [ROLES[role] for role, required in state["staffing"].items() if board["coverage"][role] < required]
    if missing:
        st.warning(f"存在缺岗时段 · {'、'.join(missing)}")
    else:
        st.success("人员配置齐全")
    table(rows(current["team"], board["weekly"]))
    st.caption(f"班段人工成本 {money(current['cost_cents'])} · 覆盖 {current['staff_minutes'] / 60:g} 人时")
    requirements = " + ".join(f"{count} 名{ROLES[role]}" for role, count in state["staffing"].items())
    st.caption(f"高峰最低配置 · {requirements}")


def show_cases(state):
    if not state["board"]["cases"]:
        st.caption("暂无补位记录。登记请假后可查看候补和审批进度。")
    for item in state["board"]["cases"]:
        person = state["people"][item["departed"]]
        title = f"#{item['id']} · {person} · {ROLES[item['role']]} · {STATUSES[item['status']]}"
        with st.expander(title):
            st.caption(f"缺岗时段 · {shift_label(item)}")
            if item["status"] == "manager":
                st.caption("请在店长会话处理借调审批。")
            if item["approved_plan"]:
                plan = APPROVAL_PLANS[item["approved_plan"]]
                st.info(f"已审批 · {plan['title']}")
                st.caption(plan["action"])
            if item["ranking"]:
                table([
                    {"员工": row["name"], "预计周工时": f"{row['projected_minutes'] / 60:g} 小时",
                     "接班成本": money(row["cost_cents"]), "依据": "、".join(row["reasons"]) or "合规候补"}
                    for row in item["ranking"]
                ])
            if item["invitations"]:
                table([
                    {"邀约": state["people"][row["employee_id"]], "状态": INVITATIONS[row["status"]],
                     "截止": (row["expires_at"] or "—").replace("T", " "),
                     "说明": row["note"] or "—"}
                    for row in item["invitations"]
                ])
            queued = [state["people"][row["employee_id"]] for row in item["volunteers"] if row["status"] == "queued"]
            if queued:
                st.caption(f"主动顶班已排队 · {'、'.join(queued)}")


def show_orders(state):
    orders = [item["change_order"] for item in state["board"]["cases"] if item["change_order"]]
    if not orders:
        st.caption("候补在群内接受并通过复核后，将生成变更单。")
    for order in orders:
        before, after = order["before"], order["after"]
        st.markdown(f"**#{order['vacancy_id']} · {ROLES[order['role']]}**")
        st.caption(f"班段人工成本 {money(before['cost_cents'])} → {money(after['cost_cents'])}")
        if order.get("invited_at"):
            timing = (f"自动补位 {order['replied_at'].replace('T', ' ')}" if order.get("source") == "volunteer"
                      else f"等待 {order['reply_wait_minutes']} 分钟")
            st.caption(f"补位时段 · {shift_label(order)} · {timing}")
        table([
            {"员工": row["name"], "调整前周工时": f"{row['before'] / 60:g} 小时",
             "调整后周工时": f"{row['after'] / 60:g} 小时"}
            for row in order["weekly"]
        ])
        with st.expander(f"查看变更前后班表 · #{order['vacancy_id']}"):
            st.caption("请假前")
            table(rows(before["team"]))
            st.caption("接班后")
            table(rows(after["team"]))
        st.download_button(
            "下载变更单", json.dumps(order, ensure_ascii=False, indent=2),
            file_name=f"schedule-change-{order['vacancy_id']}.json", mime="application/json",
            key=f"order_{order['vacancy_id']}",
        )


def show_audit(state):
    audit = state["board"]["audit"]
    if not audit:
        st.caption("暂无排班操作记录。")
    for event in audit:
        detail = json.loads(event["detail"]) if event["detail"] else {}
        note = (detail.get("reason") or detail.get("note")) if isinstance(detail, dict) else None
        label = f"{local_time(event['time'])} · {event['message']}"
        st.text(f"{label}（{note}）" if note else label)


def show_messages(messages, people):
    for msg in messages:
        author = "排班助手" if msg["sender_id"] == BOT else people[msg["sender_id"]]
        with st.chat_message("assistant" if msg["sender_id"] == BOT else "user"):
            st.caption(f"{author} · {local_time(msg['time'])}")
            st.text(msg["text"])


def show_conversation(chat, state, demo_id):
    channel = state["chat"]["channel"]
    actor_key = f"speaker_{demo_id}"
    if channel == MANAGER:
        sender = MANAGER
        st.caption("以店长身份发言")
    else:
        model = state["model"]
        st.caption(f"请假解析 · {model['name']}" if model["enabled"] else "请假解析 · 离线")
        if st.session_state.get(actor_key) == MANAGER:
            del st.session_state[actor_key]
        sender = st.selectbox(
            "模拟发言身份", list(state["chat"]["actions"]), format_func=state["people"].__getitem__, key=actor_key,
        )
        if state["chat"]["manager_waiting"]:
            st.caption("店长会话有待审批消息。")
    messages = state["chat"]["messages"]
    if not messages:
        st.caption(
            "排班助手会在这里发送最终班表、成本工时分析和借调通知。"
            if channel == MANAGER else "可以在群里请假、回复邀约，或在另有员工受邀时主动顶班。"
        )
    if len(messages) > 6:
        with st.expander("更早的消息"):
            show_messages(messages[:-6], state["people"])
    show_messages(messages[-6:], state["people"])

    def send(**fields):
        try:
            destination = chat.send(
                sender_id=sender, request_id=uuid4().hex, shift_id=state["shift_id"], channel=channel,
                generation=state["generation"], **fields,
            )
        except ValueError as exc:
            st.warning(str(exc))
            return
        st.session_state["chat_destination"] = destination
        st.rerun()

    with st.container(horizontal=True):
        for item in state["chat"]["actions"][sender]:
            key = f"{demo_id}_{state['generation']}_{sender}_{item['action']}_{item['target']}"
            if st.button(item["label"], help=item["detail"], key=key):
                send(action=item["action"], target=item["target"])
        waiting = state["chat"]["waiting_members"]
        if waiting and sender not in waiting:
            member = waiting[0]
            st.button(f"切换为{state['people'][member]}", on_click=st.session_state.__setitem__, args=(actor_key, member))
    prompt = "例如「查班表」或「批准借调」" if channel == MANAGER else "例如「明早九点到十一点请假」"
    text = st.chat_input(prompt, max_chars=500, key=f"composer_{channel}_{demo_id}_{state['generation']}")
    if text:
        send(text=text)


def show_model_settings(chat):
    with st.expander("模型设置"):
        config = chat.model_settings.public()
        st.caption("测试会验证「我明早要请假」这类自然语言消息。启用后，请假文本会发送到所填的服务。")
        with st.form("model_settings", clear_on_submit=True):
            endpoint = st.text_input("API 地址", value=config["endpoint"] or OPENAI_URL, max_chars=1000)
            name = st.text_input("模型名", value=config["name"] or OPENAI_MODEL, max_chars=200)
            key = st.text_input("API Key（如服务需要）", type="password", max_chars=2048)
            if st.form_submit_button("测试并启用", type="primary"):
                try:
                    config = chat.configure_model({
                        "mode": "online", "endpoint": endpoint, "name": name, "api_key": key,
                    })
                    st.success("连接测试通过，模型解析已启用。")
                except ValueError as exc:
                    st.error(str(exc))
        if config["enabled"] and st.button("切回离线"):
            config = chat.configure_model({"mode": "offline"})
        st.caption(f"当前模式 · {config['name']}" if config["enabled"] else "当前模式 · 离线解析")


@st.dialog("重置当前案例？", dismissible=False)
def confirm_reset(chat, pending_key, shift_key):
    st.write("清空工作群和店长会话、请假、邀约、顶班、审批、变更单及日志。班表和演示时间将恢复初始值。")
    with st.container(horizontal=True):
        if st.button("取消"):
            st.session_state.pop(pending_key, None)
            st.rerun()
        if st.button("清空并重置", type="primary"):
            try:
                chat.reset_case(confirmed=True, generation=st.session_state[pending_key])
            except ValueError as exc:
                st.error(str(exc))
                return
            st.session_state.pop(shift_key, None)
            st.session_state.pop(pending_key, None)
            st.session_state.pop("chat_destination", None)
            st.session_state["case_reset"] = True
            st.rerun()


def show_clock(chat, now, generation, shift_key):
    pending_key = f"pending_reset_{shift_key}"

    def advance(**fields):
        try:
            chat.advance_clock({**fields, "expected": now}, generation=generation)
        except ValueError as exc:
            st.error(str(exc))
            return
        st.session_state.pop(shift_key, None)
        st.rerun()

    with st.container(horizontal=True):
        for minutes in (1, 5, 15):
            if st.button(f"+{minutes} 分钟", key=f"clock_{generation}_{minutes}"):
                advance(minutes=minutes)
        if st.button("重置案例", key=f"reset_{generation}"):
            st.session_state[pending_key] = generation
    if pending_key in st.session_state:
        confirm_reset(chat, pending_key, shift_key)
    with st.expander("指定时间"):
        active = chat.agent.active_shift(now)
        if active:
            before = (datetime.fromisoformat(active["start"]) - timedelta(minutes=15)).isoformat(timespec="minutes")
            if st.button("到开班前 15 分钟", disabled=before <= now):
                advance(at=before)
        with st.form("clock_form"):
            target = st.text_input("指定门店时间", placeholder="2026-11-28 07:45")
            if st.form_submit_button("推进到此时间"):
                advance(at=target.strip().replace(" ", "T"))


def main():
    st.set_page_config(page_title="SLAI-Coffee 排班工作群", layout="wide")
    demo_id = st.query_params.get("demo", "default")
    if not re.fullmatch(r"default|[0-9a-f]{32}", demo_id):
        demo_id = "default"
    if "slai_model_settings" not in st.session_state:
        st.session_state.slai_model_settings = ModelSettings.from_environment()
    chat = GroupChat(Scheduler(demo_database(demo_id)), model_settings=st.session_state.slai_model_settings)

    now, generation = chat.agent.clock()
    shift_key = f"shift_{demo_id}"
    st.title("SLAI-Coffee 排班工作台")
    st.caption(f"模拟门店 · 演示时间 {now.replace('T', ' ')}")
    if st.session_state.pop("case_reset", False):
        st.success("案例已重置，已恢复初始班表和时间。")
    show_clock(chat, now, generation, shift_key)
    with st.sidebar:
        show_model_settings(chat)
        st.subheader("演示")
        if st.button("开启新演示"):
            st.query_params["demo"] = uuid4().hex
            st.rerun()
        st.caption("新演示从基础班表开始。之前的群消息和班表仍保存在原演示链接。")
        st.markdown("1. 林岚发「发烧了，明早来不了」并确认\n2. 切换到陈曦主动顶班，再让周楠拒绝\n3. 在店长会话查看班表与成本工时")

    conversation, desk = st.columns([1.12, 1], gap="large")
    with conversation:
        channel = st.radio(
            "选择排班会话", (GROUP, MANAGER), horizontal=True, label_visibility="collapsed",
            format_func={GROUP: "门店工作群", MANAGER: "店长会话"}.__getitem__, key=f"channel_{demo_id}",
        )
    with desk:
        st.subheader("排班工作台")
        if destination := st.session_state.pop("chat_destination", None):
            st.session_state[shift_key] = destination
        shift = st.selectbox(
            "高峰班段", ["", *[row["id"] for row in chat.agent.peaks]],
            format_func=lambda key: shift_label(chat.get_shift(key)) if key else "随演示时间", key=shift_key,
        )
        state = chat.state(shift or None, channel=channel)
        if state["shift_id"]:
            st.caption(shift_label(chat.get_shift(state["shift_id"])))
        roster, cases, orders, log = st.tabs(["班表", "补位进度", "变更单", "日志"])
        with roster:
            show_roster(state)
        with cases:
            show_cases(state)
        with orders:
            show_orders(state)
        with log:
            show_audit(state)
    with conversation:
        show_conversation(chat, state, demo_id)


if __name__ == "__main__":
    main()
