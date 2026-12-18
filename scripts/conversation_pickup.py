"""Process new conversations and messages without interrupting their recorders."""
import argparse
import asyncio
import fcntl
import json
import logging
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services import conversation_pickup as pickup, inbox, pickup_sources as sources
from app.services import lifelog_archive, user_prefs
from app.services.owner import resolve_owner_user_id

log = logging.getLogger('conversation-pickup')
STATE = Path.home()/'.dan'/'conversation-pickup'
LABEL = 'com.dan.conversation-pickup'


async def periodic(fn, delay):
    failures = 0
    while True:
        try:
            result = fn()
            if asyncio.iscoroutine(result):
                await result
            failures = 0
        except Exception as exc:
            failures += 1
            if failures == 1 or failures % 10 == 0:
                log.warning('%s failed: %s', fn.__name__, type(exc).__name__)
        await asyncio.sleep(min(600, max(delay, 5) * 2 ** min(failures, 6)) if failures else delay)


async def announce(user, key):
    from app.services.chat_service import get_chat_service
    from app.services.push_service import get_push_service
    from app.services import work_continuity
    row = work_continuity.get(key)
    message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'dan:pickup:' + key))
    room, text = row['room_id'], row['goal']
    msg = await get_chat_service().send_message(room, user, text, sender_type='ai', message_id=message_id)
    if not msg.get('_existed'):
        await get_push_service().notify_room(room_id=f'user:{user}', exclude_type='ai', title='ダン',
                                             body=text[:100], url='/chat/' + room)


async def process(q, user, home, room_cache):
    event = q.db.execute("SELECT * FROM event WHERE done=0 AND id NOT LIKE '会話 %' AND due<=? ORDER BY rowid LIMIT 1",
                         (time.time(),)).fetchone()
    if not event:
        return
    try:
        if time.monotonic() > room_cache['until']:
            rooms = await asyncio.to_thread(inbox._recent_rooms, user)
            if not any(r['room_id'] == home for r in rooms):
                raise ValueError('unverified home room')
            room_cache.update(rooms=rooms, until=time.monotonic() + 600)
        rooms, known = room_cache['rooms'], pickup.known_work(user)
        meeting = event['id'].startswith('打ち合わせ ')
        if event['plan'] is None:
            preferences = None
            if not meeting:
                preferences = [row['text'] for row in user_prefs.items(user, ('連絡', '全般'))]
            items = await asyncio.to_thread(pickup.classify, event['id'] + '\n' + event['body'], rooms, known,
                                            notification_preferences=preferences, meeting=meeting)
            with q.db:
                saved = q.db.execute('UPDATE event SET plan=? WHERE id=? AND body=?',
                                     (json.dumps(items), event['id'], event['body']))
                if not saved.rowcount:
                    return  # a delayed transcript arrived while the model was reading
        else:
            items = json.loads(event['plan'])
        if meeting:
            pickup.file_meeting(items, event, user, home, rooms, known)
        elif event['id'].startswith('個人LINE ') and event['body'].startswith('1対1のトーク / '):
            pickup.review_direct_line(items, event, user, home, rooms, known)
        else:
            results = pickup.file_items(items, event['id'], user, home, rooms, known)
            for disposition, key in results:
                if disposition == 'queued':
                    await announce(user, key)
        with q.db:
            q.db.execute('UPDATE event SET done=1 WHERE id=?', (event['id'],))
    except Exception:
        with q.db:
            q.db.execute('UPDATE event SET due=?,attempt=attempt+1 WHERE id=?',
                         (time.time() + min(1800, 30 * 2 ** min(event['attempt'], 6)), event['id']))
        raise


async def read_official(q, user, wake):
    while True:
        wake.clear()
        await sources.official(q, user)
        try:
            await asyncio.wait_for(wake.wait(), 30)
        except asyncio.TimeoutError:
            pass


async def run(home, sources_allowed):
    user = resolve_owner_user_id()
    if not user or not any(r['room_id'] == home for r in inbox._recent_rooms(user)):
        raise ValueError('home room does not belong to owner')
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = STATE/'home.json'
    temp = target.with_suffix('.tmp')
    temp.write_text(json.dumps({'user_id': user, 'room_id': home}))
    temp.replace(target)
    q = sources.Queue(STATE/'events.sqlite')
    with (STATE/'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            await sources.customer_routes(q, user)
        except Exception as exc:
            log.warning('customer routes unavailable: %s', type(exc).__name__)
        cache = {'until': 0}
        wake = asyncio.Event()
        await asyncio.gather(periodic(lambda: sources.audio(q, time.time(), {user[:8], *sources_allowed}), 10),
                             periodic(lambda: sources.personal(q), 1),
                             periodic(lambda: asyncio.to_thread(lifelog_archive.when_low), 21600),
                             periodic(lambda: sources.local_official(q), 2),
                             periodic(lambda: read_official(q, user, wake), 10),
                             periodic(lambda: sources.official_events(user, wake), 60),
                             periodic(lambda: sources.chatwork(q, user), 1),
                             periodic(lambda: sources.customer_routes(q, user), 600),
                             periodic(lambda: process(q, user, home, cache), 1))


def install(home, sources_allowed):
    path = Path.home()/'Library'/'LaunchAgents'/f'{LABEL}.plist'
    config = {'Label': LABEL, 'ProgramArguments': [sys.executable, str(Path(__file__).resolve()), '--home', home,
                                                          *[s for a in sources_allowed for s in ('--audio-source', a)]],
              'WorkingDirectory': str(ROOT), 'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 30,
              'StandardOutPath': str(STATE/'service.log'), 'StandardErrorPath': str(STATE/'service.log'),
              'EnvironmentVariables': {'PATH': os.pathsep.join(['/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin'])}}
    if path.exists() and plistlib.loads(path.read_bytes()) != config:
        raise RuntimeError('existing service has a different configuration')
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.exists():
        path.write_bytes(plistlib.dumps(config))
    domain = f'gui/{os.getuid()}'
    if subprocess.run(['launchctl', 'print', f'{domain}/{LABEL}'], capture_output=True).returncode:
        subprocess.run(['launchctl', 'bootstrap', domain, str(path)], check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--install', action='store_true')
    parser.add_argument('--home', required=True)
    parser.add_argument('--audio-source', action='append', default=[])
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    if args.install:
        install(args.home, args.audio_source)
    else:
        asyncio.run(run(args.home, args.audio_source))
