import argparse
import fcntl
import json
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from codex_model import ROOT, CodexModel, open_discussion
from engine import Engine, compact
from feishu import Feishu
from store import Store


def handler(engine, health):
    token = secrets.token_urlsafe(32)

    class Inbox(BaseHTTPRequestHandler):
        server_version = "mute"

        def log_message(self, *args):
            pass

        def respond(self, status, value, media="application/json"):
            data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", media if media == "image/png" else media + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def valid_host(self):
            return self.headers.get("Host") in (
                "127.0.0.1:" + str(self.server.server_port),
                "localhost:" + str(self.server.server_port),
            )

        def do_GET(self):
            if not self.valid_host():
                return self.respond(403, {"error": "仅限本机访问。"})
            path = urlsplit(self.path).path
            if path in ("/", "/inbox.css", "/inbox.js", "/mute-icon.png"):
                name, media = {
                    "/": ("inbox.html", "text/html"),
                    "/inbox.css": ("inbox.css", "text/css"),
                    "/inbox.js": ("inbox.js", "text/javascript"),
                    "/mute-icon.png": ("mute-icon.png", "image/png"),
                }[path]
                return self.respond(200, (ROOT / name).read_bytes(), media)
            if path == "/api/inbox":
                items, pending = engine.store.listing()
                return self.respond(
                    200,
                    dict(
                        items=items,
                        pending=pending,
                        live=engine.live,
                        scoped_live=bool(engine.live_chat),
                        token=token,
                        sync=engine.store.setting("cursor"),
                        **health,
                    ),
                )
            if path == "/api/structure":
                return self.respond(200, {"sources": engine.store.structure()})
            match = re.fullmatch(r"/api/items/(\d+)", path)
            if match:
                try:
                    with engine.store.connect() as db:
                        item = engine.store.detail(int(match[1]), db)
                        item["can_send"] = engine.can_reply_in(item["chat"])
                    return self.respond(200, item)
                except ValueError as exc:
                    return self.respond(404, {"error": str(exc)})
            self.respond(404, {"error": "页面不存在。"})

        def do_POST(self):
            if (
                not self.valid_host()
                or self.headers.get("Origin") != "http://" + self.headers["Host"]
                or not secrets.compare_digest(self.headers.get("X-Mute-Token", ""), token)
            ):
                return self.respond(403, {"error": "请从本机收件箱操作。"})
            match = re.fullmatch(r"/api/items/(\d+)/(decide|discuss)", self.path)
            if not match:
                return self.respond(404, {"error": "没有这个操作。"})
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size < 30000:
                    raise ValueError("操作内容过长或为空。")
                data = json.loads(self.rfile.read(size))
                number = int(match[1])
                action = match[2]
                if action == "discuss":
                    tid = open_discussion(engine.store, number, compact)
                    return self.respond(200, {"url": "codex://threads/" + tid})
                engine.instruct(number, int(data["revision"]), data.get("text", ""))
                return self.respond(200, {"ok": True})
            except (ValueError, TypeError, KeyError) as exc:
                self.respond(409, {"error": str(exc)})
            except (
                OSError,
                RuntimeError,
                StopIteration,
                sqlite3.Error,
                subprocess.SubprocessError,
            ) as exc:
                self.respond(503, {"error": str(exc) or "本机服务暂时不可用。"})

    return Inbox


def main():
    parser = argparse.ArgumentParser(description="mute 飞书收件箱")
    parser.add_argument("--data", type=Path, default=ROOT / ".state", help="本机运行目录")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--hours", type=float, default=24, help="首次收件回看的小时数")
    parser.add_argument("--interval", type=int, default=45, help="每轮处理完成后等待的秒数")
    parser.add_argument("--once", action="store_true", help="只读同步一轮后退出")
    send_mode = parser.add_mutually_exclusive_group()
    send_mode.add_argument("--live", action="store_true", help="开启飞书实发")
    send_mode.add_argument("--live-chat", metavar="CHAT_ID", help="仅允许在指定飞书会话实发")
    args = parser.parse_args()
    if args.live_chat and not re.fullmatch(r"oc_[a-zA-Z0-9_-]+", args.live_chat):
        parser.error("指定的 chat_id 无效。")
    if not 0 < args.hours <= 168 or args.interval < 5 or (args.once and (args.live or args.live_chat)):
        parser.error("回看须在 0 至 168 小时内，轮询至少 5 秒。--once 仅供只读试跑。")
    os.umask(0o077)
    args.data.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = (args.data / "process.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        parser.exit(1, "这个收件箱已经在运行。\n")
    model = CodexModel()
    store = Store(args.data / "inbox.sqlite")
    channel = Feishu()
    engine = Engine(
        store, channel, model, args.data / "sources.json", args.live, live_chat=args.live_chat
    )
    engine.bind()
    # The process lock ensures that no other server still owns these samples.
    with store.connect(True) as db:
        db.execute("UPDATE model_calls SET status='interrupted' WHERE status='running'")
    if args.once:
        try:
            engine.tick(args.hours)
            rows, pending = store.listing()
            print(f"共 {len(rows)} 件事项，{pending} 条待归类。")
        finally:
            model.close()
        return
    stop = threading.Event()
    health = {"working": False, "error": ""}

    def watch():
        while not stop.is_set():
            health["working"] = True
            try:
                engine.tick(args.hours)
                health["error"] = ""
            except (
                OSError,
                RuntimeError,
                ValueError,
                KeyError,
                TypeError,
                StopIteration,
                sqlite3.Error,
                subprocess.SubprocessError,
            ) as exc:
                health["error"] = str(exc) or "本轮同步异常。"
            finally:
                health["working"] = False
            stop.wait(args.interval)

    with ThreadingHTTPServer(("127.0.0.1", args.port), handler(engine, health)) as server:
        worker = threading.Thread(target=watch, daemon=True)
        worker.start()

        def terminate(*_):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, terminate)
        print(
            f"mute 正在 http://127.0.0.1:{server.server_port} 运行，模式为"
            + ("实发" if engine.live else "指定会话实发" if engine.live_chat else "只读试跑"),
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            worker.join(1)
            if not worker.is_alive():
                model.close()


if __name__ == "__main__":
    main()
