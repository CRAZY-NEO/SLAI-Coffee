import re
import unicodedata
from datetime import date, datetime, timedelta

from model_api import ModelConfig, request_json


_CHINESE_DIGITS = "零〇一二两三四五六七八九十"
_TIME_NUMBER = rf"(?:\d{{1,2}}|[{_CHINESE_DIGITS}]+)"
_CLOCK = re.compile(
    rf"(?<!\d)(\d{{1,2}})\s*:(\d{{2}})(?!\d)|"
    rf"(?<![\d{_CHINESE_DIGITS}])({_TIME_NUMBER})\s*[点时時](?:\s*(半|{_TIME_NUMBER}\s*分))?"
)
_RANGE_JOIN = re.compile(r"\s*(?:到|至|[-–—~～])\s*")
_PM = re.compile(r"下午|午后|傍晚|今晚|明晚|晚上|晚班")
_WEEKDAY = re.compile(r"(?:(上|下|本|这)(?:个)?)?(?:周|星期)([一二三四五六日天])")
_DATE_REPLY = re.compile(
    r"(?:是|就)?\s*(?:\d{4}-\d{2}-\d{2}|(?:\d{4}年)?\d{1,2}月\d{1,2}(?:日|号)|"
    r"今天|今日|今早|今晚|明天|明日|明早|明晚|后天|(?:上|本|这|下)?(?:周|星期)[一二三四五六日天])"
    r"(?:那天|上午|下午|早班|晚班)?[。.!！]?"
)
_PARTIAL_LEAVE = re.compile(r"半班|半天|部分时段|晚到|迟到|早退|以后|之后|之前|只(?:能|请)")

def is_date_reply(text):
    return _DATE_REPLY.fullmatch(unicodedata.normalize("NFKC", text.strip())) is not None

def mentioned_dates(text, now):
    return _date_candidates(unicodedata.normalize("NFKC", text), datetime.fromisoformat(now).date())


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


def _date_candidates(text, reference):
    dates = {date.fromisoformat(value) for value in re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", text)}
    for year, month, day in re.findall(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})(?:日|号)", text):
        dates.add(date(int(year or reference.year), int(month), int(day)))
    for pattern, days in (("昨天|昨早", -1), ("今天|今日|今早|今晚", 0),
                          ("明[天日早晨晚儿]|次日", 1), ("后天", 2)):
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
    return dates


def _dates(text, reference):
    dates = _date_candidates(text, reference)
    if len(dates) != 1:
        raise ValueError("请提供一个明确日期，例如「明早」或「周六早班」。")
    return dates.pop().isoformat()


def _time_number(value):
    if value.isdigit():
        return int(value)
    digits = dict(zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
    if "十" in value:
        tens, ones = value.split("十", 1)
        if (tens and tens not in digits) or (ones and ones not in digits):
            raise ValueError("请用数字填写明确的班次时间。")
        return (digits[tens] if tens else 1) * 10 + digits.get(ones, 0)
    if value not in digits:
        raise ValueError("请用数字填写明确的班次时间。")
    return digits[value]


def _time_range(text):
    clocks = list(_CLOCK.finditer(text))
    if not clocks:
        return None
    if len(clocks) != 2 or not _RANGE_JOIN.fullmatch(text[clocks[0].end():clocks[1].start()]):
        raise ValueError("请写出完整起止时间，例如 08:00–12:00。")
    return tuple(_clock_time(clock, afternoon=bool(_PM.search(text[:clock.start()]))) for clock in clocks)


def _clock_time(clock, *, afternoon=False):
    clock_hour, minute, word_hour, chinese = clock.groups()
    hour = _time_number(clock_hour or word_hour)
    if word_hour and afternoon and 1 <= hour < 12:
        hour += 12
    mins = 30 if chinese == "半" else _time_number(minute or (chinese or "0").removesuffix("分").strip())
    if hour > 23 or mins > 59:
        raise ValueError("请使用有效的 24 小时制时间。")
    return f"{hour:02}:{mins:02}"


def _period(text):
    periods = [period for period, pattern in (
        ("morning", "早班|早上|上午|明早|明晨|今早|昨早|开店那班"),
        ("afternoon", "下午|午班"), ("evening", "晚班|晚上|明晚|今晚"),
    ) if re.search(pattern, text)]
    if len(periods) > 1:
        raise ValueError("消息中有多个时段，请明确请假的班次。")
    return periods[0] if periods else None


def _same_period(shift, period):
    hour = int(shift["start"][11:13])
    return period is None or {
        "morning": hour < 12, "afternoon": 12 <= hour < 18,
        "evening": hour >= 16, "later": hour >= 12,
    }.get(period, False)


def _match_shift(agent, day, time_range=None, period=None, *, allow_partial=False):
    if not allow_partial and not time_range and period not in ("morning", "afternoon", "evening", "later"):
        raise ValueError("请补充早班、晚班或完整起止时间。")
    shifts = [
        row["id"] for row in agent.peaks
        if row["start"][:10] == day and _same_period(row, period)
        and (not time_range or (row["start"][11:16], row["end"][11:16]) == tuple(time_range)
             or (allow_partial and row["start"][11:16] <= time_range[0] < time_range[1] <= row["end"][11:16]))
    ]
    if len(shifts) != 1:
        raise ValueError("无法唯一匹配高峰班次，请核对日期和起止时间。")
    return shifts[0]


def validate_mentioned_shift(agent, message, shift, *, allow_start_only=False, require_date=False, now=None):
    """Any date or time stated in a chat reply must match the complete shift."""
    text = unicodedata.normalize("NFKC", message)
    reference = datetime.fromisoformat(now or agent.now()).date()
    days = _date_candidates(text, reference)
    clocks = list(_CLOCK.finditer(text))
    if allow_start_only and len(clocks) == 1:
        same_hours = _clock_time(clocks[0], afternoon=bool(_PM.search(text[:clocks[0].start()]))) == shift["start"][11:16]
    else:
        times = _time_range(text)
        same_hours = not times or times == (shift["start"][11:16], shift["end"][11:16])
    same_day = (not days and not require_date) or days == {date.fromisoformat(shift["start"][:10])}
    if not (same_day and same_hours and _same_period(shift, _period(text))):
        raise ValueError("消息中的日期或时段与待处理班次不一致。")


def leave_window(shift, message):
    text = unicodedata.normalize("NFKC", message)
    times = _time_range(text)
    if times is None:
        if _PARTIAL_LEAVE.search(text):
            raise ValueError("请写出请假的起止时间，例如「09:00–11:00」。")
        return shift["start"], shift["end"]
    start, end = (f"{shift['start'][:10]}T{point}" for point in times)
    if not shift["start"] <= start < end <= shift["end"]:
        raise ValueError("请假起止时间必须在同一个高峰班次内。")
    return start, end


def _local_event(agent, text, selected, now, allow_partial):
    if "取消请假" in text or not any(word in text for word in ("请假", "来不了", "不能上班", "无法到岗", "撑不住")):
        raise ValueError("请写清请假意图，或按班段登记。")
    employee = _employee_id(agent, text, selected)
    reference = datetime.fromisoformat(now).date()
    return _match_shift(agent, _dates(text, reference), _time_range(text), _period(text),
                        allow_partial=allow_partial), employee


def parse_leave(agent, message, employee_id=None, *, model_mode="auto", model_config=None, on_model_failure=None,
                now=None, allow_partial=False):
    """Resolve an employee and shift for manager review."""
    text = unicodedata.normalize("NFKC", message.strip())
    if not text or len(text) > 500:
        raise ValueError("请输入 1 至 500 字的请假消息。")
    now = now or agent.now()
    if model_mode != "local":
        try:
            config = model_config or ModelConfig.from_environment()
            if config:
                return _model_event(agent, text, employee_id, config, now, allow_partial)
        except ValueError as exc:
            if model_mode == "required":
                raise ValueError(f"模型未能解析到有效班次：{exc}") from None
            if on_model_failure:
                on_model_failure(str(exc))
            return (*_local_event(agent, text, employee_id, now, allow_partial), "模型未返回可用结果，已用本地规则识别。请核对后提交。")
        if model_mode == "required":
            raise ValueError("请先设置 SLAI_MODEL_URL 和 SLAI_MODEL_NAME。")
    return (*_local_event(agent, text, employee_id, now, allow_partial), "本地规则已识别，请核对后提交。")


def prepare_leave(agent, message, employee_id, *, shift_id=None, model_mode="auto"):
    window = None
    if shift_id is None:
        shift_id, employee_id, summary = parse_leave(agent, message, employee_id, model_mode=model_mode, allow_partial=True)
        window = leave_window(agent.shifts[shift_id], message)
    else:
        summary = "已按所选班段预览，请核对后提交。"
    return {**agent.preview_leave(shift_id, employee_id, window=window), "message": message, "summary": summary}


def confirm_leave(agent, preview):
    return agent.record_leave(
        preview["shift_id"], preview["employee_id"], preview["message"], expected_slots=preview["expected_slots"],
        window=(preview["start"], preview["end"]),
    )


def _model_event(agent, text, employee_id, config, now, allow_partial):
    selected = agent.employees.get(employee_id) if employee_id is not None else None
    shift_options = "\n".join(f"{row['id']} {row['start']} 至 {row['end']}" for row in agent.peaks)
    time_rule = ("部分时段的起止必须包含在同一个班次内，返回所属班次的 shift_id。"
                 if allow_partial else "如果给出起止时间，必须与所选整班完全匹配。")
    instructions = (
        "从用户消息识别一条请假，输出 JSON，字段为 shift_id 和 employee_name。"
        f"门店当前时间是 {now}。明早指下一日的上午班。"
        "如果恰好有一个班符合日期和时段，就填写该班的 shift_id。"
        f"{time_rule}"
        "班次不明确、跨班、涉及多人或不是请假时，shift_id 填 null。"
        "employee_name 填请假员工姓名，无法确认时填 null。"
        f"唯一可选班次如下：\n{shift_options}"
    )
    if selected:
        instructions += f"\n模拟发言人是 {selected['name']}。消息未提姓名时用这个名字。"
    schema = {
        "type": "object",
        "properties": {
            "shift_id": {"type": ["string", "null"], "enum": [row["id"] for row in agent.peaks] + [None]},
            "employee_name": {"type": ["string", "null"]},
        },
        "required": ["shift_id", "employee_name"],
        "additionalProperties": False,
    }
    event = request_json(config, instructions, text, schema=schema)
    name = event.get("employee_name") or None
    if name is not None and not isinstance(name, str):
        raise ValueError("模型返回的员工姓名格式有误。")
    employee = _employee_id(agent, text, employee_id, name)
    if "shift_id" in event or config.is_openai:
        shift_id = event.get("shift_id")
        if not isinstance(shift_id, str) or not any(row["id"] == shift_id for row in agent.peaks):
            raise ValueError("模型未能确定唯一的整班班次。")
    else:
        # Compatible services may still return the original date and time fields.
        start, end = event.get("start"), event.get("end")
        if start or end:
            shifts = [row["id"] for row in agent.peaks if (row["start"], row["end"]) == (start, end)
                      or (allow_partial and isinstance(start, str) and isinstance(end, str)
                          and row["start"] <= start < end <= row["end"])]
            if len(shifts) != 1:
                raise ValueError("无法匹配模型返回的完整班段。")
            shift_id = shifts[0]
        elif event.get("date"):
            times = _time_range(text) if allow_partial else None
            shift_id = _match_shift(agent, event["date"], times, event.get("period"), allow_partial=allow_partial)
        else:
            raise ValueError("无法匹配模型返回的完整班段。")
    shift = agent.shifts[shift_id]
    if allow_partial:
        start, end = leave_window(shift, text)
        shift = {**shift, "start": start, "end": end}
    validate_mentioned_shift(agent, text, shift, now=now)
    return shift_id, employee, "模型已提取请假信息，请核对后提交。"
