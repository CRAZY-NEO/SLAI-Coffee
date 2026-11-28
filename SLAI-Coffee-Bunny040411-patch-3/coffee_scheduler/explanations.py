"""Read-only scheduling facts for the chat assistant."""
import json
import re

from rules import hours, money, rule
from schedule import coverage, current_window, label, roster
from store import demo_time, rows
from workflow import case_window, one


def current_case(db, names, window):
    cases = rows(db, """SELECT * FROM cases WHERE status NOT IN
                        ('已替换','已撤回','时段已过','班次已变化','已调整请假时段')
                        ORDER BY rowid DESC LIMIT 12""")
    for case in cases:
        if case["employee"] in names or any(
            offer["employee"] in names
            for offer in rows(db, """SELECT employee FROM offers WHERE case_id=?
                                    UNION SELECT employee FROM volunteers WHERE case_id=?""", (case["id"], case["id"]))
        ):
            return case
    if names:
        return cases[0] if cases else None
    if window:
        return next((c for c in cases if c["status"] != "待本人确认" and case_window(db, c)["start"] < window["end"]
                     and case_window(db, c)["end"] > window["start"]), None)
    return None


def facts_for(db, question, sender):
    names = {item["id"]: item["name"] for item in rows(db, "SELECT id,name FROM employees")}
    mentioned = [key for key, name in names.items() if name in question]
    focus = mentioned or ([sender] if "我" in question and sender in names else [])
    policy = rule(db)
    window = current_window(db)
    team = roster(db, window)
    result = {
        "班次": label(window["start"], window["end"]) if window else "后续暂无演示班次",
        "记录时间": demo_time(db),
        "在岗": [{"姓名": item["name"], "岗位": item["role"]} for item in team],
        "岗位人数": [{"岗位": item["role"], "在岗": item["filled"], "最低": item["needed"]}
                    for item in coverage(db)],
        "当前规则": {
            "正常工时阈值": hours(policy["threshold"]),
            "个人周上限": hours(policy["cap"]),
            "加班倍率": policy["multiplier"] + " 倍",
            "持证资深代兼职": "允许" if policy["senior_covers_part"] else "关闭",
            "回复期限": "每次邀约取距开班时间的三分之一，向上取整到分钟，最晚到开班。",
            "排序": "先检查资质、空闲、冲突和工时，再按补班报价、加班分钟和员工编号排序。",
        },
        "询问对象": [names[employee] for employee in focus],
    }
    case = current_case(db, focus, window)
    if case is None:
        if window:
            if team and all(item["version"] == 1 for item in team) and all(
                row["在岗"] >= row["最低"] for row in result["岗位人数"]
            ):
                result["安排来源"] = "演示基础班表。"
                result["配置依据"] = "基础班表按该班次的最低岗位人数配置，当前满足最低人数。"
                result["个人选择依据"] = "基础班表未记录为何安排这些员工的个别决策。"
        return result
    cid = case["id"]
    record = {"请假人": names[case["employee"]], "岗位": case["role"], "状态": case["status"],
              "时段": label(**case_window(db, case))}
    record["邀约"] = [
        {"姓名": names[offer["employee"]], "状态": offer["status"], "发出": offer["invited_at"],
         "截止": offer["expires_at"], "回复": offer["replied_at"], "关闭时间": offer["closed_at"],
         "说明": offer["reason"]}
        for offer in rows(db, """SELECT employee,status,invited_at,expires_at,replied_at,closed_at,reason
                                 FROM offers WHERE case_id=? ORDER BY rowid""", (cid,))
    ]
    record["自愿报名"] = [
        {"姓名": names[item["employee"]], "状态": item["status"], "说明": item["reason"]}
        for item in rows(db, "SELECT employee,status,reason FROM volunteers WHERE case_id=? ORDER BY rowid", (cid,))
    ]
    ranked = one(db, """SELECT data FROM audit WHERE case_id=? AND kind IN ('候选筛选','提交前复核')
                        ORDER BY seq DESC LIMIT 1""", (cid,))
    entries = json.loads(ranked["data"])["ranking"] if ranked else []
    record["候补校验"] = []
    for index, item in enumerate(entries, start=1):
        candidate = {"姓名": item["name"], "未通过原因": item["reasons"]}
        if not item["reasons"]:
            candidate.update(顺位=index, 原周工时=hours(item["before"]), 补后周工时=hours(item["after"]),
                             加班=hours(item["overtime"]), 补班报价=money(item["pay"]) + " 元")
        record["候补校验"].append(candidate)
    if case["order_json"]:
        order = json.loads(case["order_json"])
        replacement = order["replacement"]
        record["已确认替补"] = {
            "姓名": order["new_name"],
            "来源": order.get("source", "接受邀约"),
            "原周工时": hours(replacement["before"]),
            "补后周工时": hours(replacement["after"]),
            "加班": hours(replacement["overtime"]),
            "工资": money(replacement["pay"]) + " 元",
            "原班工资": money(order["original"]["pay"]) + " 元",
            "工资差额": money(order["delta"]) + " 元",
            "基础工资": money(replacement["base"]) + " 元",
            "加班溢价": money(replacement["premium"]) + " 元",
            "采用的周上限": hours(order["rule"]["cap"]),
        }
    escalation = one(db, """SELECT data FROM audit WHERE case_id=? AND kind='申请跨店借调'
                            ORDER BY seq DESC LIMIT 1""", (cid,))
    if escalation:
        record["升级原因"] = json.loads(escalation["data"]).get("reason") or "合规候补已用尽"
    result["相关事件"] = record
    return result


def local_explanation(facts, question):
    case = facts.get("相关事件")
    policy = facts["当前规则"]
    if re.search(r"(工时|工资|报价|加班).{0,4}(怎么算|怎么计算|如何计算)|如何计算.{0,4}(工时|工资|报价|加班)", question):
        return (f"单人周上限为 {policy['个人周上限']}。补班工资按时薪和补班时间计算，"
                f"此次补班跨过 {policy['正常工时阈值']} 的部分按 {policy['加班倍率']} 计薪。")
    if re.search(r"(回复|邀约).{0,5}(多久|期限|截止)|等多久", question):
        return policy["回复期限"]
    if not case:
        if facts.get("安排来源"):
            planned = "、".join(f"{row['最低']} 名{row['岗位']}" for row in facts["岗位人数"])
            assigned = "、".join(f"{row['姓名']}（{row['岗位']}）" for row in facts["在岗"])
            return (f"这班沿用基础班表。门店最低需要 {planned}，当前的 {assigned} 满足该配置。"
                    + facts["个人选择依据"])
        coverage_text = "、".join(f"{row['岗位']}在岗 {row['在岗']} 人，最低需 {row['最低']} 人"
                                 for row in facts["岗位人数"])
        return f"这班还没有请假补位记录。目前{coverage_text}。" if coverage_text else facts["班次"] + "。"
    if case["状态"] == "已恢复原班":
        return f"{case['请假人']}撤销了 {case['时段']} 的请假并已恢复原班。待回复的补班邀约已取消。"
    lines = []
    replacement = case.get("已确认替补")
    if replacement:
        assignment = "自愿报名后按候补顺位接班" if replacement["来源"] == "自愿补班" else "已确认接班"
        lines.append(f"{replacement['姓名']}{assignment}并通过资质、空闲和冲突复核，"
                     f"补班后周工时为 {replacement['补后周工时']}，"
                     f"岗位补班工资为 {replacement['工资']}。")
    else:
        lines.append(f"{case['请假人']}的{case['岗位']}缺岗事件当前为「{case['状态']}」。")
        if reason := case.get("升级原因"):
            lines.append(f"{reason}，因此提交了跨店借调。")
        else:
            offer = next((offer for offer in case["邀约"] if offer["状态"] == "待回复"), None)
            if offer:
                deadline = offer["截止"]
                timing = f"，截止到 {deadline[11:16]}" if deadline else ""
                lines.append(f"系统正在等{offer['姓名']}回复{timing}。")
    focus = facts["询问对象"]
    for registration in case.get("自愿报名", []):
        if registration["姓名"] in focus:
            detail = registration["说明"] or "按候补顺位等待复核"
            lines.append(f"{registration['姓名']}的自愿报名状态为「{registration['状态']}」，{detail}。")
    for candidate in case["候补校验"]:
        if candidate["姓名"] in focus and candidate["未通过原因"]:
            lines.append(f"{candidate['姓名']}未入选，原因是{'、'.join(candidate['未通过原因'])}。")
    return "".join(lines)
