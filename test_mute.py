import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from engine import Engine
from evidence import SEARCH, gather, source_catalog
from routing import CHECK, DECIDE, LOOKUP, MATCH_REPLIES, lookup
from store import Store


def message(mid, text, at, sender="peer", chat="chat_a", kind="p2p", topic="", parent=""):
    return {
        "id": mid,
        "text": text,
        "at": at,
        "sender": sender,
        "name": sender,
        "chat": chat,
        "kind": kind,
        "topic": topic,
        "parent": parent,
        "root": "",
        "deleted": False,
        "user": True,
        "mentions": [],
        "type": "text",
        "label": "",
    }


class FixtureChannel:
    me = "owner"
    send_scope = True

    def __init__(self):
        self.messages = {}
        self.sent = []
        self.fail = False

    def identity(self):
        return self.me

    def search(self, start, end):
        return {k: m for k, m in self.messages.items() if start <= m["at"] <= end}

    def detail(self, mid, row):
        return self.messages[mid]

    def history(self, m, since=None):
        return sorted(
            (r for r in self.messages.values() if r["chat"] == m["chat"] and r["topic"] == m["topic"]),
            key=lambda r: r["at"],
        )

    def send(self, target, people, draft, key):
        self.sent.append((target["id"], people, draft, key))
        if self.fail:
            raise RuntimeError("无回执")
        return "om_sent"


class FixtureModel:
    def __init__(self):
        self.calls = []
        self.route = "reply"
        self.bad_quote = False

    def ask(self, contract, data):
        self.calls.append((contract, data))
        if contract == MATCH_REPLIES:
            return {"matches": getattr(self, "matches", [])}
        if contract == CHECK:
            return {"owner_reply": "", "uncertain": False}
        if contract == DECIDE:
            return getattr(
                self, "instruction", {"action": "reply", "draft": "周五可以。", "reason": "本人决定。"}
            )
        if contract == LOOKUP:
            quote = "不在原文" if self.bad_quote else "上周金融入口 37 条。"
            return {
                "action": "reply",
                "draft": "上周是 37 条。",
                "reason": "核对了周报。",
                "refs": [{"name": "周报", "quote": quote}],
            }
        return {
            "groups": [
                {
                    "ids": [m["id"] for m in data["incoming"]],
                    "matter": None,
                    "title": "测试事项",
                    "action": self.route,
                    "reason": "测试依据",
                    "lookup": "查上周反馈量",
                    "question": "请确认答复。",
                    "draft": "已有材料足够。",
                }
            ]
        }


class Flow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.at = 1000.0
        self.channel = FixtureChannel()
        self.model = FixtureModel()
        self.store = Store(self.path / "inbox.sqlite")
        self.e = Engine(
            self.store, self.channel, self.model, self.path / "sources.json", True, lambda: self.at
        )
        self.e.bind()

    def add(self, m):
        self.channel.messages[m["id"]] = m

    def process(self):
        self.e.collect(24)
        for batch in self.store.waiting(self.at):
            self.e.process(batch)

    def item(self, n=1):
        return self.store.detail(n)

    def draft(self):
        self.add(message("om_a", "问题", 1000))
        self.at = 1061
        self.process()
        return self.item()

    def sources(self):
        (self.path / "weekly.md").write_text("上周金融入口 37 条。")
        self.e.manifest.write_text(json.dumps({"chat_a": [{"name": "周报", "path": "weekly.md"}]}))

    def test_sixty_seconds_grouping_dedup_and_preview(self):
        self.add(message("om_a", "周报", 1000))
        self.add(message("om_b", "只看金融", 1035))
        self.at = 1059
        self.process()
        self.assertEqual(self.store.listing(), ([], 2))
        self.at = 1060
        self.process()
        self.process()
        self.assertEqual(len(self.item()["messages"]), 2)
        self.assertEqual(len(self.model.calls), 1)
        self.e.live = False
        with self.assertRaises(ValueError):
            self.e.deliver(1, self.item()["revision"])
        self.assertFalse(self.channel.sent)

    def test_lookup_scope_and_quote(self):
        self.model.route = "lookup"
        self.sources()
        self.draft()
        self.assertEqual(self.item()["refs"][0]["name"], "周报")
        self.add(message("om_b", "群里也问", 1070, chat="other"))
        self.at = 1140
        self.process()
        self.assertEqual(self.item(2)["status"], "ask")
        self.assertEqual(sum(c == LOOKUP for c, _ in self.model.calls), 1)
        self.model.bad_quote = True
        self.add(message("om_c", "查上周", 1141))
        self.at = 1210
        self.process()
        self.assertEqual(self.item(3)["status"], "ask")

    def test_new_human_reply_cancels_and_unrelated_group_reply_does_not(self):
        d = self.draft()
        self.add(message("om_owner", "我来答", 1061, sender="owner", parent="om_a"))
        self.e.deliver(1, d["revision"])
        self.assertEqual(self.item()["status"], "handled")
        self.assertFalse(self.channel.sent)
        group = message("om_group", "单独问题", 1070, chat="group", kind="group")
        group["mentions"] = ["owner"]
        self.add(group)
        self.at = 1140
        self.process()
        self.add(
            message(
                "om_other",
                "另一件事",
                1135,
                sender="owner",
                chat="group",
                kind="group",
                parent="om_unrelated",
            )
        )
        self.e.deliver(2, self.item(2)["revision"])
        self.assertEqual(self.channel.sent[0][:2], ("om_group", ["peer"]))

    def test_quote_sent_reply_and_takeover(self):
        d = self.draft()
        self.e.deliver(1, d["revision"])
        self.add(message("om_sent", "【自动】历史答复", 1062, sender="owner", parent="om_a"))
        self.add(message("om_b", "那上周呢", 1070, parent="om_sent"))
        self.at = 1135
        self.process()
        self.assertEqual(len(self.item()["messages"]), 2)
        self.model.instruction = {"action": "wait", "reason": "本人会在飞书跟进。"}
        self.e.instruct(1, self.item()["revision"], "我自己回复")
        self.add(message("om_c", "追问", 1140, parent="om_b"))
        self.at = 1210
        self.process()
        self.assertEqual(self.item()["status"], "taken")
        with self.assertRaises(ValueError):
            self.e.instruct(1, 1, "过期指示")
        self.model.instruction = {"action": "ask", "question": "本次要承诺周几？"}
        self.e.instruct(1, self.item()["revision"], "交给你处理")
        self.assertEqual(self.item()["manual"], 0)

    def test_no_double_send_and_no_retry_after_ambiguous_receipt(self):
        d = self.draft()
        self.channel.fail = True
        with self.assertRaises(RuntimeError):
            self.e.deliver(1, d["revision"])
        self.assertEqual(self.item()["status"], "uncertain")
        self.e.deliver(1, self.item()["revision"])
        self.assertEqual(len(self.channel.sent), 1)

    def test_group_topic_format_and_recipient(self):
        from unittest.mock import patch

        from feishu import Feishu

        target = message("om_a", "周报", 1000, kind="group", topic="omt_topic")
        with patch("feishu.cli", return_value={"data": {"message_id": "om_receipt"}}) as request:
            self.assertEqual(Feishu().send(target, ["peer"], "37 条。", "test-uuid"), "om_receipt")
        args = request.call_args.args
        self.assertEqual(args[args.index("--message-id") + 1], "om_a")
        self.assertIn("--reply-in-thread", args)
        line = json.loads(args[args.index("--content") + 1])["zh_cn"]["content"][0]
        self.assertEqual(
            line,
            [
                {"tag": "text", "text": "【自动】"},
                {"tag": "at", "user_id": "peer"},
                {"tag": "text", "text": " 37 条。"},
            ],
        )

    def test_replaced_account_stops_before_delivery(self):
        d = self.draft()
        self.channel.me = "different_user"
        with self.assertRaises(RuntimeError):
            self.e.deliver(1, d["revision"])
        self.assertFalse(self.channel.sent)

    def test_historical_rows_and_at_all(self):
        self.add(message("om_old", "昨天", 900))
        g = message("om_all", "全员", 950, kind="group")
        g["mentions"] = ["all"]
        self.add(g)
        self.at = 1061
        self.process()
        self.assertEqual(len(self.store.listing()[0]), 1)
        with self.assertRaises(ValueError):
            self.e.deliver(1, self.item()["revision"])

    def test_newer_incoming_defers_old_draft(self):
        d = self.draft()
        self.add(message("om_b", "更正", 1061))
        self.e.deliver(1, d["revision"])
        self.assertEqual(self.item()["status"], "ask")
        self.assertFalse(self.channel.sent)

    def test_instruction_live_delivers_once_without_second_action(self):
        self.model.route = "ask"
        d = self.draft()
        self.e.instruct(1, d["revision"], "周五可以。")
        self.assertEqual(self.item()["status"], "sent")
        self.assertEqual([r[2] for r in self.channel.sent], ["周五可以。"])
        with self.assertRaises(ValueError):
            self.e.instruct(1, d["revision"], "周五可以。")
        self.e.tick(24)
        self.assertEqual(len(self.channel.sent), 1)

    def test_poll_closes_only_replied_matter_without_new_incoming(self):
        self.model.route = "ask"
        self.draft()
        self.add(message("om_b", "另一件事", 1065))
        self.at = 1130
        self.process()
        self.e.live = False
        self.at = 1145
        self.add(message("om_own", "周五之前我交付", 1140, sender="owner", parent="om_a"))
        self.e.tick(24)
        self.e.tick(24)
        self.assertEqual(self.item(1)["status"], "handled")
        self.assertEqual(self.item(2)["status"], "ask")
        self.assertEqual(sum(e["kind"] == "本人回复" for e in self.item()["events"]), 1)
        self.assertFalse(self.channel.sent)

    def test_poll_unquoted_reply_checks_scope_and_caches_no_match(self):
        self.model.route = "ask"
        self.draft()
        self.add(message("om_b", "另一件事", 1065))
        self.at = 1130
        self.process()
        self.at = 1160
        self.add(message("om_else", "说别的事", 1140, sender="owner"))
        self.e.tick(24)
        self.e.tick(24)
        self.assertTrue(all(self.item(n)["status"] == "ask" for n in [1, 2]))
        self.assertEqual(sum(c == MATCH_REPLIES for c, _ in self.model.calls), 1)
        self.add(message("om_own", "周五交付", 1160, sender="owner"))
        self.model.matches = [{"matter": 1, "owner_reply": "om_own"}]
        self.e.tick(24)
        self.assertEqual(self.item(1)["status"], "handled")
        self.assertEqual(self.item(2)["status"], "ask")

    def test_no_response_to_instruction_if_owner_answered_in_meantime(self):
        self.model.route = "ask"
        d = self.draft()
        self.add(message("om_own", "我答了", 1061, sender="owner", parent="om_a"))
        self.e.instruct(1, d["revision"], "替我说周五可以")
        self.assertEqual(self.item()["status"], "handled")
        self.assertFalse(self.channel.sent)
        self.assertFalse(any(c == DECIDE for c, _ in self.model.calls))

    def test_scoped_live_existing_preview_needs_new_explicit_instruction(self):
        self.e.live = False
        self.model.route = "ask"
        self.draft()
        self.e.live_chat = "chat_a"
        self.e.live_since = 1080
        self.at = 1090
        with self.store.connect(True) as db:
            db.execute("UPDATE matters SET status='draft',manual=1,draft='旧稿' WHERE id=1")
        Store(self.path / "inbox.sqlite")
        self.e.tick(24)
        self.assertFalse(self.channel.sent)
        self.assertEqual(self.item()["status"], "preview")
        self.e.instruct(1, self.item()["revision"], "周五可以。")
        self.assertEqual(self.item()["status"], "sent")
        self.add(message("om_b", "外部私聊", 1100, chat="other"))
        self.at = 1200
        self.process()
        self.e.instruct(2, self.item(2)["revision"], "周五可以。")
        self.assertEqual(self.item(2)["status"], "preview")
        self.assertEqual(len(self.channel.sent), 1)

    def test_instruction_lookup_and_ignore(self):
        self.model.route = "ask"
        self.e.live = False
        d = self.draft()
        self.sources()
        self.model.instruction = {"action": "lookup", "lookup": "查周报"}
        self.e.instruct(1, d["revision"], "从周报找这个数再回。")
        v = self.item()
        self.assertEqual(v["status"], "preview")
        self.assertEqual(v["refs"][0]["name"], "周报")
        self.model.instruction = {"action": "ignore", "reason": "本人说不用回。"}
        self.e.instruct(1, v["revision"], "不用回了。")
        self.assertEqual(self.item()["status"], "ignored")
        self.assertFalse(self.channel.sent)

    def test_structure_uses_real_message_assignments_and_call_scopes(self):
        self.model.route = "lookup"
        self.sources()
        self.draft()
        self.model.route = "ask"
        self.add(message("om_b", "另一会话", 1070, chat="other"))
        self.at = 1140
        self.process()
        scopes = {v["chat"]: v for v in self.store.structure()}
        scope = scopes["chat_a"]
        m = scope["matters"][0]
        self.assertEqual([c["stage"] for c in scope["calls"]], ["lookup", "route"])
        self.assertEqual(m["calls"], [c["id"] for c in scope["calls"]])
        self.assertEqual(scope["calls"][1]["result"]["groups"][0]["assigned"], [1])
        self.assertEqual(scope["calls"][0]["inputs"]["sources"], ["周报"])
        self.assertEqual(scopes["other"]["calls"][0]["inputs"]["candidates"], [])
        with self.store.connect(True) as db:
            db.execute("DELETE FROM model_calls")
        old = self.store.structure()[0]["matters"][0]
        self.assertFalse(old["calls"])
        self.assertTrue(old["messages"])


class EvidenceLookup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.manifest = self.root / "sources.json"
        self.repo = self.root / "repo"
        self.repo.mkdir()

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(self.repo), *args], stderr=subprocess.DEVNULL, text=True
            ).strip()

        git("init", "-q")
        (self.repo / "clock.py").write_text("reply_delay = 60\n")
        (self.repo / "private.py").write_text("reply_delay = private_marker\n")
        (self.repo / "alias.py").symlink_to("private.py")
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "fixture")
        self.rev = git("rev-parse", "HEAD")
        (self.repo / "clock.py").write_text("reply_delay = unpublished_marker\n")
        (self.root / "history.md").write_text("2026 年 12 月，团队选择按事项保存上下文。\n")
        (self.root / "internal.md").write_text("仅限 A 的内部历史。\n")
        self.config = {
            "*": [
                {
                    "type": "repo",
                    "name": "公开代码",
                    "path": "repo",
                    "revision": self.rev,
                    "paths": ["clock.py", "alias.py"],
                },
                {"type": "history", "name": "可分享记录", "path": "history.md"},
            ],
            "chat_a": [{"type": "history", "name": "A 的工作记录", "path": "internal.md"}],
        }
        self.manifest.write_text(json.dumps(self.config))
        self.calls = []

    def plan(self, contract, data):
        self.calls.append((contract, data))
        self.assertEqual(contract, SEARCH)
        return {
            "sources": ["公开代码", "可分享记录", "A 的工作记录", "/etc/passwd"],
            "terms": ["reply_delay", "事项", "内部"],
        }

    def test_only_authorized_snapshot_and_history_are_searchable(self):
        result = gather(self.plan, self.manifest, "chat_b", "查记录和代码", {})
        seen = "\n".join(r["text"] for r in result)
        self.assertIn("reply_delay = 60", seen)
        self.assertIn("按事项", seen)
        self.assertNotIn("marker", seen)
        self.assertNotIn("内部历史", seen)
        self.assertIn(self.rev[:12], result[0]["name"])
        self.assertIn("clock.py L1", result[0]["name"])
        self.assertNotIn("A 的工作记录", [r["name"] for r in self.calls[0][1]["catalog"]])
        self.assertIn("A 的工作记录", [r["name"] for r in source_catalog(self.manifest, "chat_a")])

    def test_no_matching_source_or_broken_revision_asks_without_making_up_an_answer(self):
        def irrelevant(*_):
            return {"sources": ["/etc/passwd"], "terms": ["unrelated"]}

        self.assertEqual(lookup(irrelevant, self.manifest, "chat_b", {}, "查事实")["action"], "ask")
        self.config["*"][0]["revision"] = "HEAD"
        self.manifest.write_text(json.dumps(self.config))
        self.assertEqual(lookup(self.plan, self.manifest, "chat_b", {}, "查事实")["action"], "ask")

    def test_invalid_quote_fails_even_when_retrieval_finds_correct_source(self):
        def ask(contract, data):
            if contract == SEARCH:
                return self.plan(contract, data)
            return {
                "action": "reply",
                "draft": "未发布的值",
                "refs": [{"name": data["sources"][0]["name"], "quote": "unpublished_marker"}],
            }

        self.assertEqual(lookup(ask, self.manifest, "chat_a", {}, "查计时")["action"], "ask")


if __name__ == "__main__":
    unittest.main()
