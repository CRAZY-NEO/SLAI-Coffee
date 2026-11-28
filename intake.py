import json
import os
import re
import unicodedata
from datetime import date, datetime, timedelta
from urllib.request import Request, urlopen


_CLOCK = re.compile(r"(?<!\d)(\d{1,2})\s*(?::(\d{2})(?!\d)|[点时時](?:\s*(半|\d{1,2}\s*分))?)")
_RANGE_JOIN = re.compile(r"\s*(?:到|至|[-–—~～])\s*")
_WEEKDAY = re.compile(r"(?:(上|下|本|这)(?:个)?)?(?:周|星期)([一二三四五六日天])")


def _employee_id(agent, text, selected=None, extracted=None):
    names = {row["name"] for row in agent.employees.values() if row["name"] in text}
    if extracted is not None:
        names.add(extracted)
    if len(names) > 1:
        raise ValueError("消息中有多个员工，或填写的员工与消息不一致。")
    if selected is not None:
        employee = agent.employees.get(selected)
        if not employee or (names and employee["name"] not in names):
            raise ValueError("请核对所选员工与消息里的姓名。")
        return selected
    people = [row["id"] for row in agent.employees.values() if row["name"] in names]
    if len(people) != 1:
        raise ValueError("请填写一名明确的员工，或先选择员工。")
    return people[0]


def _dates(text, reference):
    dates = {date.fromisoformat(value) for value in re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", text)}
    for pattern, days in (("昨天|昨早", -1), ("今天|今日|今早|今晚", 0),
                          ("明[天日早晨晚]|次日", 1), ("后天", 2)):
        if re.search(pattern, text):
            dates.add(reference + timedelta(days=days))
    monday = reference - timedelta(days=reference.weekday())
    for modifier, day in _WEEKDAY.findall(text):
        weekday = min("一二三四五六日天".index(day), 6)
        if modifier:
            offset = {"上": -7, "下": 7, "本": 0, "这": 0}[modifier]
            dates.add(monday + timedelta(days=weekday + offset))
        else:
            dates.add(reference + timedelta(days=(weekday - reference.weekday()) % 7))
    if len(dates) != 1:
        raise ValueError("请提供一个明确日期，例如「明早」或「周六早班」。")
    return dates.pop().isoformat()


def _time_range(text):
    clocks = list(_CLOCK.finditer(text))
    if not clocks:
        return None
    if len(clocks) != 2 or not _RANGE_JOIN.fullmatch(text[clocks[0].end():clocks[1].start()]):
        raise ValueError("请写出完整起止时间，例如 08:00–12:00。")
    times = []
    for clock in clocks:
        hour, minute, chinese = clock.groups()
        mins = 30 if chinese == "半" else int(minute or (chinese or "0").removesuffix("分").strip())
        if int(hour) > 23 or mins > 59:
            raise ValueError("请使用有效的 24 小时制时间。")
        times.append(f"{int(hour):02}:{mins:02}")
    return tuple(times)


def _period(text):
    periods = [period for period, pattern in (
        ("morning", "早班|早上|上午|明早|明晨|今早|昨早"),
        ("afternoon", "下午|午班"), ("evening", "晚班|晚上|明晚|今晚"),
    ) if re.search(pattern, text)]
    if len(periods) > 1:
        raise ValueError("消息中有多个时段，请明确请假的班次。")
    return periods[0] if periods else None


def _match_shift(agent, day, time_range=None, period=None):
    def same_period(shift):
        hour = int(shift["start"][11:13])
        return period is None or {
            "morning": hour < 12, "afternoon": 12 <= hour < 18,
            "evening": hour >= 18, "later": hour >= 12,
        }.get(period, False)

    if not time_range and period not in ("morning", "afternoon", "evening", "later"):
        raise ValueError("请补充早班、晚班或完整起止时间。")
    shifts = [
        row["id"] for row in agent.peaks
        if row["start"][:10] == day and same_period(row)
        and (not time_range or (row["start"][11:16], row["end"][11:16]) == tuple(time_range))
    ]
    if len(shifts) != 1:
        raise ValueError("无法唯一匹配完整高峰班段，请核对时段或按班段登记。")
    return shifts[0]


def _local_event(agent, text, selected):
    if "取消请假" in text or not any(word in text for word in ("请假", "来不了", "不能上班", "无法到岗")):
        raise ValueError("请写清请假意图，或按班段登记。")
    employee = _employee_id(agent, text, selected)
    reference = datetime.fromisoformat(agent.rules["demo_now"]).date()
    return _match_shift(agent, _dates(text, reference), _time_range(text), _period(text)), employee


def parse_leave(agent, message, employee_id=None, *, model_mode="auto"):
    """Resolve an employee and shift for manager review."""
    text = unicodedata.normalize("NFKC", message.strip())
    if not text or len(text) > 500:
        raise ValueError("请输入 1 至 500 字的请假消息。")
    endpoint = os.environ.get("SLAI_MODEL_URL")
    model = os.environ.get("SLAI_MODEL_NAME")
    if model_mode == "required" and not (endpoint and model):
        raise ValueError("请先设置 SLAI_MODEL_URL 和 SLAI_MODEL_NAME。")
    if model_mode != "local" and endpoint and model:
        try:
            return _model_event(agent, text, employee_id, endpoint, model)
        except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
            if model_mode == "required":
                raise ValueError("模型未能解析到有效班次，请检查模型配置与返回内容。") from exc
            return (*_local_event(agent, text, employee_id), "模型未返回可用结果，已用本地规则识别。请核对后提交。")
    return (*_local_event(agent, text, employee_id), "本地规则已识别，请核对后提交。")


def prepare_leave(agent, message, employee_id, *, shift_id=None, model_mode="auto"):
    if shift_id is None:
        shift_id, employee_id, summary = parse_leave(agent, message, employee_id, model_mode=model_mode)
    else:
        summary = "已按所选班段预览，请核对后提交。"
    return {**agent.preview_leave(shift_id, employee_id), "message": message, "summary": summary}


def confirm_leave(agent, preview):
    return agent.record_leave(
        preview["shift_id"], preview["employee_id"], preview["message"], expected_slots=preview["expected_slots"],
    )


def _model_event(agent, text, employee_id, endpoint, model):
    selected = agent.employees.get(employee_id) if employee_id is not None else None
    names = "、".join(row["name"] for row in agent.employees.values())
    instructions = (
        "只从用户消息提取一条请假事件，输出纯 JSON。字段为 employee_name、date、start、end、period。"
        "date 用 YYYY-MM-DD，start 和 end 用 YYYY-MM-DDTHH:MM。"
        "短句只有时段时，将起止置空，period 使用 morning、afternoon 或 evening。"
        "信息不明确、涉及多人或不是请假时返回空对象。"
        f"演示时间为 {agent.rules['demo_now']}，员工名单为 {names}。"
    )
    if selected:
        instructions += f"店长已选择员工 {selected['name']}；消息未提姓名时可沿用。"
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
    if not isinstance(event, dict):
        raise ValueError("模型未返回请假对象。")
    employee = _employee_id(agent, text, employee_id, event.get("employee_name"))
    start, end = event.get("start"), event.get("end")
    if start is not None or end is not None:
        shifts = [row["id"] for row in agent.peaks if (row["start"], row["end"]) == (start, end)]
        if len(shifts) != 1:
            raise ValueError("无法匹配模型返回的完整班段。")
        shift_id = shifts[0]
    else:
        shift_id = _match_shift(agent, event.get("date"), period=event.get("period"))
    return shift_id, employee, "模型已提取请假信息，请核对后提交。"
