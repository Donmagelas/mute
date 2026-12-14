import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS matters (
 id INTEGER PRIMARY KEY, chat TEXT NOT NULL, topic TEXT NOT NULL, title TEXT NOT NULL,
 status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', question TEXT NOT NULL DEFAULT '',
 draft TEXT NOT NULL DEFAULT '', refs TEXT NOT NULL DEFAULT '[]', lookup TEXT NOT NULL DEFAULT '',
 target TEXT NOT NULL, manual INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 1,
 updated REAL NOT NULL, discussion TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS matter_scope ON matters(chat,topic,updated);
CREATE TABLE IF NOT EXISTS incoming (
 id TEXT PRIMARY KEY, chat TEXT NOT NULL, topic TEXT NOT NULL, sender TEXT NOT NULL,
 at REAL NOT NULL, live INTEGER NOT NULL, data TEXT NOT NULL, matter INTEGER REFERENCES matters(id)
);
CREATE INDEX IF NOT EXISTS pending ON incoming(matter,at);
CREATE TABLE IF NOT EXISTS events (
 seq INTEGER PRIMARY KEY, matter INTEGER NOT NULL REFERENCES matters(id), at REAL NOT NULL,
 kind TEXT NOT NULL, text TEXT NOT NULL, message_id TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS outbox (
 target TEXT PRIMARY KEY, matter INTEGER NOT NULL REFERENCES matters(id), key TEXT NOT NULL UNIQUE,
 body TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS model_calls (
 id INTEGER PRIMARY KEY, stage TEXT NOT NULL, chat TEXT NOT NULL, topic TEXT NOT NULL,
 started REAL NOT NULL, finished REAL, status TEXT NOT NULL DEFAULT 'running',
 inputs TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}', runtime TEXT NOT NULL DEFAULT '{}'
);
"""


def encode(value):
    return json.dumps(value, ensure_ascii=False)


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            # Old drafts were saved for review. Never promote them into a send queue.
            db.execute(
                "UPDATE matters SET status='preview',manual=0,revision=revision+1 WHERE status='draft'"
            )

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=50)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def setting(self, key, default=""):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row[0] if row else default

    @staticmethod
    def set(db, key, value):
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, str(value)))

    @staticmethod
    def ingest(db, msg, live=False):
        db.execute(
            "INSERT OR IGNORE INTO incoming(id,chat,topic,sender,at,live,data) VALUES(?,?,?,?,?,?,?)",
            (msg["id"], msg["chat"], msg["topic"], msg["sender"], msg["at"], int(live), encode(msg)),
        )

    @staticmethod
    def event(db, number, at, kind, text, message_id=None):
        db.execute(
            "INSERT OR IGNORE INTO events(matter,at,kind,text,message_id) VALUES(?,?,?,?,?)",
            (number, at, kind, text, message_id),
        )

    def waiting(self, now):
        with self.connect() as db:
            rows = db.execute("SELECT data FROM incoming WHERE matter IS NULL ORDER BY at,id").fetchall()
        buckets = {}
        for row in rows:
            m = json.loads(row[0])
            key = (m["chat"], m["topic"], m["sender"])
            batches = buckets.setdefault(key, [])
            if not batches or m["at"] >= batches[-1][0]["at"] + 60 or len(batches[-1]) >= 24:
                batches.append([])
            batches[-1].append(m)
        return sorted(
            (batch for batches in buckets.values() for batch in batches if batch[0]["at"] + 60 <= now),
            key=lambda b: b[0]["at"],
        )

    def detail(self, number, db=None):
        if db is None:
            with self.connect() as connection:
                return self.detail(number, connection)
        record = db.execute("SELECT * FROM matters WHERE id=?", (number,)).fetchone()
        if not record:
            raise ValueError("事项不存在。")
        item = dict(record)
        item["refs"] = json.loads(item["refs"])
        item["messages"] = [
            json.loads(r[0])
            for r in db.execute("SELECT data FROM incoming WHERE matter=? ORDER BY at,id", (number,))
        ]
        item["events"] = [
            dict(r)
            for r in db.execute(
                "SELECT at,kind,text,message_id FROM events WHERE matter=? ORDER BY at,seq", (number,)
            )
        ]
        return item

    def listing(self):
        with self.connect() as db:
            rows = db.execute("""SELECT m.id,m.title,m.status,m.updated,m.revision,i.data FROM matters m
                JOIN incoming i ON m.target=i.id ORDER BY m.updated DESC,m.id DESC""").fetchall()
            pending = db.execute("SELECT count(*) FROM incoming WHERE matter IS NULL").fetchone()[0]
        items = []
        for r in rows:
            m = json.loads(r["data"])
            item = dict(r)
            del item["data"]
            item.update(name=m["name"], label=m["label"], kind=m["kind"], topic=bool(m["topic"]))
            items.append(item)
        return items, pending

    def structure(self):
        with self.connect() as db:
            db.execute("BEGIN")
            messages = db.execute("SELECT id,matter,data FROM incoming ORDER BY at,id").fetchall()
            matters = [
                dict(r)
                for r in db.execute(
                    "SELECT id,title,status,discussion,reason,updated FROM matters ORDER BY updated DESC,id DESC"
                )
            ]
            calls = [dict(r) for r in db.execute("SELECT * FROM model_calls ORDER BY id DESC")]
            receipts = {
                r["matter"]: r["n"]
                for r in db.execute(
                    "SELECT matter,count(*) n FROM outbox WHERE receipt IS NOT NULL GROUP BY matter"
                )
            }
        sources = {}
        by_message = {}
        by_id = {m["id"]: m for m in matters}
        for row in messages:
            m = json.loads(row["data"])
            key = (m["chat"], m["topic"])
            n = row["matter"]
            scope = sources.setdefault(
                key,
                {
                    "chat": key[0],
                    "topic": key[1],
                    "kind": m["kind"],
                    "label": m["label"] or m["name"],
                    "matters": [],
                    "pending": [],
                    "calls": [],
                },
            )
            entry = {"id": m["id"], "text": m["text"][:200], "parent": m["parent"], "at": m["at"]}
            by_message[m["id"]] = n
            if n is None:
                scope["pending"].append(entry)
                continue
            item = by_id[n]
            if "messages" not in item:
                item.update(messages=[], receipts=receipts.get(n, 0), calls=[])
                scope["matters"].append(item)
            item["messages"].append(entry)
        for call in calls:
            scope = sources.get((call.pop("chat"), call.pop("topic")))
            if not scope:
                continue
            for field in ("inputs", "result", "runtime"):
                call[field] = json.loads(call[field])
            inputs = call["inputs"]
            result = call["result"]
            related = {inputs.get("matter")}
            related.update(by_message.get(mid) for mid in inputs.get("messages", []))
            if call["stage"] == "match":
                related.update(inputs.get("candidates", []))
            for g in result.get("groups", []):
                ids = g.get("ids")
                g["assigned"] = (
                    sorted(
                        {by_message[mid] for mid in ids if isinstance(mid, str) and by_message.get(mid)}
                    )
                    if isinstance(ids, list)
                    else []
                )
            scope["calls"].append(call)
            for n in related:
                if n in by_id:
                    by_id[n]["calls"].append(call["id"])
        for scope in sources.values():
            scope["matters"].sort(key=lambda m: m["updated"], reverse=True)
        return list(sources.values())
