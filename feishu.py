import json
import os
import re
import subprocess
from datetime import datetime
from urllib.parse import urlsplit


def timestamp(value):
    return datetime.fromtimestamp(value).astimezone().isoformat(timespec="seconds")


def cli(*args):
    profile = os.environ.get("MUTE_LARK_PROFILE")
    cmd = ["lark-cli", *(["--profile", profile] if profile else []), *args]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=45, check=False)
    try:
        envelope = json.loads(result.stdout or result.stderr)
    except ValueError:
        raise RuntimeError("飞书 CLI 未返回 JSON。") from None
    if result.returncode or envelope.get("ok") is False or envelope.get("code", 0) != 0:
        error = envelope.get("error", {})
        raise RuntimeError(
            "飞书请求失败：" + str(error.get("message") or error.get("type") or result.returncode)[:200]
        )
    return envelope


def normalize(raw, chat, kind, topic="", name="", label="", rendered=None):
    sender = raw.get("sender", {})
    try:
        body = json.loads((raw.get("body") or {}).get("content") or "{}")
    except (TypeError, ValueError):
        body = {}
    if not isinstance(body, dict):
        body = {}
    msg_type = raw.get("msg_type", "unknown")
    if msg_type == "text":
        text = body.get("text") or "[正文未读取]"
    elif isinstance(rendered, str) and msg_type == "post":
        text = rendered
    elif msg_type == "post":
        post = body.get("zh_cn", body.get("en_us", body))
        text = (
            str(post.get("title") or "")
            + "\n"
            + "\n".join(
                "".join(
                    str(
                        node.get("text")
                        or node.get("user_name")
                        or ("[" + str(node.get("tag", "附件")) + "]")
                    )
                    for node in line
                    if isinstance(node, dict)
                )
                for line in post.get("content", [])
                if isinstance(line, list)
            )
        )
    else:
        text = "[" + msg_type + "，附件未读取]"
    return {
        "id": raw["message_id"],
        "chat": raw.get("chat_id") or chat,
        "kind": kind,
        "topic": raw.get("thread_id") or topic,
        "parent": raw.get("parent_id") or "",
        "root": raw.get("root_id") or "",
        "sender": sender["id"],
        "user": sender.get("sender_type") == "user",
        "name": name or sender.get("name") or sender["id"],
        "label": label,
        "at": int(raw["create_time"]) / 1000,
        "text": text[:6000],
        "deleted": bool(raw.get("deleted")),
        "type": msg_type,
        "position": raw.get("message_position"),
        "version": str(raw.get("update_time") or ""),
        "mentions": [
            m["id"] if isinstance(m.get("id"), str) else (m.get("id") or {}).get("open_id", "")
            for m in raw.get("mentions", [])
        ],
    }


class Feishu:
    def __init__(self):
        self.me = ""
        self.send_scope = False

    def identity(self):
        data = cli("auth", "status", "--json")["identities"]["user"]
        self.me = data["openId"]
        self.send_scope = "im:message.send_as_user" in data.get("scope", "")
        return self.me

    def search(self, start, end):
        found = {}
        for kind in ("p2p", "group"):
            flags = ["--is-at-me"] if kind == "group" else []
            token = ""
            seen = set()
            while True:
                page = cli(
                    "im",
                    "+messages-search",
                    "--as",
                    "user",
                    "--chat-type",
                    kind,
                    "--sender-type",
                    "user",
                    "--start",
                    timestamp(start),
                    "--end",
                    timestamp(end),
                    "--no-reactions",
                    "--json",
                    "--page-size",
                    "20",
                    *flags,
                    *(["--page-token", token] if token else []),
                )["data"]
                for row in page["messages"]:
                    if not row.get("deleted") and row.get("sender", {}).get("id") != self.me:
                        found[row["message_id"]] = row
                if not page.get("has_more"):
                    break
                token = page.get("page_token")
                if not token or token in seen:
                    raise RuntimeError("飞书搜索分页中断。")
                seen.add(token)
        return found

    def detail(self, message_id, row):
        if not re.fullmatch(r"om_[a-zA-Z0-9_-]+", message_id):
            raise ValueError("无效消息 ID")
        result = cli("api", "GET", "/open-apis/im/v1/messages/" + message_id, "--as", "user", "--json")[
            "data"
        ]["items"]
        raw = next(item for item in result if item["message_id"] == message_id)
        msg = normalize(
            raw,
            row["chat_id"],
            row["chat_type"],
            name=row.get("sender", {}).get("name"),
            label=row.get("chat_name", ""),
            topic=row.get("thread_id", ""),
        )
        link = row.get("message_app_link") or ""
        url = urlsplit(link)
        if url.scheme == "https" and url.hostname == "applink.feishu.cn":
            msg["link"] = link
        return msg

    def history(self, message, since=None):
        topic = message["topic"]
        params = {
            "container_id_type": "thread" if topic else "chat",
            "container_id": topic or message["chat"],
            "sort_type": "ByCreateTimeDesc",
            "page_size": 50,
            "with_sender_name": "true",
        }
        if since is not None and not topic:
            params["start_time"] = str(int(since))
        history = []
        tokens = set()
        while True:
            data = cli(
                "api",
                "GET",
                "/open-apis/im/v1/messages",
                "--as",
                "user",
                "--params",
                json.dumps(params),
                "--json",
            )["data"]
            page = [normalize(raw, message["chat"], message["kind"], topic) for raw in data["items"]]
            history.extend(m for m in page if m["chat"] == message["chat"] and m["topic"] == topic)
            older = sum(item["at"] < message["at"] for item in history)
            reached_start = any(m["at"] < since for m in page) if since is not None else older >= 8
            if not data.get("has_more") or reached_start:
                return sorted(history, key=lambda item: (item["at"], item["id"]))
            token = data.get("page_token")
            if not token or token in tokens or (since is None and len(tokens) >= 11):
                break
            tokens.add(token)
            params["page_token"] = token
        raise RuntimeError("最近消息过多，未能核实原消息之后的完整回复。")

    def send(self, target, people, draft, key):
        if target["kind"] == "group":
            nodes = [{"tag": "at", "user_id": person} for person in people]
            post = {
                "zh_cn": {
                    "title": "",
                    "content": [
                        [
                            {"tag": "text", "text": "【自动】"},
                            *nodes,
                            {"tag": "text", "text": " " + draft.strip()},
                        ]
                    ],
                }
            }
            content = ["--msg-type", "post", "--content", json.dumps(post, ensure_ascii=False)]
        else:
            content = ["--text", "【自动】" + draft.strip()]
        data = cli(
            "im",
            "+messages-reply",
            "--as",
            "user",
            "--message-id",
            target["id"],
            "--idempotency-key",
            key,
            *(["--reply-in-thread"] if target["topic"] else []),
            *content,
            "--json",
        )["data"]
        message_id = data.get("message_id") or (data.get("message") or {}).get("message_id")
        if not message_id:
            raise RuntimeError("飞书未返回发送回执。")
        return message_id
