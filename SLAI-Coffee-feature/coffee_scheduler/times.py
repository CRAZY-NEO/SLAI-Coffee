"""Parse explicit dates and clock ranges from the employee's own wording."""
import re
from datetime import date, timedelta


RELATIVE = (
    (r"今天|今日|今早|今晨|今晚", 0),
    (r"明天|明日|明早|明晨|明晚|明儿", 1),
    (r"后天|后日", 2),
)
PERIODS = (
    (r"上午|早上|早晨|早班|今早|今晨|明早|明晨", (0, 12)),
    (r"下午|午后|中班|午班", (12, 18)),
    (r"晚班|晚上|傍晚|今晚|明晚", (16, 24)),
)
DIGITS = dict(zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
CLOCK_WORD = re.compile(r"(?<!\d)(\d{1,2})\s*(?:[:：]([0-5]\d)(?!\d)|[点时]\s*(半|[0-5]?\d\s*分)?)")
AFTERNOON = re.compile(r"下午|傍晚|晚上|今晚|明晚|晚班")


def weekday_date(reference, weekday, modifier):
    day = min("一二三四五六日天".index(weekday), 6)
    delta = day - reference.weekday()
    if modifier == "下":
        delta += 7
    elif modifier is None:
        delta %= 7
    return reference + timedelta(days=delta)


def dates_in(text, clock):
    reference = date.fromisoformat(clock[:10])
    dates = {date.fromisoformat(value) for value in re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", text)}
    for year, month, day in re.findall(r"(?:(\d{4})\s*[年/]\s*)?(\d{1,2})\s*[月/]\s*(\d{1,2})\s*[日号]?", text):
        dates.add(date(int(year or reference.year), int(month), int(day)))
    for keyword, offset in RELATIVE:
        if re.search(keyword, text):
            dates.add(reference + timedelta(days=offset))
    for modifier, weekday in re.findall(r"(下|本|这)?(?:周|星期|礼拜)([一二三四五六日天])", text):
        index = min("一二三四五六日天".index(weekday), 6)
        if modifier or not dates or any(day.weekday() != index for day in dates):
            dates.add(weekday_date(reference, weekday, modifier))
    return dates


def number(word):
    tens, separator, units = word.partition("十")
    if separator:
        return 10 * DIGITS.get(tens, 1) + DIGITS.get(units, 0)
    return int("".join(str(DIGITS[digit]) for digit in word))


def normalized_clocks(text):
    normalized = re.sub(r"([零〇一二两三四五六七八九十]{1,3})(?=\s*[点时分])",
                        lambda match: str(number(match[1])), text)
    normalized = re.sub(r"(?<![\d点时:：])(\d{1,2})\s*([到至–—~～-])\s*(?=\d{1,2}\s*点)", r"\1点\2", normalized)
    return normalized, list(CLOCK_WORD.finditer(normalized))


def clock_value(match, text):
    hour, standard, chinese = match.groups()
    h = int(hour)
    if AFTERNOON.search(text[:match.start()]) and 1 <= h < 12:
        h += 12
    minute = 30 if chinese == "半" else int(standard or (chinese or "0").removesuffix("分").strip())
    if h > 23:
        raise ValueError("请使用有效的起止时间。")
    return f"{h:02d}:{minute:02d}"


def single_clock(text):
    normalized, points = normalized_clocks(text)
    return clock_value(points[0], normalized) if len(points) == 1 else None


def range_in(text):
    normalized, ranges = normalized_clocks(text)
    if not ranges:
        if re.search(r"\d{1,2}\s*[:：]\s*\d", normalized):
            raise ValueError("请使用有效的起止时间。")
        return None
    if len(ranges) != 2 or not re.search(r"到|至|[-–—~～]", normalized[ranges[0].end():ranges[1].start()]):
        raise ValueError("请写出完整起止时间，例如「明早七点到九点」。")
    times = [clock_value(point, normalized) for point in ranges]
    if times[0] >= times[1]:
        raise ValueError("结束时间应晚于开始时间。")
    return tuple(times)


def periods_in(text):
    return [window for pattern, window in PERIODS if re.search(pattern, text)]
