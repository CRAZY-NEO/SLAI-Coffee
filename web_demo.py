import argparse
import json
import sqlite3
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from group_chat import GroupChat
from scheduler import ROOT, Scheduler, demo_database


ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


class DemoServer(ThreadingHTTPServer):
    def __init__(self, port, scheduler, *, model_mode="local"):
        self.chat = GroupChat(scheduler, model_mode=model_mode)
        super().__init__(("127.0.0.1", port), DemoHandler)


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
                self.send_json(HTTPStatus.OK, self.server.chat.state(shift_id))
            except ValueError as exc:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except sqlite3.Error:
                self.send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "班表暂时无法读取，请稍后刷新。"})
        elif url.path in ASSETS:
            asset, content_type = ASSETS[url.path]
            self.send_bytes(HTTPStatus.OK, content_type, (ROOT / "web" / asset).read_bytes())
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        if not self.local_request():
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        if self.path != "/api/message":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "请发送 JSON。"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 12_000:
                raise ValueError("请求内容长度无效。")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict) or not isinstance(data.get("shift_id"), (str, type(None))):
                raise ValueError("请检查消息格式。")
        except ValueError:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "请检查提交的内容和格式。"})
            return
        chat = self.server.chat
        try:
            shift_id = chat.send(
                sender_id=data.get("sender_id"), request_id=data.get("request_id"), shift_id=data.get("shift_id"),
                text=data.get("text", ""), action=data.get("action"), target=data.get("target"),
            )
            self.send_json(HTTPStatus.OK, chat.state(shift_id))
        except ValueError as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except sqlite3.Error:
            self.send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "暂时无法读取群聊，请刷新后核对消息是否发送。"})


def main():
    parser = argparse.ArgumentParser(description="启动门店排班模拟群聊")
    parser.add_argument("--db", type=Path, default=demo_database(), help="SQLite 数据库路径")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--model", action="store_true", help="优先使用已配置的模型解析请假消息")
    args = parser.parse_args()
    agent = Scheduler(args.db)
    with DemoServer(args.port, agent, model_mode="auto" if args.model else "local") as server:
        print(f"排班工作群已启动：http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n排班工作群已关闭。")


if __name__ == "__main__":
    main()
