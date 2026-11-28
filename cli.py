import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from group_chat import GroupChat
from intake import confirm_leave, prepare_leave
from scheduler import APPROVAL_PLANS, ROLES, STATUSES, Scheduler, demo_database


SCENARIOS = ("normal", "decline", "shortage", "additional")


def hours(minutes):
    return f"{minutes / 60:g} 小时"


def money(cents):
    return f"¥{cents / 100:.2f}"


def window(shift):
    return f"{shift['start'].replace('T', ' ')}–{shift['end'][11:]}"


def pending_invitation(case):
    invite = next((item for item in case["invitations"] if item["status"] == "pending"), None)
    if invite is None:
        raise ValueError("这条记录没有待回复邀请。")
    return invite


def show_board(agent, shift_id):
    board = agent.board(shift_id)
    print(f"高峰班表 · {window(agent.shifts[shift_id])}")
    for person in board["current"]["team"]:
        weekly = hours(board["weekly"][person["employee_id"]]) if person["employee_id"] else "—"
        print(f"  {ROLES[person['role']]} · {person['name'] or '缺岗'} · {window(person)} · {weekly}")
    print(f"班段人工成本 {money(board['current']['cost_cents'])} · {board['current']['staff_minutes'] / 60:g} 人时")


def show_case(agent, board, case):
    print(f"记录 #{case['id']} · {STATUSES[case['status']]} · {ROLES[case['role']]} · {window(case)}")
    if case["note"]:
        print(f"请假消息：{case['note']}")
    print("候补顺位与依据")
    rank = 0
    for row in case["ranking"]:
        if row["reasons"]:
            reason = "；".join(row["reasons"])
        else:
            rank += 1
            reason = f"第 {rank} 顺位"
        print(f"  {row['name']} · {money(row['cost_cents'])} · 预计 {hours(row['projected_minutes'])} · {reason}")
    if case["status"] == "waiting":
        invite = pending_invitation(case)
        print(f"当前邀请：{agent.employees[invite['employee_id']]['name']} · 截止 {invite['expires_at']}")
    if order := case["change_order"]:
        before, after = order["before"]["cost_cents"], order["after"]["cost_cents"]
        print(f"排班变更单 · 班段人工成本 {money(before)} → {money(after)}（{(after - before) / 100:+.2f} 元）")
        for person in order["weekly"]:
            print(f"  {person['name']}周工时 {hours(person['before'])} → {hours(person['after'])}")
    if case["status"] == "manager":
        for plan in APPROVAL_PLANS.values():
            print(f"待审批 · {plan['title']} · {plan['action']}")
    if case["approved_plan"]:
        print(f"已审批 · {APPROVAL_PLANS[case['approved_plan']]['title']}")
    for entry in reversed(board["audit"]):
        if entry["vacancy_id"] == case["id"] and entry["kind"] not in ("ranking",):
            print(f"  {entry['time']} UTC · {entry['message']}")


def _latest(agent, shift_id):
    return agent.board(shift_id)["cases"][0]


def run_demo(agent, scenario):
    preview = prepare_leave(agent, "发烧了，明早来不了", "E01", model_mode="local")
    shift_id = preview["shift_id"]
    confirm_leave(agent, preview)
    first = pending_invitation(_latest(agent, shift_id))
    if scenario == "normal":
        agent.reply(first["id"], True)
    else:
        agent.reply(first["id"], False, "明早有课")
        second = pending_invitation(_latest(agent, shift_id))
        agent.reply(second["id"], scenario != "shortage", "已有个人安排")
    board = agent.board(shift_id)
    show_case(agent, board, board["cases"][0])
    if scenario == "additional":
        preview = prepare_leave(agent, "周六早班有事，需要请假", "E03", model_mode="local")
        confirm_leave(agent, preview)
        board = agent.board(shift_id)
        show_case(agent, board, board["cases"][0])
    show_board(agent, shift_id)


def check_model(agent):
    previews = [
        prepare_leave(agent, message, "E01", model_mode="required")
        for message in ("发烧了，明早来不了", "周六 8 点到 12 点请假")
    ]
    expected = ("sat-morning", "E01")
    if any((draft["shift_id"], draft["employee_id"]) != expected for draft in previews):
        raise ValueError("模型返回结果未匹配预期早班。")
    confirm_leave(agent, previews[-1])
    candidate = next(row for row in _latest(agent, expected[0])["ranking"] if row["id"] == "E04")
    if not any("超过上限" in reason for reason in candidate["reasons"]):
        raise ValueError("模型自检通过解析，但排班规则未拦截超周工时候补。")
    print("两条模型返回均匹配周六早班，42 小时的候补仍被本地规则拦截。")


def prompt_leave(agent, model_mode):
    print("员工：" + "，".join(f"{key}={row['name']}" for key, row in agent.employees.items()))
    employee = input("员工编号 > ").strip().upper()
    if employee not in agent.employees:
        raise ValueError("员工编号无效。")
    while True:
        message = input("请假消息（如：发烧了，明早来不了；留空返回） > ").strip()
        if not message:
            return None
        preview = prepare_leave(agent, message, employee, model_mode=model_mode)
        print(f"请假预览 · {preview['name']} · {window(preview)} · {'、'.join(preview['roles']) or '取消该班段候补可用性'}")
        print(preview["summary"])
        choice = input("[1] 确认登记  [2] 修改消息  [0] 取消 > ").strip()
        while choice not in {"0", "1", "2"}:
            choice = input("请选择 1、2 或 0 > ").strip()
        if choice == "0":
            return None
        if choice == "1":
            print(confirm_leave(agent, preview))
            return preview["shift_id"]


def interactive(agent, model_mode):
    active = agent.active_shift(agent.now())
    shift_id = active["id"] if active else agent.peaks[-1]["id"]
    while True:
        print("\n[1] 查看班表  [2] 录入请假  [3] 员工回复  [4] 查看记录  [5] 店长审批  [6] 推进时间  [7] 重置案例  [0] 退出")
        try:
            action = input("> ").strip()
            if action == "0":
                return
            if action == "1":
                show_board(agent, shift_id)
                continue
            if action == "2":
                shift_id = prompt_leave(agent, model_mode) or shift_id
                continue
            if action == "6":
                value = input(f"当前 {agent.now()} · 输入分钟数或日期时间（如 2026-11-28 07:45） > ").strip()
                update = {"minutes": int(value)} if value.isascii() and value.isdecimal() else {"at": value.replace(" ", "T")}
                now = GroupChat(agent).advance_clock(update)
                active = agent.active_shift(now)
                if active:
                    shift_id = active["id"]
                print(f"演示时间 {now} · {window(active) if active else '暂无后续演示班次'}")
                continue
            if action == "7":
                _, generation = agent.clock()
                if input("当前案例的记录将清空。输入「确认重置」继续 > ").strip() == "确认重置":
                    GroupChat(agent).reset_case(confirmed=True, generation=generation)
                    active = agent.active_shift(agent.now())
                    shift_id = active["id"] if active else agent.peaks[-1]["id"]
                    print("案例已重置，已恢复初始班表和时间。")
                continue
            if action not in {"3", "4", "5"}:
                raise ValueError("请选择菜单中的编号。")
            board = agent.board(shift_id)
            if not board["cases"]:
                raise ValueError("请先登记请假。")
            print(" · ".join(f"#{case['id']} {STATUSES[case['status']]}" for case in board["cases"]))
            selected = input("记录编号 > ").strip().lstrip("#")
            case = next((case for case in board["cases"] if str(case["id"]) == selected), None)
            if case is None:
                raise ValueError("找不到该记录。")
            if action == "3":
                invite = pending_invitation(case)
                name = agent.employees[invite["employee_id"]]["name"]
                reply = input(f"{name}  [1] 同意  [2] 拒绝  [0] 返回 > ").strip()
                if reply == "0":
                    continue
                if reply not in {"1", "2"}:
                    raise ValueError("请选择 1、2 或 0。")
                note = input("拒绝原因（选填） > ") if reply == "2" else ""
                print(agent.reply(invite["id"], reply == "1", note))
            if action == "5":
                if case["status"] != "manager":
                    raise ValueError("该记录没有待审批预案。")
                options = dict(zip(("1", "2"), APPROVAL_PLANS))
                print("  ".join(f"[{key}] {APPROVAL_PLANS[plan]['title']}" for key, plan in options.items()))
                choice = input("批准哪个预案？[3] 驳回  [0] 返回 > ").strip()
                if choice == "0":
                    continue
                if choice not in {*options, "3"}:
                    raise ValueError("请选择菜单中的编号。")
                print(agent.decide(case["id"], choice != "3", options.get(choice, "borrow")))
            board = agent.board(shift_id)
            show_case(agent, board, next(row for row in board["cases"] if row["id"] == case["id"]))
        except (EOFError, KeyboardInterrupt):
            print()
            return
        except ValueError as exc:
            print(exc)


def main():
    parser = argparse.ArgumentParser(description="门店排班演示命令行")
    parser.add_argument("--db", type=Path, default=demo_database(), help="SQLite 数据库路径")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo", choices=SCENARIOS, help="用独立样例自动演示")
    mode.add_argument("--check-model", action="store_true", help="用模拟请假消息实测已配置的模型")
    parser.add_argument("--model", action="store_true", help="输入消息时优先使用已配置的模型")
    args = parser.parse_args()
    if args.demo or args.check_model:
        with TemporaryDirectory(prefix="slai-demo-") as folder:
            agent = Scheduler(Path(folder) / "demo.sqlite3")
            try:
                check_model(agent) if args.check_model else run_demo(agent, args.demo)
            except ValueError as exc:
                parser.exit(1, f"{exc}\n")
    else:
        interactive(Scheduler(args.db), "auto" if args.model else "local")


if __name__ == "__main__":
    main()
