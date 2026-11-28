import argparse
import base64
import hmac
import json
import secrets
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from scheduler import HERE, PLANS, ROLES, STATUSES, Scheduler, SchedulingError, preview_leave


ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


def view_data(scheduler):
    snapshot = scheduler.snapshot()
    return {
        "store": scheduler.fixture["store"],
        "referenceDate": scheduler.fixture["reference_date"],
        "coverage": scheduler.coverage(snapshot, snapshot["slots"][0]),
        "slots": snapshot["slots"],
        "events": snapshot["events"],
        "employees": {
            employee_id: {
                "name": employee["name"],
                "weekMinutes": scheduler.weekly_minutes(snapshot, employee_id),
            }
            for employee_id, employee in scheduler.employees.items()
        },
        "roles": ROLES,
        "statuses": STATUSES,
        "plans": PLANS,
    }


class DemoServer(ThreadingHTTPServer):
    def __init__(self, port, fixture, database, use_model):
        super().__init__(("127.0.0.1", port), DemoHandler)
        self.fixture = fixture
        self.database = database
        self.use_model = use_model
        self.preview_key = secrets.token_bytes(32)

    def make_preview_token(self, preview):
        encoded = base64.urlsafe_b64encode(json.dumps(preview, ensure_ascii=False).encode())
        signature = hmac.digest(self.preview_key, encoded, "sha256").hex()
        return f"{encoded.decode()}.{signature}"

    def read_preview_token(self, token):
        encoded, separator, signature = token.rpartition(".")
        expected = hmac.digest(self.preview_key, encoded.encode(), "sha256").hex()
        if not separator or not hmac.compare_digest(expected, signature):
            raise SchedulingError("请重新预览请假班次，再登记。")
        return json.loads(base64.urlsafe_b64decode(encoded))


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
        self.send_bytes(status, "application/json; charset=utf-8",
                        json.dumps(data, ensure_ascii=False).encode())

    def permitted_host(self):
        port = self.server.server_port
        host = self.headers.get("Host")
        return host in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def do_GET(self):
        if not self.permitted_host():
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        if self.path == "/api/state":
            with closing(Scheduler(self.server.fixture, self.server.database)) as scheduler:
                self.send_json(HTTPStatus.OK, view_data(scheduler))
        elif self.path in ASSETS:
            filename, content_type = ASSETS[self.path]
            self.send_bytes(HTTPStatus.OK, content_type, (HERE / "web" / filename).read_bytes())
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        origin = self.headers.get("Origin")
        if not self.permitted_host() or (origin and origin != f"http://{self.headers.get('Host')}"):
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "请发送 JSON。"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 12_000:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
            with closing(Scheduler(self.server.fixture, self.server.database)) as scheduler:
                result = self.apply_action(scheduler, data)
            self.send_json(HTTPStatus.OK, result)
        except SchedulingError as exc:
            self.send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except (KeyError, TypeError, ValueError):
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "请检查提交的内容和格式。"})

    def apply_action(self, scheduler, data):
        if self.path == "/api/preview":
            employee_id, message = data["employee"], data["message"]
            if not isinstance(employee_id, str) or not isinstance(message, str) or len(message) > 320:
                raise ValueError
            preview = preview_leave(scheduler, employee_id, message.strip(), self.server.use_model)
            return {**preview, "employeeName": scheduler.name(employee_id),
                    "token": self.server.make_preview_token(preview)}
        if self.path == "/api/leave":
            token = data["token"]
            if not isinstance(token, str):
                raise ValueError
            event_id = scheduler.confirm_leave(self.server.read_preview_token(token))
        elif self.path == "/api/reply":
            event_id, employee, accepted, reason = (
                data["id"], data["employee"], data["accepted"], data.get("reason", "")
            )
            if type(event_id) is not int or type(accepted) is not bool or not isinstance(reason, str):
                raise ValueError
            scheduler.reply(event_id, employee, accepted, reason.strip() or "员工未说明")
        elif self.path == "/api/approve":
            event_id = data["id"]
            if type(event_id) is not int or data["plan"] not in PLANS:
                raise ValueError
            scheduler.approve(event_id, data["plan"])
        else:
            raise SchedulingError("找不到该操作。")
        return {"eventId": event_id, "state": view_data(scheduler)}


def main():
    parser = argparse.ArgumentParser(description="启动门店排班 Web 演示")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db", default=str(HERE / "scheduler.sqlite3"), help="SQLite 班表文件")
    parser.add_argument("--model", action="store_true", help="使用配置的模型解析请假消息")
    args = parser.parse_args()
    fixture = json.loads((HERE / "demo_data.json").read_text(encoding="utf-8"))
    with closing(Scheduler(fixture, args.db)):
        pass
    with DemoServer(args.port, fixture, args.db, args.model) as server:
        print(f"排班演示已启动：http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n排班演示已关闭。")


if __name__ == "__main__":
    main()
