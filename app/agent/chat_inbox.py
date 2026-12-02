"""Deliver saved owner messages to a running Codex chat at its next tool or Stop hook."""
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def database():
    path = Path(os.environ.get("DAN_CHAT_INBOX_DB") or Path.home() / ".dan" / "chat-inbox.sqlite")
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None)
    try:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("CREATE TABLE IF NOT EXISTS active(room TEXT PRIMARY KEY, run TEXT, owner INTEGER)")
        db.execute("CREATE TABLE IF NOT EXISTS pending(room TEXT, run TEXT, id TEXT, body TEXT, PRIMARY KEY(room,run,id))")
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    finally:
        db.close()


def start(room, run):
    with database() as db:
        db.execute("DELETE FROM pending WHERE room=?", (room,))
        db.execute("INSERT OR REPLACE INTO active VALUES(?,?,?)", (room, run, os.getpid()))


def offer(room, run, message_id, body, begin):
    with database() as db:
        if not db.execute("SELECT 1 FROM active WHERE room=? AND run=? AND owner=?",
                          (room, run, os.getpid())).fetchone():
            return False
        if not begin():
            return None
        db.execute("INSERT OR IGNORE INTO pending VALUES(?,?,?,?)", (room, run, message_id, body))
        return True


def receive(room, run, stopping):
    with database() as db:
        rows = db.execute("SELECT body FROM pending WHERE room=? AND run=? ORDER BY rowid", (room, run)).fetchall()
        if rows:
            db.execute("DELETE FROM pending WHERE room=? AND run=?", (room, run))
            return "作業中に本人がこの部屋に追加した発言（到着順）\n" + json.dumps([row[0] for row in rows], ensure_ascii=False)
        if stopping:
            db.execute("DELETE FROM active WHERE room=? AND run=?", (room, run))
    return ""


def finish(room, run):
    with database() as db:
        db.execute("DELETE FROM active WHERE room=? AND run=?", (room, run))
        db.execute("DELETE FROM pending WHERE room=? AND run=?", (room, run))
