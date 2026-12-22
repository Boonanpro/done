"""One ordinary chat notification for a time-sensitive request, across rooms.

A notification acknowledgement is not payment approval. Never use it to
release a transfer claim. Legacy 'open' records may still need closing.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
import unicodedata
import uuid

from app.services.file_lock import lock

logger = logging.getLogger(__name__)
ROOT = Path(os.environ.get('DAN_SUMMON_ROOT') or Path.home()/'.dan'/'summons')
DEFAULT_MINUTES, MAX_MINUTES = 5, 15
PENDING = ('open', 'notified')

TOOL = {
    'name': 'summon',
    'description': (
        '振込やログインの承認など、本人の操作に期限があるとき、チャットを開く通常通知を一度だけ出す。'
        '電話や繰り返しの呼び出しはしない。承認番号はチャットに書く。'
        'status は全部屋の通知状況。通知の確認や期限切れは振込結果を示さない。'
    ),
    'input_schema': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['call', 'resolve', 'status'], 'description': 'call=通常通知（既定）/ resolve=終了 / status=状況'},
        'reason': {'type': 'string', 'description': '本人に何をしてほしいか'},
        'deadline_minutes': {'type': 'integer', 'minimum': 1, 'maximum': MAX_MINUTES, 'description': '有効時間（既定5分）'},
        'id': {'type': 'string', 'description': '終了する通知（省略時はこの部屋の分）'},
    }, 'additionalProperties': False},
}


@contextmanager
def _exclusive():
    # Only serialize local read/modify/write, never a project lookup or delivery.
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / '.guard').open('a+b') as f:
        if not f.tell():
            f.write(b'0')
            f.flush()
        until = time.monotonic() + 5
        while True:
            try:
                f.seek(0)
                lock(f.fileno(), True)
                break
            except OSError:
                if time.monotonic() >= until:
                    raise
                time.sleep(.01)
        try:
            yield
        finally:
            f.seek(0)
            lock(f.fileno(), False)


def _path(summon_id):
    return ROOT/(str(uuid.UUID(summon_id))+'.json')


def read(summon_id):
    try:
        return json.loads(_path(summon_id).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _write(s):
    ROOT.mkdir(parents=True, exist_ok=True)
    path = _path(s['id'])
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(s, ensure_ascii=False), encoding='utf-8')
    os.replace(tmp, path)


def _change(summon_id, fn):
    s = read(summon_id)
    if s is None:
        return None
    fn(s)
    _write(s)
    return s


def _all():
    if not ROOT.exists():
        return []
    out = []
    for p in ROOT.glob('*.json'):
        try:
            out.append(json.loads(p.read_text(encoding='utf-8')))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda s: s.get('created', 0))


def _project_of(room_id):
    try:
        from app.services.supabase_client import get_supabase_client
        rows = get_supabase_client().client.table('projects').select('id,title,metadata,origin_room_id').eq('room_id', room_id).limit(1).execute().data or []
        if not rows:
            return '', ''
        row = rows[0]
        # a hidden room (a dev-lead board discussion) opens its origin room on the phone, like ordinary pushes do
        if (row.get('metadata') or {}).get('hidden') and row.get('origin_room_id'):
            origin = get_supabase_client().client.table('projects').select('id,title').eq('room_id', row['origin_room_id']).limit(1).execute().data or []
            if origin:
                return origin[0]['id'], origin[0].get('title') or ''
        return row['id'], row.get('title') or ''
    except Exception:
        logger.exception('project lookup failed room=%s', room_id)
        return '', ''


def _pending(user_id):
    now = time.time()
    for row in _all():
        if row.get('user_id') != user_id or row.get('state') not in PENDING:
            continue
        if row['deadline'] <= now:
            row.update(state='expired', ended=now)
            _write(row)
        else:
            yield row


def live(user_id):
    with _exclusive():
        return list(_pending(user_id))


def answer_owner(user_id):
    if not user_id:
        return 0
    with _exclusive():
        pending = list(_pending(user_id))
        for row in pending:
            row.update(state='answered', answered_by='message', ended=time.time())
            _write(row)
        return len(pending)


def answer(summon_id, by):
    with _exclusive():
        return _change(summon_id, lambda s: s.update(state='answered', answered_by=by, ended=time.time())
                       if s.get('state') in PENDING else None)


def resolve(user_id, room_id, summon_id=None):
    with _exclusive():
        rows = list(_pending(user_id))
        field, value = ('id', summon_id) if summon_id else ('room_id', room_id)
        matching = [s for s in rows if s[field] == value]
        for row in matching:
            row.update(state='resolved', ended=time.time())
            _write(row)
        return len(matching)


def _topic(reason):
    text = ''.join(unicodedata.normalize('NFKC', reason).split()).replace(',', '')
    if '振込' in text:
        amount = re.search(r'([0-9]+)円|振込金額(?:は|:)?([0-9]+)', text)
        payee = re.match(r'(.+?)への振込', text)
        if amount:
            return ('transfer', payee[1] if payee else '', int(amount[1] or amount[2]))
    return ('text', text)


def _signature(topic):
    return hashlib.sha256(repr(topic).encode()).hexdigest()


def _claim(user_id, room_id, reason, minutes, project):
    topic = _topic(reason)
    signature = _signature(topic)
    with _exclusive():
        now = time.time()
        for old in _all():
            if old.get('user_id') != user_id:
                continue
            # Reading a message or tapping a notification must not enable a
            # second request. Cover the entire approval window even after expiry.
            until = old['deadline']
            if topic[0] == 'transfer':
                until = max(until, old['created'] + 60 * MAX_MINUTES)
            elif old.get('state') == 'resolved':
                continue
            if until <= now:
                continue
            previous = old.get('signature') or _signature(_topic(old.get('reason', '')))
            if previous == signature:
                return None
        project_id, title = project
        row = {'id': str(uuid.uuid4()), 'user_id': user_id, 'room_id': room_id,
               'project_id': project_id, 'title': title, 'signature': signature,
               'created': now, 'deadline': now + minutes*60, 'state': 'notified', 'pushes': []}
        _write(row)
        return row


async def _push(row, reason):
    from app.services.push_service import get_push_service
    url = f"/chat/{row['project_id']}" if row['project_id'] else '/chat'
    # Keep time-sensitive digits out of stale lock-screen notifications.
    body = reason[:180]
    if re.search(r'番号|コード|\d{6}', reason):
        body = '振込の承認内容をチャットで確認してください。' if '振込' in reason else '承認の内容をチャットで確認してください。'
    return await get_push_service().notify_room(
        room_id=f"user:{row['user_id']}", exclude_type='ai', title='ダンからの確認',
        body=body, url=url, data={'summon_id': row['id'], 'room_id': row['room_id']})


def _record(summon_id, result):
    with _exclusive():
        def record(s):
            s['pushes'].append({'at': time.time(), 'ring': False, 'result': result})
            if not result.get('sent') and s['state'] == 'notified':
                s.update(state='unconfirmed', ended=time.time())
        _change(summon_id, record)


async def tool(params, user_id, room_id):
    params = params or {}
    action = params.get('action') or 'call'
    if not user_id or not room_id:
        return {'success': False, 'error': '本人と部屋を特定できません。'}
    if action == 'status':
        rows = await asyncio.to_thread(live, user_id)
        return {'success': True, 'output': json.dumps([{k: s.get(k) for k in ('id', 'room_id', 'state', 'created', 'deadline')}
                                                        for s in rows], ensure_ascii=False)}
    if action == 'resolve':
        n = await asyncio.to_thread(resolve, user_id, room_id, params.get('id'))
        return {'success': True, 'output': f'{n}件の通知を終了しました。'}
    reason = str(params.get('reason') or '').strip()[:400]
    if action != 'call' or not reason:
        return {'success': False, 'error': '通知の内容が必要です。'}
    minutes = max(1, min(MAX_MINUTES, int(params.get('deadline_minutes') or DEFAULT_MINUTES)))
    project = await asyncio.to_thread(_project_of, room_id)
    row = await asyncio.to_thread(_claim, user_id, room_id, reason, minutes, project)
    if not row:
        return {'success': True, 'duplicate': True, 'output': '同じ確認のため通知を省きました。再発行や再送はしていません。'}
    try:
        result = await _push(row, reason)
    except Exception as exc:
        result = {'error': type(exc).__name__}
    await asyncio.to_thread(_record, row['id'], result)
    if not result.get('sent'):
        return {'success': False, 'error': '通常通知の送信を確認できません。チャットで伝えてください。'}
    return {'success': True, 'output': f"通常通知を送りました（id={row['id']}）。"}
