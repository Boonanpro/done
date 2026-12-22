"""Read new entries from the owner's already connected sources. Cursors share a transaction with their events."""
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from app.services import chatwork_read, contact_read, conversation_pickup as pickup, lifelog, line_notices, pickup_recordings


class Queue:
    def __init__(self, path):
        path.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
        self.db = sqlite3.connect(path)
        path.chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS event(id TEXT PRIMARY KEY, body TEXT, plan TEXT,
                done INTEGER DEFAULT 0, due REAL DEFAULT 0, attempt INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS pending_event ON event(done,due);
            CREATE TABLE IF NOT EXISTS direct_notice(id TEXT PRIMARY KEY, peer TEXT, event_id TEXT);
            CREATE INDEX IF NOT EXISTS direct_peer ON direct_notice(peer,event_id);
            CREATE TABLE IF NOT EXISTS recording(clip TEXT PRIMARY KEY, at REAL, ends REAL,
                words TEXT, original TEXT, session TEXT);
            CREATE INDEX IF NOT EXISTS recording_session ON recording(session,at);
            CREATE INDEX IF NOT EXISTS recording_time ON recording(at);
            CREATE TABLE IF NOT EXISTS cursor(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        if self.value('start') is None:
            with self.db:
                self.put('start', time.time())

    def value(self, key):
        row = self.db.execute('SELECT value FROM cursor WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO cursor VALUES (?,?)', (key, json.dumps(value)))

    def add(self, key, body):
        self.db.execute('INSERT OR IGNORE INTO event(id,body) VALUES (?,?)', (key, body))


def _chatwork_body(room, rows, i, me):
    """One message with who wrote it to whom, and the few before it (12/22 「中村ひろき / 本人」 was read as 中村さん本人)."""
    name = room['name']
    direct = room.get('type') == 'direct'

    def who(row):
        return 'みきさん' if row['account']['account_id'] == me else row['account']['name'] + 'さん'

    def says(row):
        if not direct:
            return who(row)
        return who(row) + ' → ' + (name + 'さん' if row['account']['account_id'] == me else 'みきさん')

    before = [f"{chatwork_read.when(r['send_time'])} {says(r)}: {chatwork_read.plain(r['body'])}" for r in rows[max(0, i - 6):i]]
    row = rows[i]
    if row['account']['account_id'] != me:
        head = f"{who(row)}が{'みきさんに' if direct else 'グループで'}送った文"
    elif direct:
        head = f'みきさんが{name}さんに送った文（{name}さんの発言ではない）'
    else:
        head = 'みきさんが書いた文'
    return '\n'.join([f"Chatwork「{name}」", *(['［これまでのやり取り］', *before] if before else []),
                      pickup.NEW_MARK, head, chatwork_read.plain(row['body'], limit=None)])


def audio(q, now, sources_allowed):
    pickup_recordings.collect(q, now, sources_allowed)


def _direct_notice(q, key, peer, text):
    # Notification timestamps can refer to a device sync, even for yesterday's
    # messages. Group a short burst by peer, keeping every ID for cursor replay.
    if q.db.execute('SELECT 1 FROM event WHERE id=? UNION ALL SELECT 1 FROM direct_notice WHERE id=?',
                    (key, key)).fetchone():
        return
    now = time.time()
    current = q.db.execute("""SELECT e.id FROM direct_notice n JOIN event e ON e.id=n.event_id
        WHERE n.peer=? AND e.done=0 AND e.plan IS NULL AND e.attempt=0 AND e.due>?
        AND length(e.body)<16000 LIMIT 1""", (peer, now)).fetchone()
    if current:
        event_id = current[0]
        q.db.execute('UPDATE event SET body=body || ? WHERE id=?', ('\n' + key + '\n' + text, event_id))
    else:
        event_id = key
        q.db.execute('INSERT INTO event(id,body,due) VALUES (?,?,?)',
                     (key, '1対1のトーク / ' + peer + '\n' + text, now + 5))
    q.db.execute('INSERT INTO direct_notice VALUES (?,?,?)', (key, peer, event_id))


def personal(q):
    for path in sorted(line_notices.ROOT.glob('????-??.jsonl')):
        offset = q.value('line:' + path.name) or 0
        if path.stat().st_size == offset:
            continue
        with q.db, path.open('rb') as f:
            f.seek(offset)
            while line := f.readline():
                if not line.endswith(b'\n'):
                    break
                row = json.loads(line)
                if row['at'] >= q.value('start') and row['talk'] not in (q.value('crm:line_group') or []):
                    # 12/9 グループの中で他のメンバーが運営に頼んだ投稿を本人あてと取り違えた。グループかどうかを読む側に渡す。
                    key = '個人LINE ' + str(row['id'])
                    if row.get('group'):
                        q.add(key, f"グループトーク「{row['talk']}」 / {row['sender']}\n{row['text']}")
                    else:
                        _direct_notice(q, key, row['talk'], row['text'])
                q.put('line:' + path.name, f.tell())


async def official(q, user):
    after = q.value('official-id')
    since = datetime.fromtimestamp(q.value('start'), lifelog.JST).astimezone(
        timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')
    if after is None:
        previous = await contact_read._d1(user, "SELECT COALESCE(MAX(id),0) AS last_id FROM events WHERE created_at<?", [since])
        after = previous[0]['last_id']
        with q.db:
            q.put('official-id', after)
    rows = await contact_read._d1(user, """SELECT e.id,e.channel_key,e.payload,f.display_name FROM events e
        LEFT JOIN friends f ON f.channel_key=e.channel_key AND f.line_user_id=e.line_user_id
        WHERE e.id>? AND e.created_at>=? AND e.type='message' AND e.channel_key!='fukurou' ORDER BY e.id LIMIT 100""", [after, since])
    with q.db:
        for row in rows:
            msg = json.loads(row['payload'])['message']
            channel = contact_read.CHANNELS.get(row['channel_key'], row['channel_key'])
            q.add(f"公式LINE {row['channel_key']} {msg['id']}",
                  f"{channel} / {row['display_name'] or '登録者'}\n{contact_read._what(msg)}")
            q.put('official-id', row['id'])


def local_official(q):
    path = contact_read.PORNANTI_DB
    if not path.exists():
        return
    with sqlite3.connect(f'file:{path}?mode=ro', uri=True) as db:
        rows = db.execute("""SELECT rowid,id,body FROM line_events WHERE rowid>? AND at>=?
            AND type='message' ORDER BY rowid LIMIT 100""", (q.value('local-line') or 0, q.value('start'))).fetchall()
    with q.db:
        for pos, mid, body in rows:
            msg = json.loads(body)['message']
            q.add('公式LINE ポルノアンチ ' + str(mid), 'ポルノアンチの公式LINE\n' + contact_read._what(msg))
            q.put('local-line', pos)


async def chatwork(q, user):
    signals = {r['key'][10:]: json.loads(r['value']) for r in q.db.execute(
        "SELECT key,value FROM cursor WHERE key LIKE 'cw-signal:%'")}
    if not signals and time.monotonic() < (getattr(q, 'next_chatwork', 0)):
        return
    rooms = await chatwork_read._get(user, '/rooms', fresh=bool(signals))
    q.next_chatwork = time.monotonic() + 21
    for room in rooms:
        rid, updated = str(room['room_id']), room.get('last_update_time') or 0
        if rid not in signals and (updated < q.value('start') or q.value('cw:' + rid) == updated):
            continue
        me = await chatwork_read._get(user, '/me')
        rows = await chatwork_read._get(user, f'/rooms/{rid}/messages', {'force': 1}, fresh=rid in signals)
        with q.db:
            for i, row in enumerate(rows):
                if row['send_time'] < q.value('start'):
                    continue
                sender = row['account']
                if rid in (q.value('crm:chatwork') or []) and sender['account_id'] != me['account_id']:
                    continue  # the existing customer inbox already wakes the project room
                q.add(f"Chatwork {rid} {row['message_id']}", _chatwork_body(room, rows, i, me['account_id']))
            q.put('cw:' + rid, updated)
            if rid in signals:
                q.db.execute('DELETE FROM cursor WHERE key=? AND value=?',
                             ('cw-signal:' + rid, json.dumps(signals[rid])))


async def official_events(user, wake):
    """A completed POST at our existing LINE worker wakes the D1 reader. Never log request bodies or headers."""
    import asyncio
    import os
    import shutil
    import tempfile
    from app.services.credentials_service import get_credentials_service
    command = shutil.which('wrangler')
    if command:
        args = [command]
    else:
        installed = sorted((Path.home()/'.npm'/'_npx').glob('*/node_modules/wrangler/bin/wrangler.js'))
        if not installed:
            raise RuntimeError('wrangler unavailable')
        args = ['node', str(installed[0])]
    credential = await get_credentials_service().get_credential(user, contact_read.D1_CREDENTIAL)
    env = {**os.environ, 'CLOUDFLARE_API_TOKEN': credential['password'],
           'CLOUDFLARE_ACCOUNT_ID': contact_read.D1.split('/accounts/')[1].split('/')[0],
           'WRANGLER_SEND_METRICS': 'false'}
    with tempfile.TemporaryDirectory() as directory:
        proc = await asyncio.create_subprocess_exec(*args, 'tail', 'itsuki-line', '--format', 'json', '--method', 'POST',
                                                    cwd=directory, env=env, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
        try:
            # Wrangler prints one indented JSON object per completed invocation. A leading brace is enough.
            while line := await proc.stdout.readline():
                if line.startswith(b'{'):
                    wake.set()
            raise RuntimeError('LINE event connection closed')
        finally:
            if proc.returncode is None:
                proc.terminate()
            await proc.wait()


async def customer_routes(q, user):
    rows = await contact_read._d1(user, "SELECT channel,address FROM fukurou_routes WHERE channel IN ('chatwork','line_group')")
    with q.db:
        for kind in ('chatwork', 'line_group'):
            q.put('crm:' + kind, [str(r['address']) for r in rows if r['channel'] == kind])
