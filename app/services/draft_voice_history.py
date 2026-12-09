"""Owner-only transcript and work history, kept across releases and reconnects."""
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path


@contextmanager
def database():
    root = Path(os.environ.get('DAN_DRAFT_HISTORY_DIR') or Path.home()/'.dan/workspace/data/draft-voice')
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    file = root/'history.sqlite3'
    file.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(file, timeout=8)) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS entry (
            owner TEXT, proposal TEXT, provider TEXT, session TEXT, event TEXT, kind TEXT, at REAL,
            version INTEGER, content TEXT, PRIMARY KEY(owner,session,event,kind))''')
        db.execute('CREATE INDEX IF NOT EXISTS recent ON entry(owner,proposal,provider,at)')
        yield db


def save(user, proposal, provider, session, event, kind, content, version=1, *, at=None):
    with database() as db:
        db.execute('''INSERT INTO entry VALUES (?,?,?,?,?,?,?,?,?)
          ON CONFLICT(owner,session,event,kind) DO UPDATE SET content=excluded.content,version=excluded.version
          WHERE entry.version < excluded.version''',
          (user, str(proposal or ''), provider, str(session), str(event), kind, at if at is not None else time.time(),
           version, json.dumps(content, ensure_ascii=False)))


def recent(user, proposal, provider, room=None):
    with database() as db:
        rows = db.execute('''SELECT session,kind,at,content FROM entry WHERE owner=? AND
          ((? IS NULL AND session IN (SELECT session FROM entry WHERE owner=? AND proposal=?)) OR (? IS NOT NULL AND session IN
            (SELECT session FROM entry WHERE owner=? AND json_extract(content, '$.room')=?)))
          AND (? IS NULL OR provider=?) ORDER BY at DESC LIMIT 120''',
          (user, str(room) if room else None, user, str(proposal or ''), str(room) if room else None, user, str(room or ''), provider, provider)).fetchall()
    return [dict(session=s, kind=k, at=t, **json.loads(c)) for s,k,t,c in reversed(rows)]

def search(user, query, session, limit):
    with database() as db:
        rows = db.execute("""SELECT session,proposal,provider,at,kind,content FROM entry WHERE owner=?
          AND (?='' OR session=?) AND instr(lower(content), lower(?))>0 ORDER BY at DESC LIMIT ?""",
          (user, session, session, query, limit)).fetchall()
    from datetime import datetime, timezone
    return [dict(session=s, proposal=p, provider=v, at=datetime.fromtimestamp(t, timezone.utc).isoformat(),
                 kind=k, **json.loads(c)) for s,p,v,t,k,c in rows]
