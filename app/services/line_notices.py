"""The owner's personal LINE, read from the notifications on the Galaxy that is cabled to this Mac (read only, 2026-11-13).

Why: the owner said 「APIで早く正確になるものは積極的に取り入れて良い」「正確なまま早くする」. A personal LINE account has no
API to read it, and opening LINE on the phone with taps takes half a minute and more. The Galaxy S24 (LINE as a sub device
of the owner's own account) receives every message as a notification, and Android hands the notification's content to
`adb shell dumpsys notification --noredact` in about 0.3 s: the talk's name, the sender, each message's text and time.

What a notification cannot give: messages already read (LINE takes the notification away), photos and stickers (only
「写真を送信しました」 and the like), and the owner's own replies. So a small recorder (`python -m app.services.line_notices`,
launchd com.dan.line-notices) reads the notifications every 30 s and keeps each message once in
~/.dan/line-notices/<YYYY-MM>.jsonl; what came in while the recorder ran stays answerable after it was read.

Notification reads never operate the screen. A separate worker checks reply watches and can refresh the idle
development Galaxy for a watched chat (line_reply_screen). Sending stays with the outbound card.
"""
import json
import os
import re
import shutil
import subprocess
import time
import threading
import hashlib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PACKAGE = 'jp.naver.line.android'
SERIAL = os.environ.get('DAN_LINE_PHONE_SERIAL', 'RFCXB0MSSTD')   # the development Galaxy S24 (phone-operation skill)
ROOT = Path.home()/'.dan'/'line-notices'
INTERVAL_S = 30
JST = ZoneInfo('Asia/Tokyo')
ADB = os.environ.get('DAN_ADB') or shutil.which('adb') or '/opt/homebrew/bin/adb'
_RECORD = re.compile(r'^\s{4}NotificationRecord\(', re.M)
_MESSAGE = re.compile(r'\[\d+\] Bundle\[\{extras=Bundle\[\{MESSAGE_ID=(\d+)\}\], sender_person=\S+, sender=(.*?), text=(.*?), time=(\d{12,14})\}\]', re.S)


class Unavailable(Exception):
    """The phone is not connected or did not answer."""


def _dump(serial=SERIAL, timeout=10):
    try:
        out = subprocess.run([ADB, '-s', serial, 'shell', 'dumpsys', 'notification', '--noredact'],
                             capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unavailable(f'Galaxy に届かなかった（{type(exc).__name__}）')
    text = out.stdout.decode('utf-8', 'replace')
    if out.returncode != 0 or 'NotificationRecord' not in text:
        raise Unavailable('Galaxy がつながっていない（' + (out.stderr.decode('utf-8', 'replace').strip()[:120] or '応答なし') + '）')
    return text


def _extras(block):
    """The plain extras of one notification (title, text, conversationTitle...). A value may run over several lines."""
    start = block.find('extras={')
    if start < 0:
        return {}
    body = block[start:block.find('\n      stats=', start) if '\n      stats=' in block[start:] else len(block)]
    found = {}
    lines = body.split('\n')
    key, value = None, []
    for line in lines[1:]:
        m = re.match(r'^\s{16}([A-Za-z0-9_.]+)=(\w+(?:\[\])?) ?(.*)$', line)
        if m:
            if key: found[key] = '\n'.join(value)
            key, kind, rest = m.group(1), m.group(2), m.group(3)
            if kind in ('String', 'Boolean', 'Integer') and rest.startswith('('):
                value = [rest[1:]]
            else:
                key, value = None, []
        elif key:
            value.append(line)
    if key: found[key] = '\n'.join(value)
    return {k: v[:-1] if v.endswith(')') else v for k, v in found.items()}


def parse(dump):
    """Every LINE message the notifications hold now: [{id, talk, sender, text, at (epoch s), group}]."""
    out = {}
    starts = [m.start() for m in _RECORD.finditer(dump)] + [len(dump)]
    for a, b in zip(starts, starts[1:]):
        block = dump[a:b]
        if f'pkg={PACKAGE} ' not in block[:300]:
            continue
        extras = _extras(block)
        talk = extras.get('android.conversationTitle') or extras.get('android.subText') or ''
        group = extras.get('android.isGroupConversation') == 'true' or bool(talk)
        messages = list(_MESSAGE.finditer(block))
        for m in messages:
            mid, sender, text, stamp = m.group(1), m.group(2).strip(), m.group(3).strip(), int(m.group(4))
            out[mid] = {'id': mid, 'talk': talk or sender, 'sender': sender, 'text': text, 'at': stamp / 1000, 'group': group}
        if not messages and extras.get('android.text') and 'GROUP_SUMMARY' not in block[:600]:
            title = extras.get('android.title') or ''
            if title == 'LINE':   # 「〇〇が友だちになりました」 and LINE's own notices
                continue
            stamp = re.search(r'when=(\d{12,14})', block)
            if not stamp:
                continue  # A fresh poll time must never turn an old, undated notice into a new reply.
            mid = extras.get('line.message.id') or f"n{stamp.group(1)}{hashlib.sha256(title.encode()).hexdigest()[:10]}"
            out[mid] = {'id': mid, 'talk': talk or title, 'sender': title.split(': ')[-1], 'text': extras.get('android.text', ''),
                        'at': int(stamp.group(1)) / 1000, 'group': group}
    return sorted(out.values(), key=lambda r: r['at'])


def now(serial=SERIAL):
    return parse(_dump(serial))


# ---- the recorder ------------------------------------------------------------------------------------------------------

def _file(moment):
    return ROOT/f"{datetime.fromtimestamp(moment, JST):%Y-%m}.jsonl"


def recorded(days=7):
    since = time.time() - days * 86400
    rows = []
    # Longer waits may span intermediate months. Chat times are kept separately from
    # notifications so a later screen check never replays a message into pickup_sources.
    months = (p for p in ROOT.glob('????-??.jsonl') if _file(since).name <= p.name <= _file(time.time()).name)
    for path in [*sorted(months), ROOT / 'chat.jsonl']:
        if not path.exists():
            continue
        for line in path.read_text(encoding='utf-8').splitlines():
            try: row = json.loads(line)
            except ValueError: continue
            if row.get('at', 0) >= since:
                rows.append(row)
    return rows


def record_once(known):
    """Adds the messages not kept yet; returns how many."""
    added = 0
    for row in now():
        if row['id'] in known:
            continue
        path = _file(row['at'])
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.open('a', encoding='utf-8') as f:
            f.write(json.dumps({**row, 'seen_at': time.time()}, ensure_ascii=False) + '\n')
        known.add(row['id'])
        added += 1
    return added


def notice_events(wake):
    # The tag carries package metadata. Only LINE wakes the existing reader.
    while True:
        try:
            with subprocess.Popen([ADB, '-s', SERIAL, 'logcat', '-b', 'events', '-T', '1',
                                   '-s', 'notification_enqueue'], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as proc:
                for line in proc.stdout:
                    if PACKAGE.encode() in line:
                        wake.set()
        except OSError:
            pass
        time.sleep(30)


def _epoch(value):
    # Postgres omits trailing fractional zeros, Python 3.10 needs three or six digits.
    value = re.sub(r'\.(\d+)', lambda m: '.' + m[1].ljust(6, '0')[:6], value)
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


def check_replies(owner, probe=None):
    """Promote a pending watch in place. Re-scanning after a crash/offline period is safe."""
    from app.services import followups
    db = followups._sb()
    pending = db.table(followups.TABLE).select('*').eq('user_id', owner).eq('status', 'pending').execute().data
    now_s = time.time()
    watches = []
    for raw in pending or ():
        watch = followups.decode_watch_row(raw)
        spec = watch['spec']
        if watch['kind'] != 'reply' or (spec.get('channel') or 'any') not in ('any', 'line'):
            continue
        try:
            start, end = _epoch(watch['created_at']), _epoch(spec.get('until') or watch['fire_at'])
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        name = (spec.get('from') or '').strip()
        if name and start <= now_s <= end:
            watches.append((watch, name, start, end))
    if not watches:
        return 0
    rows = recorded(days=max(7, 1 + int((now_s - min(w[2] for w in watches)) / 86400)))

    # On resume LINE can stamp hours of history across many different talks
    # with the same notification time. Wait for evidence from the chat in that case.
    def matches(name, start, end):
        cutoff = min(end, time.time())
        for r in rows:
            if r.get('group') or r.get('sender') != name or r.get('talk') != name:
                continue
            if not start < r['at'] <= cutoff:
                continue
            if r.get('clock') != 'chat':
                talks = {n['talk'] for n in rows if n.get('clock') != 'chat' and abs(n['at'] - r['at']) <= 4}
                if len(talks) >= 3:
                    continue
            yield r

    if probe:
        people = {r['sender'] for r in rows if not r.get('group')}
        names = {name for watch, name, start, end in watches
                 if (watch['spec'].get('channel') == 'line' or name in people
                     or ('個人LINE' in watch['plain_note'] and '（' not in name))
                 and not any(matches(name, start, end))}
        if names:
            try:
                rows.extend(probe(names))
            except Exception as exc:
                print(f'{datetime.now(JST):%m-%d %H:%M:%S} LINE screen: {type(exc).__name__}', flush=True)
    count = 0
    for watch, name, start, end in watches:
        hits = list(matches(name, start, end))
        if not hits:
            continue
        hit = max(hits, key=lambda r: (r.get('clock') == 'chat', r['at']))
        clock = 'トーク時刻' if hit.get('clock') == 'chat' else '通知時刻'
        # Keep outside text out of the scheduled instruction. The original room can read the thread.
        note = (f"個人LINE「{name}」の新着（{clock} {datetime.fromtimestamp(hit['at'], JST):%m/%d %H:%M}）。"
                + watch['plain_note'])
        current = datetime.fromtimestamp(time.time(), JST).isoformat()
        change = {'note': followups.encode_watch_note('at', note, {'line_reply_id': hit['id']}),
                  'fire_at': current, 'updated_at': current, 'claim_source': 'direct'}
        # One conditional write, no gap between ending the wait and starting the work.
        result = (db.table(followups.TABLE).update(change).eq('id', watch['id']).eq('user_id', owner)
                  .eq('status', 'pending').eq('updated_at', watch['updated_at']).execute())
        count += bool(result.data)
    return count


def reply_loop(changed):
    """Keep phone and database delays out of the notification collector."""
    from app.services.owner import resolve_owner_user_id
    from app.services.line_reply_screen import probe
    next_probe = 0
    while True:
        changed.clear()
        try:
            owner = resolve_owner_user_id()
            if owner:
                due = time.monotonic() >= next_probe
                n = check_replies(owner, probe if due else None)
                if due:
                    next_probe = time.monotonic() + 120
                if n:
                    print(f'{datetime.now(JST):%m-%d %H:%M:%S} reply +{n}', flush=True)
        except Exception as exc:
            print(f'{datetime.now(JST):%m-%d %H:%M:%S} reply: {type(exc).__name__}', flush=True)
        if changed.wait(60):
            # Allow a burst of notifications on resume to reach the journal together.
            time.sleep(5)


def main():
    wake = threading.Event()
    changed = threading.Event()
    threading.Thread(target=reply_loop, args=(changed,), daemon=True).start()
    threading.Thread(target=notice_events, args=(wake,), daemon=True).start()
    known = {r['id'] for r in recorded(days=40)}
    failing = 0
    while True:
        try:
            added = record_once(known)
            if added:
                changed.set()
                print(f'{datetime.now(JST):%m-%d %H:%M:%S} +{added}', flush=True)
            failing = 0
        except Unavailable as exc:
            failing += 1
            if failing in (1, 20) or failing % 120 == 0:
                print(f'{datetime.now(JST):%m-%d %H:%M:%S} {exc}', flush=True)
        except Exception as exc:   # one bad dump must not stop the recorder
            print(f'{datetime.now(JST):%m-%d %H:%M:%S} {type(exc).__name__}: {exc}', flush=True)
        wake.wait(3 if failing == 1 else INTERVAL_S)
        wake.clear()


if __name__ == '__main__':
    main()
