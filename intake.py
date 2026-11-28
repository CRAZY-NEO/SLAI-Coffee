import json
import os
import re
import unicodedata
from datetime import datetime, timedelta
from urllib.request import Request, urlopen


def _match_event(agent, name, start, end):
    people = [row["id"] for row in agent.employees.values() if row["name"] == name]
    shifts = [row["id"] for row in agent.peaks if row["start"] == start and row["end"] == end]
    if len(people) != 1 or len(shifts) != 1:
        raise ValueError("无法唯一匹配员工和完整高峰班段，请切换到表单确认。")
    return shifts[0], people[0]


def _local_event(agent, message):
    text = unicodedata.normalize("NFKC", message)
    if not any(word in text for word in ("请假", "来不了", "不能上班", "无法到岗")):
        raise ValueError("请写清请假意图，或切换到表单。")
    names = {employee["name"] for employee in agent.employees.values() if employee["name"] in text}
    if len(names) != 1:
        raise ValueError("请填写一名明确的员工，或切换到表单。")

    ranges = re.findall(r"(\d{1,2})(?::([0-5]\d)|\s*点)\s*(?:到|至|[-–—~～])\s*(\d{1,2})(?::([0-5]\d)|\s*点)", text)
    dates = re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", text)
    tomorrow = any(word in text for word in ("明早", "明天", "次日"))
    if len(ranges) != 1 or len(dates) + tomorrow != 1 or any(word in text for word in ("下午", "晚上", "后天")):
        raise ValueError("请提供明确日期和完整时段，例如「林岚明早 8 点到 12 点请假」。")
    start_hour, start_minute, end_hour, end_minute = ranges[0]
    date = dates[0] if dates else (
        datetime.fromisoformat(agent.rules["demo_now"]).date() + timedelta(days=1)
    ).isoformat()
    return _match_event(
        agent, names.pop(),
        f"{date}T{int(start_hour):02}:{start_minute or '00'}",
        f"{date}T{int(end_hour):02}:{end_minute or '00'}",
    )


def parse_leave(agent, message):
    """Resolve one proposed event. The manager still has to submit it."""
    text = message.strip()
    if not text or len(text) > 500:
        raise ValueError("请输入 1 至 500 字的请假消息。")
    endpoint = os.environ.get("SLAI_MODEL_URL")
    model = os.environ.get("SLAI_MODEL_NAME")
    if endpoint and model:
        try:
            return _model_event(agent, text, endpoint, model)
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            return (*_local_event(agent, text), "模型未返回可用结果，已用本地规则识别。请核对后提交。")
    return (*_local_event(agent, text), "本地规则已识别，请核对后提交。")


def _model_event(agent, text, endpoint, model):
    names = "、".join(row["name"] for row in agent.employees.values())
    instructions = (
        "你只负责提取一条员工请假事件。请只输出 JSON 对象，字段为 employee_name、start、end。"
        "时间格式为 YYYY-MM-DDTHH:MM。信息不明确、涉及多人或不是请假时返回空对象。"
        f"门店演示时间为 {agent.rules['demo_now']}，员工名单为 {names}。"
    )
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": text}],
    }
    headers = {"Content-Type": "application/json"}
    if key := os.environ.get("SLAI_MODEL_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"
    request = Request(endpoint, json.dumps(payload).encode("utf-8"), headers)
    with urlopen(request, timeout=8) as response:
        data = json.loads(response.read(64_000))
    event = json.loads(data["choices"][0]["message"]["content"])
    matched = _match_event(agent, event["employee_name"], event["start"], event["end"])
    return (*matched, "模型已提取请假信息，请核对后提交。")
