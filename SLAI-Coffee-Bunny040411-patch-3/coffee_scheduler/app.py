"""Run with Python 3.10+ and open http://127.0.0.1:8765."""
import argparse
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from service import Agent

ROOT = Path(__file__).resolve().parent
ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}


def server(agent, port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, code, payload, mime="application/json"):
            body = (json.dumps(payload, ensure_ascii=False).encode() if mime == "application/json" else payload)
            self.send_response(code)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(body)

        def local(self):
            port = self.server.server_port
            return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def do_GET(self):
            if not self.local():
                return self.respond(403, {})
            url = urlsplit(self.path)
            path = url.path
            if path == "/api/state":
                week = parse_qs(url.query, keep_blank_values=True).get("week", [])
                if len(week) > 1:
                    return self.respond(400, {"error": "请选择一个周排班日期。"})
                try:
                    return self.respond(200, agent.state(week[0] if week else None))
                except ValueError as exc:
                    return self.respond(400, {"error": str(exc)})
            if path in ASSETS:
                filename, mime = ASSETS[path]
                return self.respond(200, (ROOT / "static" / filename).read_bytes(), mime)
            self.respond(404, {})

        def do_POST(self):
            origin = self.headers.get("Origin")
            if not self.local() or (origin and origin != "http://" + self.headers.get("Host", "")):
                return self.respond(403, {"error": "仅允许本机同源请求"})
            if self.headers.get_content_type() != "application/json":
                return self.respond(415, {})
            routes = {"/api/message": agent.message, "/api/retry": lambda d: agent.message(d, True),
                      "/api/test": agent.settings.test, "/api/apply": agent.apply,
                      "/api/review": agent.review, "/api/rules": agent.change_rules,
                      "/api/clock": agent.advance_clock,
                      "/api/reset": lambda _: agent.restart_demo()}
            if self.path not in routes:
                return self.respond(404, {})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 32768:
                    return self.respond(413, {"error": "请求体大小无效"})
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("请求必须为对象")
                result = routes[self.path](data)
            except (KeyError, TypeError, AttributeError, UnicodeError):
                return self.respond(400, {"error": "请求字段无效"})
            except ValueError as exc:
                return self.respond(400, {"error": str(exc)})
            except sqlite3.Error:
                return self.respond(503, {"error": "数据库暂不可用，请重新载入后核对状态"})
            self.respond(200, result)
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="咖啡店动态排班 Agent")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "coffee.sqlite3")
    args = parser.parse_args()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with server(Agent(args.db), args.port) as http:
        print(f"Coffee scheduler: http://127.0.0.1:{http.server_port}  (Ctrl+C to stop)", flush=True)
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            pass
