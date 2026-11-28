"""Chat Completions transport and in-memory model settings for the local demo."""

import json
import os
import re
from dataclasses import dataclass, field
from http.client import HTTPException
from ipaddress import ip_address
from socket import timeout as SocketTimeout
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


OPENAI_URL = "https://api.openai.com/v1"
OPENAI_MODEL = "gpt-6-luna"


def _loopback(host):
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _endpoint(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 1000:
        raise ValueError("请输入 API 地址。")
    value = value.strip().rstrip("/")
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise ValueError("API 地址格式有误。") from None
    if (not url.hostname or url.username is not None or url.password is not None
            or url.query or url.fragment or port == 0 or "\\" in value
            or any(char.isspace() or ord(char) < 32 for char in value)):
        raise ValueError("请输入不含账号、查询参数或片段的 API 地址。")
    if url.scheme != "https" and not (url.scheme == "http" and _loopback(url.hostname)):
        raise ValueError("远程 API 地址需使用 HTTPS。本机服务可使用 HTTP。")
    if url.hostname == "api.openai.com" and not url.path:
        value += "/v1"
    return value if url.path.endswith("/chat/completions") else value + "/chat/completions"


@dataclass(frozen=True)
class ModelConfig:
    endpoint: str
    name: str
    api_key: str = field(repr=False)

    @classmethod
    def create(cls, endpoint, name, api_key=""):
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 200 or any(ord(c) < 32 for c in name):
            raise ValueError("请输入有效的模型名。")
        if not isinstance(api_key, str) or len(api_key) > 2048:
            raise ValueError("API Key 格式有误。")
        key = api_key.strip()
        if any(not 33 <= ord(char) <= 126 for char in key):
            raise ValueError("API Key 不能含空格或控制字符。")
        return cls(_endpoint(endpoint), name.strip(), key)

    @classmethod
    def from_environment(cls):
        endpoint = os.environ.get("SLAI_MODEL_URL")
        name = os.environ.get("SLAI_MODEL_NAME")
        openai_key = os.environ.get("OPENAI_API_KEY", "")
        if not endpoint and not name and openai_key:
            return cls.create(OPENAI_URL, OPENAI_MODEL, openai_key)
        if endpoint and name:
            config = cls.create(endpoint, name, os.environ.get("SLAI_MODEL_API_KEY", ""))
            if config.is_openai and not config.api_key and openai_key:
                return cls.create(endpoint, name, openai_key)
            return config
        return None

    @property
    def is_openai(self):
        return urlsplit(self.endpoint).hostname == "api.openai.com"


class ModelSettings:
    def __init__(self, config=None):
        self._config = config
        self._lock = Lock()
        self._attempt = 0
        self._revision = 0

    @classmethod
    def from_environment(cls):
        try:
            return cls(ModelConfig.from_environment())
        except ValueError:
            return cls()

    def snapshot(self):
        with self._lock:
            return self._config, self._revision

    def public(self):
        config, _ = self.snapshot()
        return {
            "enabled": config is not None,
            "endpoint": config.endpoint if config else "",
            "name": config.name if config else "",
        }

    def apply(self, config, verify):
        with self._lock:
            self._attempt += 1
            attempt = self._attempt
        if config is not None:
            verify(config)
        with self._lock:
            if attempt != self._attempt:
                raise ValueError("模型设置已在另一处操作，请刷新后重试。")
            self._config = config
            self._revision = attempt


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


def _open(request):
    return build_opener(_NoRedirect()).open(request, timeout=15)


def request_json(config, instructions, text, *, schema):
    headers = {"Content-Type": "application/json"}
    if config.is_openai and not config.api_key:
        raise ValueError("请在模型设置填写 OpenAI API Key。")
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    payload = {
        "model": config.name,
        "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": text}],
    }
    if config.is_openai:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "leave_event", "strict": True, "schema": schema},
        }
        if config.name.startswith("gpt-6-luna"):
            payload["reasoning_effort"] = "none"
    request = Request(config.endpoint, json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers)
    try:
        with _open(request) as response:
            body = response.read(64_001)
    except HTTPError as exc:
        exc.close()
        reason = {
            400: "请检查所选模型是否支持请求中的输出格式",
            401: "API Key 无效或已撤销",
            403: "API Key 或 API 项目无权调用",
            404: "请核对 API 地址、模型名和模型访问权限",
            429: "请检查 API 项目额度或请求频率",
        }.get(exc.code, "请稍后重试" if exc.code >= 500 else "请核对模型配置")
        raise ValueError(f"模型服务返回 HTTP {exc.code}，{reason}。") from None
    except (SocketTimeout, TimeoutError):
        raise ValueError("模型服务请求超时。") from None
    except URLError as exc:
        reason = "模型服务请求超时。" if isinstance(exc.reason, (SocketTimeout, TimeoutError)) else "连接模型服务失败。"
        raise ValueError(reason) from None
    except (OSError, HTTPException):
        raise ValueError("连接模型服务失败。") from None

    try:
        if len(body) > 64_000:
            raise ValueError
        choice = json.loads(body)["choices"][0]
        message = choice["message"]
    except (ValueError, TypeError, IndexError, KeyError):
        raise ValueError("模型服务没有返回可读的响应。") from None
    if choice.get("finish_reason") == "length":
        raise ValueError("模型输出在完成前被截断。")
    if not isinstance(message, dict) or message.get("refusal") or choice.get("finish_reason") == "content_filter":
        raise ValueError("模型没有提供请假识别结果。")
    try:
        content = message["content"]
        if not isinstance(content, str):
            raise ValueError
        fenced = re.fullmatch(r"\s*\x60{3}(?:json)?\s*(.*?)\s*\x60{3}\s*", content, re.IGNORECASE | re.DOTALL)
        data = json.loads(fenced[1] if fenced else content)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, TypeError, IndexError, KeyError):
        raise ValueError("模型没有按约定返回可解析的请假信息。") from None
