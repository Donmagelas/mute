import time
import uuid
from threading import Lock

from evidence import SEARCH, source_catalog
from routing import (
    CHECK,
    DECIDE,
    LOOKUP,
    MATCH_REPLIES,
    ROUTE,
    brief,
    clean,
    draft_text,
    lookup,
    need,
    validate_decision,
)
from store import Store, encode

STATES = {"ignore": "ignored", "ask": "ask", "human": "handled", "wait": "taken"}


def compact(item):
    return {
        "id": item["id"],
        "title": item["title"],
        "status": item["status"],
        "recent_incoming": [m["text"][:600] for m in item["messages"][-4:]],
        "sender": item["messages"][-1]["name"],
        "record": [{k: e[k] for k in ("kind", "text")} for e in item["events"][-6:]],
        "question": item["question"],
        "draft_preview": item["draft"],
        "refs": item["refs"],
    }


def human_rows(history, last, me, auto_ids):
    return [
        m
        for m in history
        if m["sender"] == me
        and m["user"]
        and not m["deleted"]
        and m["at"] >= last["at"]
        and m["id"] not in auto_ids
    ]


class Engine:
    def __init__(self, store, channel, model, manifest, live=False, clock=time.time, live_chat=None):
        self.store, self.channel, self.model, self.manifest = store, channel, model, manifest
        self.live, self.clock = live, clock
        self.live_chat = live_chat
        self.model_lock = Lock()
        self.delivery_lock = Lock()
        self.reply_checks = {}
        self.live_since = clock()

    def bind(self):
        me = self.channel.identity()
        if not me or ((self.live or self.live_chat) and not self.channel.send_scope):
            raise RuntimeError("当前飞书用户缺少实发权限 im:message.send_as_user。")
        with self.store.connect(True) as db:
            old = db.execute("SELECT value FROM settings WHERE key='me'").fetchone()
            if old and old[0] != me:
                raise RuntimeError("该收件箱属于另一个飞书账号，请选择独立的数据目录。")
            Store.set(db, "me", me)
            for row in db.execute("SELECT id,target FROM matters WHERE status='ready'").fetchall():
                if not self.eligible(db, row):
                    db.execute(
                        "UPDATE matters SET status='preview',revision=revision+1 WHERE id=?",
                        (row["id"],),
                    )

    def collect(self, hours):
        end = self.clock()
        cursor = self.store.setting("cursor")
        start = float(cursor) - 180 if cursor else end - hours * 3600
        if self.channel.identity() != self.store.setting("me"):
            raise RuntimeError("飞书账号发生变化，请检查当前用户授权。")
        rows = self.channel.search(start, end)
        for mid, row in rows.items():
            with self.store.connect() as db:
                if db.execute("SELECT 1 FROM incoming WHERE id=?", (mid,)).fetchone():
                    continue
            m = self.channel.detail(mid, row)
            if m["deleted"] or not m["user"] or m["sender"] == self.channel.me:
                continue
            if m["kind"] not in ("group", "p2p") or (
                m["kind"] == "group" and self.channel.me not in m["mentions"]
            ):
                continue
            with self.store.connect(True) as db:
                Store.ingest(db, m, self.can_reply_in(m["chat"]) and m["at"] >= self.live_since)
        with self.store.connect(True) as db:
            Store.set(db, "cursor", end)

    def context(self, batch):
        first = batch[0]
        scope = (first["chat"], first["topic"])
        history = self.channel.history(first)
        if any(m["chat"] != scope[0] or m["topic"] != scope[1] for m in history):
            raise RuntimeError("飞书前文来源与原会话不符。")
        wanted = {mid for m in batch for mid in (m["parent"], m["root"]) if mid}
        seen = {m["id"] for m in history}
        for mid in sorted(wanted - seen):
            source = self.channel.detail(mid, {"chat_id": scope[0], "chat_type": first["kind"]})
            if source["chat"] == scope[0] and (
                source["topic"] == scope[1] or (scope[1] and not source["topic"])
            ):
                history.append(source)
        with self.store.connect() as db:
            ids = [
                r[0]
                for r in db.execute(
                    "SELECT id FROM matters WHERE chat=? AND topic=? ORDER BY updated DESC LIMIT 8",
                    scope,
                )
            ]
            anchors = {}
            for mid in wanted:
                row = db.execute(
                    """SELECT m.id FROM matters m WHERE m.chat=? AND m.topic=? AND
                   (m.id=(SELECT matter FROM incoming WHERE id=?) OR m.id=(SELECT matter FROM events WHERE message_id=?))""",
                    (*scope, mid, mid),
                ).fetchone()
                if row:
                    anchors[mid] = row[0]
                    if row[0] not in ids:
                        ids.append(row[0])
            candidates = {n: self.store.detail(n, db) for n in ids}
            auto = {r[0] for r in db.execute("SELECT receipt FROM outbox WHERE receipt IS NOT NULL")}
        history.sort(key=lambda m: (m["at"], m["id"]))
        return history, candidates, anchors, auto

    def traced(self, source, **inputs):
        def ask(contract, data):
            stages = {
                ROUTE: "route",
                LOOKUP: "lookup",
                SEARCH: "search",
                DECIDE: "instruction",
                MATCH_REPLIES: "match",
                CHECK: "check",
            }
            stage = stages[contract]
            context = dict(inputs)
            if stage == "route":
                context.update(
                    candidates=[m["id"] for m in data["matters"]],
                    history=len(data["history"]),
                    anchors=data["known_references"],
                )
            elif stage == "search":
                context.update(task=data["task"], sources=[s["name"] for s in data["catalog"]])
            elif stage == "lookup":
                context.update(task=data["task"], sources=[s["name"] for s in data["sources"]])
            elif stage == "match":
                context.update(
                    candidates=[m["id"] for m in data["waiting"]],
                    owner_count=len(data["owner_messages"]),
                )
            with self.store.connect(True) as db:
                call_id = db.execute(
                    "INSERT INTO model_calls(stage,chat,topic,started,inputs) VALUES(?,?,?,?,?)",
                    (stage, source["chat"], source["topic"], self.clock(), encode(context)),
                ).lastrowid
            summary = {}
            status = "failed"
            try:
                response = self.model.ask(contract, data)
                if stage == "route":
                    summary["groups"] = [
                        {k: g.get(k) for k in ("ids", "matter", "title", "action", "reason")}
                        for g in response.get("groups", [])
                        if isinstance(g, dict)
                    ]
                elif stage == "search":
                    summary = {k: response.get(k, []) for k in ("terms", "sources")}
                elif stage == "match":
                    summary["matches"] = response.get("matches", [])
                else:
                    summary = {
                        k: response[k]
                        for k in ("action", "reason", "owner_reply", "uncertain")
                        if k in response
                    }
                status = "completed"
                return response
            finally:
                runtime = getattr(self.model, "sample_runtime", {})
                with self.store.connect(True) as db:
                    db.execute(
                        "UPDATE model_calls SET finished=?,status=?,result=?,runtime=? WHERE id=?",
                        (self.clock(), status, encode(summary), encode(runtime), call_id),
                    )

        return ask

    def process(self, batch):
        with self.model_lock:
            history, items, anchors, auto = self.context(batch)
            messages = {m["id"]: m for m in batch}
            visible = [m for m in history if not m["deleted"] and m["id"] not in messages]
            before = [m for m in visible if m["at"] <= batch[-1]["at"]][-12:]
            humans = human_rows(visible, batch[0], self.channel.me, auto)
            quotes = {s for m in batch for s in (m["parent"], m["root"]) if s}
            context = {
                m["id"]: brief(m, self.channel.me)
                for m in before + [m for m in visible if m["id"] in quotes] + humans[-20:]
            }
            packet = {
                "incoming": [brief(m, self.channel.me) for m in batch],
                "history": list(context.values()),
                "matters": [compact(item) for item in items.values()],
                "known_references": anchors,
                "catalog": source_catalog(self.manifest, batch[0]["chat"]),
            }
            try:
                raw = self.traced(batch[0], messages=list(messages))(ROUTE, packet)["groups"]
                ids = [i for g in raw for i in g["ids"]]
                if sorted(ids) != sorted(messages) or not all(g["ids"] for g in raw):
                    raise ValueError("消息归属不完整。")
                output = []
                assigned = set()
                for group in raw:
                    subset = sorted(
                        (messages[i] for i in group["ids"]), key=lambda m: (m["at"], m["id"])
                    )
                    subset_ids = {m["id"] for m in subset}
                    if any(m["parent"] in messages and m["parent"] not in subset_ids for m in subset):
                        raise ValueError("同批消息中的明确引用被分到了不同事项。")
                    d = validate_decision(group, ("ask", "lookup", "reply", "ignore"))
                    tied = {
                        anchors[ref]
                        for m in subset
                        for ref in [m["parent"] if m["parent"] in anchors else m["root"]]
                        if ref in anchors
                    }
                    number = group.get("matter")
                    if len(tied) > 1 or (
                        number is not None and (type(number) is not int or number not in items)
                    ):
                        raise ValueError("事项归属不明确。")
                    if tied:
                        number = tied.pop()
                    if number is not None and number in assigned:
                        raise ValueError("同一事项被重复分组，请确认。")
                    assigned.add(number)
                    owner = self.owner_reply(humans, subset, d["owner_reply"], items.get(number))
                    if owner:
                        d.update(
                            action="human",
                            reason="你已在飞书回复这件事。",
                            owner=owner,
                            draft="",
                            question="",
                        )
                    elif len(humans) > 20 and d["action"] == "reply":
                        d.update(need("后续有多条你的回复，请核实这件事是否还要回。"))
                    elif d["action"] == "lookup" and not (number and items[number]["manual"]):
                        task = d["lookup"]
                        lookup_input = {
                            "incoming": [brief(m, self.channel.me) for m in subset],
                            "previous": compact(items[number]) if number else None,
                        }
                        d.update(
                            lookup(
                                self.traced(subset[0], messages=[m["id"] for m in subset]),
                                self.manifest,
                                subset[0]["chat"],
                                lookup_input,
                                task,
                            )
                        )
                        d["lookup"] = task
                    output.append((subset, number, d))
            except (KeyError, TypeError, IndexError, ValueError) as exc:
                output = []
                by_id = {}
                for m in batch:
                    d = need("这条消息需要怎么处理？", "模型结果无法核对：" + str(exc)[:120])
                    d["title"] = m["text"][:48]
                    group = by_id.get(m["parent"])
                    if group is None:
                        group = ([m], anchors.get(m["parent"]) or anchors.get(m["root"]), d)
                        output.append(group)
                    else:
                        group[0].append(m)
                    by_id[m["id"]] = group
            for subset, number, d in output:
                self.record(subset, number, d)

    @staticmethod
    def owner_reply(humans, subset, suggested, item):
        ids = {m["id"] for m in subset}
        if item:
            ids.update(m["id"] for m in item["messages"])
            ids.update(e["message_id"] for e in item["events"] if e["message_id"])
        for m in reversed(humans):
            if m["at"] < subset[-1]["at"]:
                continue
            ref = m["parent"] or m["root"]
            if ref in ids or (not ref and m["id"] == suggested):
                return m
        return None

    def record(self, subset, number, d):
        first, last = subset[0], subset[-1]
        now = self.clock()
        with self.store.connect(True) as db:
            if any(
                db.execute("SELECT matter FROM incoming WHERE id=?", (m["id"],)).fetchone()[0]
                is not None
                for m in subset
            ):
                return
            title = clean(d.get("title"), 100) or first["text"][:60] or "飞书来信"
            if number is None:
                number = db.execute(
                    "INSERT INTO matters(chat,topic,title,status,target,updated) VALUES(?,?,?,?,?,?)",
                    (first["chat"], first["topic"], title, "ask", last["id"], now),
                ).lastrowid
            row = db.execute("SELECT * FROM matters WHERE id=?", (number,)).fetchone()
            if d["action"] == "lookup" and not row["manual"]:
                d.update(need("请确认需要查的资料和回复口径。", "处理期间本人接手状态发生了变化。"))
            db.executemany(
                "UPDATE incoming SET matter=? WHERE id=?", ((number, m["id"]) for m in subset)
            )
            if row["status"] == "uncertain":
                Store.event(db, number, now, "处理记录", "收到追问。上次发送回执待核对。")
                db.execute("UPDATE matters SET revision=revision+1,updated=? WHERE id=?", (now, number))
                return
            owner = d.get("owner")
            if owner:
                state = "handled"
            elif row["manual"]:
                state = "taken"
            else:
                state = self.outcome(db, {"target": last["id"]}, d["action"])
            if owner:
                Store.event(db, number, owner["at"], "本人回复", owner["text"], owner["id"])
            reason = d.get("reason", "")
            question = d.get("question", "")
            draft = d.get("draft", "")
            if state == "taken":
                reason, question, draft = "你已接手这件事。", "", ""
            Store.event(db, number, now, "处理记录", reason or title)
            db.execute(
                """UPDATE matters SET status=?,reason=?,question=?,draft=?,refs=?,lookup=?,target=?,
                     revision=revision+1,updated=? WHERE id=?""",
                (
                    state,
                    reason,
                    question,
                    draft,
                    encode(d.get("refs", [])),
                    d.get("lookup", ""),
                    last["id"],
                    now,
                    number,
                ),
            )

    def can_reply_in(self, chat):
        return self.live or self.live_chat == chat

    def eligible(self, db, row):
        r = db.execute("SELECT chat,at,live FROM incoming WHERE id=?", (row["target"],)).fetchone()
        if not self.can_reply_in(r["chat"]) or not r["live"]:
            return False
        if r["at"] >= self.live_since:
            return True
        instruction = db.execute(
            "SELECT 1 FROM events WHERE matter=(SELECT matter FROM incoming WHERE id=?) AND kind='你告诉 mute' AND at>=?",
            (row["target"], self.live_since),
        ).fetchone()
        return bool(instruction)

    def outcome(self, db, row, action):
        if action == "reply":
            return "ready" if self.eligible(db, row) else "preview"
        return STATES[action]

    def mark_handled(self, db, number, owner):
        Store.event(db, number, owner["at"], "本人回复", owner["text"], owner["id"])
        db.execute(
            "UPDATE matters SET status='handled',manual=0,draft='',question='',reason='你已在飞书回复。',revision=revision+1,updated=? WHERE id=?",
            (self.clock(), number),
        )

    def sync_owner_replies(self, chat, topic):
        with self.model_lock, self.delivery_lock:
            if self.channel.identity() != self.store.setting("me"):
                raise RuntimeError("飞书账号发生变化，请检查当前用户授权。")
            with self.store.connect() as db:
                records = db.execute(
                    "SELECT id FROM matters WHERE chat=? AND topic=? AND status IN ('ask','taken','ready','preview','uncertain') ORDER BY id",
                    (chat, topic),
                ).fetchall()
                items = {r[0]: self.store.detail(r[0], db) for r in records}
                auto = {r[0] for r in db.execute("SELECT receipt FROM outbox WHERE receipt IS NOT NULL")}
                pending = db.execute(
                    "SELECT o.body,i.at FROM outbox o JOIN incoming i ON i.id=o.target WHERE o.receipt IS NULL AND i.chat=? AND i.topic=?",
                    (chat, topic),
                ).fetchall()
                key = "owner_scan:" + chat + ":" + topic
                cursor = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if not items:
                self.reply_checks.pop(key, None)
                return
            targets = {
                n: next(m for m in i["messages"] if m["id"] == i["target"]) for n, i in items.items()
            }
            earliest = min(targets.values(), key=lambda m: m["at"])
            since = max(earliest["at"], float(cursor[0]) - 180 if cursor else earliest["at"])
            end = self.clock()
            history = self.channel.history(earliest, since=since)
            visible = [
                m for m in history if m["chat"] == chat and m["topic"] == topic and not m["deleted"]
            ]
            humans = [
                m
                for m in human_rows(visible, earliest, self.channel.me, auto)
                if m["at"] >= since
                and not any(
                    m["at"] >= r["at"] and m["text"].strip() == "【自动】" + r["body"] for r in pending
                )
            ]
            matches = {}
            ambiguous = []
            for m in humans:
                if m["parent"] or m["root"]:
                    candidates = [
                        n for n, item in items.items() if self.owner_reply([m], [targets[n]], "", item)
                    ]
                    if len(candidates) == 1:
                        matches[candidates[0]] = m
                else:
                    ambiguous.append(m)
            remaining = {n: i for n, i in items.items() if n not in matches}
            signature = (
                tuple((n, i["revision"]) for n, i in remaining.items()),
                tuple((m["id"], m.get("version")) for m in ambiguous),
            )
            if remaining and ambiguous and self.reply_checks.get(key) != signature:
                for offset in range(0, len(ambiguous), 20):
                    chunk = ambiguous[offset : offset + 20]
                    by_id = {m["id"]: m for m in chunk}
                    context = [brief(m, self.channel.me) for m in visible if m["at"] <= chunk[-1]["at"]][
                        -45:
                    ]
                    result = self.traced(earliest)(
                        MATCH_REPLIES,
                        {
                            "waiting": [compact(i) for i in remaining.values()],
                            "owner_messages": [brief(m, self.channel.me) for m in chunk],
                            "context": context,
                        },
                    )
                    links = result.get("matches")
                    if not isinstance(links, list) or not all(
                        isinstance(link, dict)
                        and isinstance(link.get("owner_reply"), str)
                        and type(link.get("matter")) is int
                        for link in links
                    ):
                        raise ValueError("本人回复匹配结果无效。")
                    for link in links:
                        n = link["matter"]
                        m = by_id.get(link["owner_reply"])
                        if n in remaining and m and m["at"] >= targets[n]["at"]:
                            matches[n] = m
                self.reply_checks[key] = signature
            with self.store.connect(True) as db:
                for n, m in matches.items():
                    self.mark_handled(db, n, m)
                Store.set(db, key, end)

    def tick(self, hours):
        errors = []
        try:
            self.collect(hours)
        except (RuntimeError, OSError, ValueError) as exc:
            errors.append(str(exc))
        blocked = set()
        for batch in self.store.waiting(self.clock()):
            scope = (batch[0]["chat"], batch[0]["topic"])
            if scope in blocked:
                continue
            try:
                self.process(batch)
            except (RuntimeError, OSError, ValueError, TimeoutError) as exc:
                blocked.add(scope)
                errors.append(str(exc))
        with self.store.connect() as db:
            scopes = db.execute(
                "SELECT DISTINCT chat,topic FROM matters WHERE status IN ('ask','taken','preview','uncertain')"
            ).fetchall()
        for scope in scopes:
            try:
                self.sync_owner_replies(*scope)
            except (RuntimeError, OSError, ValueError) as exc:
                errors.append(str(exc))
        if self.live or self.live_chat:
            with self.store.connect() as db:
                ready = [
                    (r["id"], r["revision"])
                    for r in db.execute("SELECT * FROM matters WHERE status='ready' AND manual=0")
                    if self.eligible(db, r)
                ]
            for number, rev in ready:
                try:
                    self.deliver(number, rev)
                except (RuntimeError, ValueError) as exc:
                    errors.append(str(exc))
        if errors:
            raise RuntimeError(" / ".join(errors[:3]))

    def instruct(self, number, revision, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 2400:
            raise ValueError("请用 1 至 2400 字说明情况或希望 mute 怎么处理。")
        text = text.strip()
        original = self.store.detail(number)
        if original["revision"] != revision:
            raise ValueError("事项已更新，请查看最新状态。")
        self.sync_owner_replies(original["chat"], original["topic"])
        with self.model_lock:
            item = self.store.detail(number)
            if item["status"] == "handled":
                return
            if item["revision"] != revision or item["status"] not in (
                "ask",
                "taken",
                "ready",
                "preview",
            ):
                raise ValueError("事项已更新，请查看最新状态。")
            packet = {
                "matter": compact(item),
                "owner_instruction": text,
                "catalog": source_catalog(self.manifest, item["chat"]),
            }
            decision = validate_decision(
                self.traced(item, matter=number)(DECIDE, packet),
                ("reply", "ask", "lookup", "ignore", "wait"),
            )
            task = decision["lookup"] if decision["action"] == "lookup" else ""
            if task:
                decision = lookup(
                    self.traced(item, matter=number), self.manifest, item["chat"], packet, task
                )
            with self.delivery_lock, self.store.connect(True) as db:
                row = db.execute("SELECT * FROM matters WHERE id=?", (number,)).fetchone()
                if row["revision"] != revision:
                    raise ValueError("这件事有新进展，请查看最新状态。")
                now = self.clock()
                Store.event(db, number, now, "你告诉 mute", text)
                if self.can_reply_in(item["chat"]):
                    db.execute("UPDATE incoming SET live=1 WHERE id=?", (item["target"],))
                state = self.outcome(db, row, decision["action"])
                db.execute(
                    """UPDATE matters SET status=?,manual=?,draft=?,reason=?,question=?,lookup=?,refs=?,revision=revision+1,updated=? WHERE id=?""",
                    (
                        state,
                        int(state == "taken"),
                        decision["draft"] if decision["action"] == "reply" else "",
                        decision["reason"],
                        decision["question"] if state == "ask" else "",
                        task,
                        encode(decision["refs"]),
                        now,
                        number,
                    ),
                )
                Store.event(db, number, now, "处理记录", decision["reason"])
        if state == "ready":
            self.deliver(number, revision + 1)

    def deliver(self, number, revision):
        with self.model_lock, self.delivery_lock:
            with self.store.connect() as db:
                item = self.store.detail(number, db)
                if not self.eligible(db, item):
                    raise ValueError("这条来信仅供试跑。")
                if item["revision"] != revision or item["status"] != "ready":
                    return
                if db.execute("SELECT 1 FROM outbox WHERE target=?", (item["target"],)).fetchone():
                    raise ValueError("已有发送记录，请核对飞书回执。")
                auto = {r[0] for r in db.execute("SELECT receipt FROM outbox WHERE receipt IS NOT NULL")}
            body = draft_text(item["draft"])
            target = next(m for m in item["messages"] if m["id"] == item["target"])
            if self.channel.identity() != self.store.setting("me") or not self.channel.send_scope:
                raise RuntimeError("当前飞书身份或发送权限有变化。")
            current = self.channel.detail(
                target["id"], {"chat_id": target["chat"], "chat_type": target["kind"]}
            )
            if (
                not current
                or current["deleted"]
                or current["text"] != target["text"]
                or current.get("version") != target.get("version")
            ):
                return self.hold(number, "原消息已更改、撤回或暂时不可见，请核实。")
            if current["chat"] != target["chat"] or current["sender"] != target["sender"]:
                return self.hold(number, "飞书返回的原消息来源发生变化，请核实。")
            history = self.channel.history(target)
            humans = human_rows(history, target, self.channel.me, auto)
            owner = self.owner_reply(humans, [target], "", item)
            if humans and not owner:
                if len(humans) > 20:
                    return self.hold(number, "请先核对后续的本人回复。")
                check = self.traced(item, matter=number)(
                    CHECK,
                    {
                        "incoming": [brief(target, self.channel.me)],
                        "matter": compact(item),
                        "history": [brief(m, self.channel.me) for m in humans],
                    },
                )
                owner = self.owner_reply(humans, [target], check.get("owner_reply"), item)
                if not owner and (check.get("uncertain") is not False or check.get("owner_reply")):
                    return self.hold(number, "请确认你后来的飞书消息是否已经答了这件事。")
                latest = self.channel.history(target)
                if [(m["id"], m["text"], m["deleted"]) for m in latest] != [
                    (m["id"], m["text"], m["deleted"]) for m in history
                ]:
                    return self.hold(number, "核对期间对话有更新，请看最新消息。")
            if owner:
                with self.store.connect(True) as db:
                    self.mark_handled(db, number, owner)
                return
            # Do not send a stale answer while the next batch is still being indexed or classified.
            if any(
                m["at"] > target["at"]
                and not m["deleted"]
                and m["user"]
                and m["sender"] == target["sender"]
                and (m["kind"] == "p2p" or self.channel.me in m["mentions"])
                for m in history
            ):
                return self.hold(number, "对方又发了消息，请结合最新来信补充处理意见。")
            key = str(uuid.uuid4())
            with self.store.connect(True) as db:
                db.execute(
                    "INSERT INTO outbox(target,matter,key,body,state) VALUES(?,?,?,?,'pending')",
                    (target["id"], number, key, body),
                )
                db.execute(
                    "UPDATE matters SET status='uncertain',reason='正在核对发送回执。',revision=revision+1 WHERE id=?",
                    (number,),
                )
            try:
                receipt = self.channel.send(target, [target["sender"]], body, key)
            except Exception:
                with self.store.connect(True) as db:
                    db.execute(
                        "UPDATE matters SET reason='未取得飞书回执，请到原对话核对后接手。' WHERE id=?",
                        (number,),
                    )
                raise
            with self.store.connect(True) as db:
                db.execute("UPDATE outbox SET state='sent',receipt=? WHERE key=?", (receipt, key))
                db.execute(
                    "UPDATE matters SET status='sent',draft=?,question='',reason='飞书已返回发送回执。',revision=revision+1,updated=? WHERE id=?",
                    (body, self.clock(), number),
                )
                Store.event(db, number, self.clock(), "自动回复", body, receipt)

    def hold(self, number, question):
        with self.store.connect(True) as db:
            db.execute(
                "UPDATE matters SET status='ask',question=?,reason='发送前复查转为待确认。',revision=revision+1,updated=? WHERE id=?",
                (question, self.clock(), number),
            )
            Store.event(db, number, self.clock(), "处理记录", question)
