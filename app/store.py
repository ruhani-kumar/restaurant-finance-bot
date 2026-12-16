"""Conversation memory and the run log, in one small SQLite file (var/ops.db)."""
import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from dataclasses import asdict

from .data import ROOT
from .metrics import Result, Source, Table

PATH = ROOT / "var" / "ops.db"
_lock = threading.Lock()


def _plain(v):
    return v.item() if hasattr(v, "item") else str(v)          # numpy numbers


def who(chat_id) -> str:
    """The log keeps a short hash, not the Telegram ID."""
    return hashlib.sha256(str(chat_id).encode()).hexdigest()[:10]


class Store:
    def __init__(self, path=PATH):
        path.parent.mkdir(exist_ok=True)
        self.con = sqlite3.connect(path, check_same_thread=False)
        self.con.execute("""CREATE TABLE IF NOT EXISTS answers(
            id INTEGER PRIMARY KEY, at TEXT, chat TEXT, kind TEXT, question TEXT, text TEXT, calls TEXT, results TEXT,
            provider TEXT, tokens INT, seconds REAL, guard TEXT, blocked TEXT, error TEXT, forgotten INT DEFAULT 0)""")
        self.con.commit()

    def save(self, chat_id, a, kind="text") -> int:
        with _lock:
            cur = self.con.execute(
                "INSERT INTO answers(at,chat,kind,question,text,calls,results,provider,tokens,seconds,guard,blocked,error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"), who(chat_id), kind, a.question, a.text, json.dumps(a.calls),
                 json.dumps([asdict(r) for r in a.results], default=_plain), a.provider, a.tokens, a.seconds, a.guard, json.dumps(a.blocked), a.error))
            self.con.commit()
            return cur.lastrowid

    def history(self, chat_id, n=5):
        with _lock:
            rows = self.con.execute("SELECT question,text,calls FROM answers WHERE chat=? AND forgotten=0 AND guard!='failed' ORDER BY id DESC LIMIT ?",
                                    (who(chat_id), n)).fetchall()
        return [dict(question=q, text=t, calls=json.loads(c)) for q, t, c in reversed(rows)]

    def get(self, chat_id, answer_id=None):
        """One saved answer, only for the chat that asked it. Without an id: the latest one with results."""
        sql = "SELECT question,text,results,at FROM answers WHERE chat=? AND " + ("id=?" if answer_id else "results!='[]' AND forgotten=0 ORDER BY id DESC LIMIT 1")
        with _lock:
            row = self.con.execute(sql, (who(chat_id), answer_id) if answer_id else (who(chat_id),)).fetchone()
        if not row:
            return None
        results = [Result(**{**r, "tables": [Table(**t) for t in r["tables"]], "sources": [Source(**s) for s in r["sources"]]}) for r in json.loads(row[2])]
        return dict(question=row[0], text=row[1], results=results, at=row[3])

    def forget(self, chat_id):
        with _lock:
            self.con.execute("UPDATE answers SET forgotten=1 WHERE chat=?", (who(chat_id),))
            self.con.commit()

    def asked_today(self, chat_id):
        today = datetime.now(timezone.utc).date().isoformat()
        with _lock:
            return self.con.execute("SELECT count(*) FROM answers WHERE chat=? AND at>=?", (who(chat_id), today)).fetchone()[0]

    def stats(self):
        with _lock:
            n, secs, tok, voice = self.con.execute("SELECT count(*), avg(seconds), sum(tokens), sum(kind='voice') FROM answers").fetchone()
            guard = dict(self.con.execute("SELECT guard, count(*) FROM answers GROUP BY 1").fetchall())
            bad = self.con.execute("SELECT at,question,guard,blocked,error FROM answers WHERE guard NOT IN ('ok','fixed') ORDER BY id DESC LIMIT 10").fetchall()
        return dict(answers=n, seconds=round(secs or 0, 1), tokens=tok or 0, voice=voice or 0, guard=guard, problems=bad)


if __name__ == "__main__":
    s = Store().stats()
    print(f"{s['answers']} answers, {s['seconds']}s on average, {s['voice']} by voice, {s['tokens']:,} tokens")
    print("Number guard:", s["guard"])
    for p in s["problems"]:
        print(" ", *p, sep=" | ")
