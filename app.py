import json
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import streamlit as st

from group_chat import BOT, GroupChat, shift_label
from scheduler import APPROVAL_PLANS, ROLES, STATUSES, Scheduler, demo_database


INVITATIONS = {"pending": "等待回复", "accepted": "已同意", "declined": "已拒绝", "invalid": "已失效"}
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
    missing = [ROLES[row["role"]] for row in current["team"] if row["employee_id"] is None]
    if missing:
        st.warning(f"缺 {len(missing)} 人 · {'、'.join(missing)}")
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
            if item["status"] == "manager":
                st.caption("请切换到店长身份在群内审批。")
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
                     "说明": row["note"] or "—"}
                    for row in item["invitations"]
                ])


def show_orders(state):
    orders = [item["change_order"] for item in state["board"]["cases"] if item["change_order"]]
    if not orders:
        st.caption("候补在群内接受并通过复核后，将生成变更单。")
    for order in orders:
        before, after = order["before"], order["after"]
        st.markdown(f"**#{order['vacancy_id']} · {ROLES[order['role']]}**")
        st.caption(f"班段人工成本 {money(before['cost_cents'])} → {money(after['cost_cents'])}")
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


def show_group(chat, state, demo_id):
    st.subheader("门店工作群")
    actor_key = f"speaker_{demo_id}"
    sender = st.selectbox("模拟发言身份", list(state["people"]), format_func=state["people"].__getitem__, key=actor_key)
    messages = state["chat"]["messages"]
    if not messages:
        with st.chat_message("assistant"):
            st.text("请在群里说明请假日期和时段，或以受邀人身份回复整班邀约。")
    if len(messages) > 6:
        with st.expander("更早的群消息"):
            show_messages(messages[:-6], state["people"])
    show_messages(messages[-6:], state["people"])

    def send(**fields):
        try:
            destination = chat.send(sender_id=sender, request_id=uuid4().hex, shift_id=state["shift_id"], **fields)
        except ValueError as exc:
            st.warning(str(exc))
            return
        st.session_state["chat_destination"] = destination
        st.rerun()

    with st.container(horizontal=True):
        for item in state["chat"]["actions"][sender]:
            if st.button(item["label"], help=item["detail"], key=f"{sender}_{item['action']}_{item['target']}"):
                send(action=item["action"], target=item["target"])
        waiting = state["chat"]["waiting_members"]
        if waiting and sender not in waiting:
            member = waiting[0]
            st.button(f"切换为{state['people'][member]}", on_click=st.session_state.__setitem__, args=(actor_key, member))
        if state["chat"]["manager_waiting"] and sender != "manager":
            st.button("切换为店长", on_click=st.session_state.__setitem__, args=(actor_key, "manager"))
    text = st.chat_input("输入群消息，例如：明早来不了", max_chars=500)
    if text:
        send(text=text)


def main():
    st.set_page_config(page_title="SLAI-Coffee 排班工作群", layout="wide")
    demo_id = st.query_params.get("demo", "default")
    if not re.fullmatch(r"default|[0-9a-f]{32}", demo_id):
        demo_id = "default"
    chat = GroupChat(Scheduler(demo_database(demo_id)), model_mode="auto")

    st.title("SLAI-Coffee 排班工作台")
    st.caption(f"模拟门店 · 演示时间 {chat.agent.rules['demo_now'].replace('T', ' ')}")
    with st.sidebar:
        st.subheader("演示")
        if st.button("开启新演示"):
            st.query_params["demo"] = uuid4().hex
            st.rerun()
        st.caption("新演示从基础班表开始。之前的群消息和班表仍保存在原演示链接。")
        st.markdown("1. 林岚发「发烧了，明早来不了」并确认\n2. 切换到周楠或陈曦回复邀约\n3. 在工作台查看班表与变更单")

    channel, desk = st.columns([1.12, 1], gap="large")
    with desk:
        st.subheader("排班工作台")
        shift_key = f"shift_{demo_id}"
        if destination := st.session_state.pop("chat_destination", None):
            st.session_state[shift_key] = destination
        shift = st.selectbox(
            "高峰班段", [row["id"] for row in chat.agent.peaks],
            format_func=lambda key: shift_label(chat.get_shift(key)), key=shift_key,
        )
        state = chat.state(shift)
        roster, cases, orders, log = st.tabs(["班表", "补位进度", "变更单", "日志"])
        with roster:
            show_roster(state)
        with cases:
            show_cases(state)
        with orders:
            show_orders(state)
        with log:
            show_audit(state)
    with channel:
        show_group(chat, state, demo_id)


if __name__ == "__main__":
    main()
