import json
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import streamlit as st

from intake import confirm_leave, prepare_leave
from scheduler import APPROVAL_PLANS, ROLES, STATUSES, Scheduler, demo_database


INVITATIONS = {"pending": "等待回复", "accepted": "已同意", "declined": "已拒绝", "invalid": "已失效"}


def money(cents):
    return f"¥{cents / 100:,.2f}"


def window(shift):
    return f"{shift['start'][:10]} · {shift['start'][11:16]}–{shift['end'][11:16]}"


def rows(team):
    return [
        {"岗位": ROLES[person["role"]], "员工": person["name"] or "待补班", "班段成本": money(person["cost_cents"])}
        for person in team
    ]


def table(data):
    st.dataframe(data, hide_index=True, width="stretch")


def finish_action(message):
    st.session_state["action_message"] = message
    st.rerun()


def show_board(agent, board):
    st.subheader("高峰班表")
    current = board["current"]
    open_roles = [ROLES[row["role"]] for row in current["team"] if row["employee_id"] is None]
    if open_roles:
        st.warning(f"缺 {len(open_roles)} 人 · {'、'.join(open_roles)}")
    else:
        st.success("人员配置齐全")
    table(rows(current["team"]))
    st.caption(
        f"当前已排人工成本 {money(current['cost_cents'])} · "
        f"覆盖 {current['staff_minutes'] / 60:g} 人时"
    )
    requirements = " + ".join(
        f"{count} 名{ROLES[role]}" for role, count in agent.rules["peak_staffing"].items()
    )
    st.caption(f"高峰最低配置 · {requirements}")


def show_intake(agent, shift):
    st.subheader("登记请假")
    mode = st.radio("录入方式", ["请假消息", "手动表单"], horizontal=True, label_visibility="collapsed")
    if mode == "手动表单":
        with st.form("leave_form"):
            employee = st.selectbox("员工", list(agent.employees), format_func=lambda key: agent.employees[key]["name"])
            note = st.text_input("请假说明（选填）", max_chars=500)
            if st.form_submit_button("确认登记", type="primary"):
                finish_action(agent.record_leave(shift["id"], employee, note))
        return

    selected = st.selectbox(
        "请假员工（选填）", [None, *agent.employees],
        format_func=lambda key: agent.employees[key]["name"] if key else "从消息识别",
    )
    text = st.text_area("员工消息", value="林岚发烧，明早来不了", max_chars=500, height=94)
    if st.button("识别请假信息", key="parse_leave"):
        st.session_state.pop("leave_draft", None)
        try:
            with st.spinner("正在识别"):
                draft = prepare_leave(agent, text, selected)
            st.session_state["leave_draft"] = (selected, draft)
        except ValueError as exc:
            st.warning(str(exc))
    draft = st.session_state.get("leave_draft")
    if draft and draft[0] == selected and draft[1]["message"] == text:
        _, preview = draft
        st.info(f"{preview['name']} · {window(preview)}")
        st.caption(preview["summary"])
        if st.button("确认登记", key="confirm_message", type="primary"):
            st.session_state.pop("leave_draft", None)
            try:
                finish_action(confirm_leave(agent, preview))
            except ValueError as exc:
                st.warning(str(exc))


def show_ranking(case):
    st.subheader("候补筛选")
    if not case["ranking"]:
        st.caption("暂无筛选记录。")
        return
    results = []
    rank = 0
    for row in case["ranking"]:
        if not row["reasons"]:
            rank += 1
        results.append({
            "员工": row["name"],
            "排序或拦截原因": "、".join(row["reasons"]) if row["reasons"] else f"候补第 {rank} 位",
            "预计周工时": f"{row['projected_minutes'] / 60:g} / {row['cap_minutes'] / 60:g} 小时",
            "接班成本": money(row["cost_cents"]),
        })
    table(results)


def show_reply(agent, case, shift):
    pending = next((item for item in case["invitations"] if item["status"] == "pending"), None)
    if pending:
        name = agent.employees[pending["employee_id"]]["name"]
        st.subheader(f"等待{name}回复")
        st.caption(f"模拟邀请 · {window(shift)} · {ROLES[case['role']]}")
        with st.form(f"reply_{pending['id']}"):
            note = st.text_input("拒绝原因（选填）", placeholder="例如：明早有课", max_chars=500)
            yes, no = st.columns(2)
            accepted = yes.form_submit_button("模拟同意", type="primary", width="stretch")
            declined = no.form_submit_button("模拟拒绝", width="stretch")
            if accepted or declined:
                finish_action(agent.reply(pending["id"], accepted, note))
    if case["status"] in ("manager", "approved", "denied"):
        st.subheader("应急预案")
        st.warning(f"仍缺 1 名{ROLES[case['role']]} · {window(shift)}")
        if case["status"] == "manager":
            plan_id = st.radio(
                "选择预案", list(APPROVAL_PLANS),
                format_func=lambda key: APPROVAL_PLANS[key]["title"], key=f"plan_{case['id']}",
            )
            st.caption(APPROVAL_PLANS[plan_id]["action"])
            approve, deny = st.columns(2)
            if approve.button("批准预案", key=f"approve_{case['id']}", type="primary", width="stretch"):
                finish_action(agent.decide(case["id"], True, plan_id))
            if deny.button("驳回预案", key=f"deny_{case['id']}", width="stretch"):
                finish_action(agent.decide(case["id"], False))
        elif case["approved_plan"]:
            plan = APPROVAL_PLANS[case["approved_plan"]]
            st.info(f"已审批 · {plan['title']}")
            st.caption(plan["action"])
        else:
            st.info(STATUSES[case["status"]])
        if case["contingency"]:
            st.caption(case["contingency"]["fallback"])
    if case["invitations"]:
        with st.expander("邀约记录"):
            table([
                {"员工": agent.employees[row["employee_id"]]["name"], "状态": INVITATIONS[row["status"]],
                 "说明": row["note"] or "—"}
                for row in case["invitations"]
            ])


def show_change_order(case):
    order = case["change_order"]
    if not order:
        return
    st.subheader("排班变更单")
    before, after = order["before"], order["after"]
    delta = after["cost_cents"] - before["cost_cents"]
    st.markdown(
        f"班段人工成本 **{money(before['cost_cents'])} → {money(after['cost_cents'])}**"
        f"（{delta / 100:+,.2f} 元）。"
    )
    first, second = st.columns(2)
    with first:
        st.caption(f"请假前 · {before['staff_minutes'] / 60:g} 人时")
        table(rows(before["team"]))
    with second:
        st.caption(f"确认后 · {after['staff_minutes'] / 60:g} 人时")
        table(rows(after["team"]))
    table([
        {"员工": row["name"], "调整前周工时": f"{row['before'] / 60:g} 小时",
         "调整后周工时": f"{row['after'] / 60:g} 小时"}
        for row in order["weekly"]
    ])
    st.caption("变更依据 · 候补同意，资质、整段可用性、排班冲突和周工时复核通过。")
    st.download_button(
        "下载变更单", json.dumps(order, ensure_ascii=False, indent=2),
        file_name=f"schedule-change-{case['id']}.json", mime="application/json",
    )


def show_audit(board):
    with st.expander("处理日志"):
        if not board["audit"]:
            st.caption("登记第一条请假后，这里会记录筛选和处理过程。")
            return
        for event in board["audit"]:
            stamp = datetime.fromisoformat(event["time"]).replace(tzinfo=timezone.utc)
            local = stamp.astimezone(timezone(timedelta(hours=8))).strftime("%m-%d %H:%M:%S")
            label = f"{local} · {event['message']}"
            detail = json.loads(event["detail"]) if event["detail"] else {}
            if isinstance(detail, dict):
                reason = detail.get("reason") or detail.get("note")
                if reason:
                    label += f"（{reason}）"
            st.text(label)


def main():
    st.set_page_config(page_title="SLAI-Coffee 排班工作台", layout="wide")
    demo_id = st.query_params.get("demo", "default")
    if not re.fullmatch(r"default|[0-9a-f]{32}", demo_id):
        demo_id = "default"
    agent = Scheduler(demo_database(demo_id))

    st.title("SLAI-Coffee 排班工作台")
    st.caption(f"模拟门店 · 演示时钟 {agent.rules['demo_now'].replace('T', ' ')}")
    with st.sidebar:
        st.subheader("演示")
        if st.button("开启新演示"):
            st.session_state.pop("leave_draft", None)
            st.query_params["demo"] = uuid4().hex
            st.rerun()
        st.caption("新演示从基础班表开始。之前的班表和日志仍保存在原演示链接。")
        st.markdown("**推荐演示顺序**")
        st.markdown("1. 登记林岚请假\n2. 模拟周楠拒绝、陈曦同意\n3. 追加陈曦请假并选择应急预案")

    if message := st.session_state.pop("action_message", None):
        st.success(message)
    shift = st.selectbox("演示高峰班段", agent.peaks, format_func=window)
    board = agent.board(shift["id"])
    schedule, intake = st.columns([1.55, 1], gap="large")
    with schedule:
        show_board(agent, board)
    with intake:
        show_intake(agent, shift)

    if board["cases"]:
        st.divider()
        active, history = st.columns([1.55, 1], gap="large")
        with active:
            case_ids = [case["id"] for case in board["cases"]]
            case_map = {case["id"]: case for case in board["cases"]}

            def case_label(case_id):
                case = case_map[case_id]
                return f"{agent.employees[case['departed']]['name']}请假 · {ROLES[case['role']]} · {STATUSES[case['status']]}"

            choice = st.selectbox("处理记录", case_ids, format_func=case_label, key=f"cases_{demo_id}_{case_ids[0]}")
            case = case_map[choice]
            show_ranking(case)
        with history:
            show_reply(agent, case, shift)
        show_change_order(case)
    show_audit(board)


if __name__ == "__main__":
    main()
