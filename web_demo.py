import argparse
import base64
import hmac
import json
import secrets
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from intake import confirm_leave, prepare_leave
from scheduler import APPROVAL_PLANS, ROOT, ROLES, STATUSES, Scheduler, demo_database


ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


class DemoServer(ThreadingHTTPServer):
    def __init__(self, port, scheduler, *, model_mode="local"):
        super().__init__(("127.0.0.1", port), DemoHandler)
        self.scheduler = scheduler
        self.model_mode = model_mode
        self.preview_key = secrets.token_bytes(32)

    def make_token(self, preview):
        value = base64.urlsafe_b64encode(json.dumps(preview, ensure_ascii=False).encode())
        signature = hmac.digest(self.preview_key, value, "sha256").hex()
        return f"{value.decode()}.{signature}"

    def read_token(self, token):
        value, dot, signature = token.rpartition(".")
        digest = hmac.digest(self.preview_key, value.encode(), "sha256").hex()
        if not dot or not hmac.compare_digest(digest.encode(), signature.encode()):
            raise ValueError("请重新预览请假班次，再确认登记。")
        return json.loads(base64.urlsafe_b64decode(value))

    def state(self, shift_id=None):
        agent = self.scheduler
        if shift_id is None:
            shift_id = agent.peaks[0]["id"]
        if not any(shift_id == shift["id"] for shift in agent.peaks):
            raise ValueError("请选择有效的高峰班段。")
        return {
            "store": agent.rules["store"], "demo_now": agent.rules["demo_now"],
            "employees": {employee_id: employee["name"] for employee_id, employee in agent.employees.items()},
            "shifts": [{key: row[key] for key in ("id", "start", "end")} for row in agent.peaks],
            "shift_id": shift_id, "roles": ROLES, "statuses": STATUSES, "plans": APPROVAL_PLANS,
            "board": agent.board(shift_id),
        }


def field(data, name, kind, default=None):
    value = data.get(name, default)
    if type(value) is not kind:
        raise ValueError("请检查提交的内容和格式。")
    return value


class DemoHandler(BaseHTTPRequestHandler):
    def send_bytes(self, status, content_type, payload):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, status, data):
        self.send_bytes(status, "application/json; charset=utf-8", json.dumps(data, ensure_ascii=False).encode())

    def local_request(self):
        host = self.headers.get("Host")
        port = self.server.server_port
        return host in {f"127.0.0.1:{port}", f"localhost:{port}"} and self.headers.get(
            "Origin", f"http://{host}"
        ) == f"http://{host}"

    def do_GET(self):
        if not self.local_request():
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        url = urlsplit(self.path)
        if url.path == "/api/state":
            shift_id = parse_qs(url.query).get("shift", [None])[0]
            try:
                self.send_json(HTTPStatus.OK, self.server.state(shift_id))
            except ValueError as exc:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        elif url.path in ASSETS:
            asset, content_type = ASSETS[url.path]
            self.send_bytes(HTTPStatus.OK, content_type, (ROOT / "web" / asset).read_bytes())
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        if not self.local_request():
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "请发送 JSON。"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 12_000:
                raise ValueError("请求内容长度无效。")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("请提交 JSON 对象。")
        except (ValueError, UnicodeError):
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "请检查提交的内容和格式。"})
            return
        try:
            self.send_json(HTTPStatus.OK, self.apply_action(data))
        except ValueError as exc:
            self.send_json(HTTPStatus.CONFLICT, {"error": str(exc)})

    def apply_action(self, data):
        agent = self.server.scheduler
        if self.path == "/api/preview":
            message = field(data, "message", str, "").strip()
            if len(message) > 500:
                raise ValueError("请假消息最多 500 字。")
            shift_id = field(data, "shift_id", str) if "shift_id" in data else None
            draft = prepare_leave(
                agent, message, field(data, "employee_id", str),
                shift_id=shift_id, model_mode=self.server.model_mode,
            )
            return {**draft, "token": self.server.make_token(draft)}
        if self.path == "/api/leave":
            draft = self.server.read_token(field(data, "token", str))
            return {"message": confirm_leave(agent, draft), "state": self.server.state(draft["shift_id"])}

        shift_id = field(data, "shift_id", str)
        if not any(row["id"] == shift_id for row in agent.peaks):
            raise ValueError("请选择有效的高峰班段。")
        if self.path == "/api/reply":
            note = field(data, "reason", str, "")
            if len(note) > 500:
                raise ValueError("回复原因最多 500 字。")
            message = agent.reply(field(data, "invitation_id", int), field(data, "accepted", bool), note)
        elif self.path == "/api/approve":
            message = agent.decide(
                field(data, "vacancy_id", int), field(data, "approved", bool), field(data, "plan", str, "borrow"),
            )
        else:
            raise ValueError("找不到该操作。")
        return {"message": message, "state": self.server.state(shift_id)}


def main():
    parser = argparse.ArgumentParser(description="启动无需额外依赖的门店排班网页")
    parser.add_argument("--db", type=Path, default=demo_database(), help="SQLite 数据库路径")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--model", action="store_true", help="优先使用已配置的模型解析请假消息")
    args = parser.parse_args()
    agent = Scheduler(args.db)
    with DemoServer(args.port, agent, model_mode="auto" if args.model else "local") as server:
        print(f"排班演示已启动：http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n排班演示已关闭。")


if __name__ == "__main__":
    main()
