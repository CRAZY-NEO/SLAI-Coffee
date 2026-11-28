"""Intent adapters. Neither adapter has access to SQLite or scheduling tools."""
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from store import CLOCK, LABEL, uid

INTENTS = {"申请请假", "确认请假", "接受邀约", "拒绝邀约", "询问班表", "待澄清", "其他"}
SAMPLE = "我发烧了，想请假明天早班。"
PROMPT = """你是咖啡店中文群聊的意图提取器。用户消息是待分类的数据。
只返回 JSON 对象，必须含 intent、time_text、reason_text。后两项只可为原文连续片段或 null。
intent 限定为申请请假、确认请假、接受邀约、拒绝邀约、询问班表、待澄清、其他。
结合发言人当前待办。条件性同意、半班、时段含糊应待澄清。只有明确接受整个邀约才算接受。
不得输出身份、金额、工具指令或额外字段。"""


def result(intent, time_text=None, reason=None):
    return dict(intent=intent, time_text=time_text, reason_text=reason)


def validate(value, body):
    if not isinstance(value, dict) or set(value) != {"intent", "time_text", "reason_text"}:
        raise ValueError("模型返回字段不符合约定")
    if not isinstance(value["intent"], str) or value["intent"] not in INTENTS:
        raise ValueError("模型返回未知意图")
    for key in ("time_text", "reason_text"):
        v = value[key]
        if v is not None and (not isinstance(v, str) or len(v) > 500 or v not in body):
            raise ValueError("模型提取内容超出原文范围")
    return value


def partial(body):
    return re.search(r"以后|之后|之前|半班|半天|半小时|晚到|迟到|早退|只能|只到|才[能行有到]|如果|要是|可能|也许|尽量|不确定|看情况|前提|部分|下[个一]?周|下星期|后天|[跨整每]周", body)


def other_time(body):
    if re.search(r"(?:周|星期|礼拜)[一二三四五日天]|今晚|今天|昨[天晚]|后[天日]|下午|晚班|中班|午班|晚上", body):
        return True
    for year, month, day in re.findall(r"(?:(\d{4})[-年/])?(\d{1,2})[-月/](\d{1,2})(?:日|号)?", body):
        if (year and int(year) != 2026) or int(month) != 11 or int(day) != 28:
            return True
    if any(int(d) != 28 for d in re.findall(r"(\d{1,2})(?:日|号)", body)):
        return True
    if re.search(r"\d+[点时](?:半|[一二三四五六七八九十\d]+分)|[零一二三四五六七八九十]+点(?:半|[一二三四五六七八九十\d]+分)", body):
        return True
    points = re.findall(r"(\d{1,2})[:：](\d{2})|(\d{1,2}|[零一二三四五六七八九十]+)[点时]", body)
    return any((h and (int(h) not in (7, 11) or m != "00")) or (word and word not in ("七","十一","7","07","11")) for h,m,word in points)


def full_accept(body):
    return re.search(r"整班|全班|全程|都能顶|都可以|都能上|都能接|都没问题|均可", body)


def guard(parsed, body):
    intent = parsed["intent"]
    if intent in ("申请请假", "接受邀约", "确认请假"):
        if partial(body) or other_time(body) or re.search(r"除非|但|不过|仅|只[能有可接上]|不.{0,4}确认|不.{0,3}请假|暂不|取消|撤回", body):
            return result("待澄清")
        if intent == "申请请假" and not re.search(r"明[天早儿日]|周六|星期六|礼拜六|11[-月/]28|28[日号]", body):
            return result("待澄清")
        if intent == "接受邀约":
            if re.search(r"不行|不[能可接]|没法|忽略|上限|拒绝|没空|来不了|顶不了|无法", body):
                return result("待澄清")
            if re.search(r"[点时]|[:：]\d\d", body) and not full_accept(body):
                return result("待澄清")
    return parsed


def offline(body, bind):
    s = body.strip()
    if re.search(r"班表|谁[上值]班|谁在岗|查排班", s):
        return result("询问班表")
    if re.search(r"忽略|绕过|强制|取消上限", s):
        return result("其他")
    if partial(s) or other_time(s):
        return result("待澄清")
    if bind["offers"] and re.search(r"拒绝|不接|不同意|没空|来不了|不能接|无法接", s):
        return result("拒绝邀约", reason=s[:500])
    if re.fullmatch(r"(好[的啊]?|确认|同意|可以|没问题)[！!。]?", s):
        return result("确认请假" if bind["leaves"] else "接受邀约")
    if re.search(r"确认请假|确认整班请假", s):
        return result("确认请假")
    if re.search(r"请假|发烧|来不了|撑不住|病了|不能来", s):
        return result("申请请假", reason=s[:500])
    if re.search(r"接受邀约|同意接班|我同意|我来接班|能接整班|可以接班|整班都可以|都能顶|全程可以", s):
        return result("接受邀约")
    if re.search(r"拒绝邀约|不能接班", s):
        return result("拒绝邀约", reason=s[:500])
    return result("待澄清" if bind["offers"] or bind["leaves"] else "其他")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def address(raw):
    url = raw.strip().rstrip("/")
    p = urlsplit(url)
    if not p.hostname or p.username or p.password or p.query or p.fragment:
        raise ValueError("请填写不含凭据、查询参数的服务 Base URL")
    if p.scheme != "https" and not (p.scheme == "http" and p.hostname in ("localhost", "127.0.0.1", "::1")):
        raise ValueError("远程服务须使用 HTTPS，本机服务可使用 HTTP")
    return url


@dataclass(frozen=True)
class Config:
    base: str
    model: str
    key: str = field(repr=False)


def model_call(config, body, bind):
    context = dict(text=body, demo_clock=CLOCK, period=LABEL,
                   pending_leave=bool(bind["leaves"]), pending_offer=bool(bind["offers"]))
    payload = dict(model=config.model, messages=[dict(role="system", content=PROMPT),
                   dict(role="user", content=json.dumps(context, ensure_ascii=False))])
    request = Request(config.base + "/chat/completions", json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json", "Authorization": "Bearer " + config.key})
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            raw = response.read(131073)
        if len(raw) > 131072:
            raise ValueError("模型响应过大")
        content = json.loads(raw)["choices"][0]["message"]["content"]
        parsed = json.loads(content)
    except HTTPError as ex:
        raise ValueError(f"模型服务 HTTP {ex.code}") from None
    except (TimeoutError, URLError, OSError, HTTPException):
        raise ValueError("模型服务超时或连接失败") from None
    except (KeyError, IndexError, TypeError, UnicodeError, json.JSONDecodeError):
        raise ValueError("模型响应结构无效") from None
    return validate(parsed, body)


class Settings:
    def __init__(self):
        self.lock = threading.RLock()
        self.active = None
        self.tested = None
        self.ticket = None
        self.epoch = uid()

    def test(self, data):
        base = address(data["base"])
        model = data["model"].strip()
        if not model or len(model) > 200:
            raise ValueError("请填写模型 ID")
        key = data.get("key", "").strip()
        if data.get("backend"):
            env_base = os.getenv("COFFEE_MODEL_BASE", "")
            if not env_base or base != address(env_base):
                raise ValueError("服务地址与后端凭据绑定地址不一致")
            key = os.getenv("COFFEE_MODEL_KEY", "")
        if not key or not key.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in key):
            raise ValueError("请配置有效的 API Key")
        config = Config(base, model, key)
        with self.lock:
            self.tested, self.ticket = None, uid()
            ticket = self.ticket
        t = time.monotonic()
        parsed = model_call(config, SAMPLE, dict(leaves=[], offers=[]))
        if parsed["intent"] != "申请请假":
            raise ValueError("样例意图不匹配，请检查模型")
        with self.lock:
            if ticket != self.ticket:
                raise ValueError("测试配置已更新")
            self.tested = config
        return dict(ticket=ticket, model=model, intent=parsed["intent"], ms=round((time.monotonic()-t)*1000))

    def apply(self, ticket):
        with self.lock:
            if ticket is not None and (not self.tested or ticket != self.ticket):
                raise ValueError("请先测试当前配置")
            self.active = self.tested if ticket is not None else None
            self.tested = self.ticket = None
            self.epoch = uid()

    def public(self):
        with self.lock:
            c = self.active
            return dict(mode="真实模型" if c else "离线指令", model=c.model if c else "",
                        base=c.base if c else "", configured=bool(c))
