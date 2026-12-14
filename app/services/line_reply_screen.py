"""Recover replies if LINE only syncs on resume, or suppresses a notice for the open chat.

Only the dedicated, idle Galaxy. Never navigate into conversations, tap messages,
scroll, type, or leave a sleeping phone awake. Consume structured phone parts,
not text that a message author could format as an extra row.
"""
import hashlib
import json
import re
import time
from datetime import datetime

from app.services import line_notices as ln

_TIME = re.compile(r'(午前|午後)(\d{1,2}):(\d{2})')
_DEVICE = 'RFCXB0MSSTD'
_previous = {}
_unlock_failed = False


def _minute(label, today):
    m = _TIME.fullmatch(label)
    if not m or int(m[2]) > 12 or int(m[3]) > 59:
        return None
    return today.replace(hour=int(m[2]) % 12 + (12 if m[1] == '午後' else 0),
                         minute=int(m[3]), second=0, microsecond=0)


def _row(name, when, text):
    key = json.dumps([name, when.isoformat(), text], ensure_ascii=False).encode()
    return dict(id='chat-' + hashlib.sha256(key).hexdigest()[:24], sender=name, talk=name,
                text=text, at=when.timestamp(), group=False, clock='chat')


def _blocks(parts, marker):
    start = None
    for i, p in enumerate(parts):
        if p == ('ボタン', marker):
            if start is not None:
                yield parts[start:i]
            start = i + 1
    if start is not None:
        yield parts[start:]


def parse_screen(parts, names, now):
    """S24 LINE Japanese UI. Day separators precede rows. A floating date can also end the view."""
    today = datetime.fromtimestamp(now, ln.JST)
    labels = [p[1] for p in parts]
    result = []
    if ('ボタン', 'header') in parts and 'トーク' in labels[:6]:
        for block in _blocks(parts, 'root'):
            if len(block) < 5 or block[0] != ('ボタン', 'thumbnail'):
                continue
            name = block[1][1]
            if name not in names:
                continue
            # A preview without an unread badge can be our own outgoing text.
            rest = [v for k, v in block[2:] if k == '文字']
            if len(rest) != 3 or not re.fullmatch(r'[1-9]\d*\+?', rest[-1]):
                continue
            stamp = _minute(rest[0], today) or _minute(rest[1], today)
            if stamp and stamp <= today:
                result.append(_row(name, stamp, rest[1] if _minute(rest[0], today) else rest[0]))
        return result

    if ('ボタン', 'main_view_group') not in parts or 'chat_ui_row_clicktarget' not in labels:
        return []
    title = parts.index(('ボタン', 'main_view_group')) + 1
    if title >= len(parts) or labels[title] not in names:
        return []
    name = labels[title]
    rows = list(_blocks(parts, 'chat_ui_row_clicktarget'))
    markers = [i for i, b in enumerate(rows) if ('文字', '今日') in b]
    # Only the last message when an undated view changes between two reads of the same chat.
    baseline = _previous.get(name)
    signature = hashlib.sha256(repr(rows[-1]).encode()).digest() if rows else None
    if rows:
        _previous[name] = (signature, now)
    lower = 0 if '今日' in labels[:labels.index('chat_ui_row_clicktarget')] else len(rows)
    if markers:
        lower = markers[-1] + 1 if markers[-1] < len(rows) - 1 else 0
    latest = today
    for i in reversed(range(len(rows))):
        b = rows[i]
        times = [(j, _minute(v, today)) for j, (kind, v) in enumerate(b) if kind == '文字' and _TIME.fullmatch(v)]
        if len(times) != 1:
            continue
        j, stamp = times[0]
        if not stamp or stamp > latest:
            break  # crossed midnight
        latest = stamp
        if i < lower and not (i == len(rows)-1 and baseline and baseline[0] != signature
                              and baseline[1] <= stamp.timestamp() + 59):
            continue
        # Incoming timestamps follow the bubble. Our own timestamps and read receipts precede it.
        before = b[:j]
        if not before or ('文字', '既読') in before or any(v.endswith('のプロフィール') and v != name+'のプロフィール'
                                                            for kind, v in before if kind == 'ボタン'):
            continue
        photos = [int(v.rsplit('_', 1)[1]) for k, v in before if k == 'ボタン' and re.fullmatch(r'chat_ui_image_item_\d+', v)]
        text = next((v for k, v in before if k == '文字'), '')
        if photos:
            text = f'写真を{max(photos)+1}枚送信しました'
        if text:
            result.append(_row(name, stamp, text))
    return result


def save(rows):
    if not rows:
        return []
    path = ln.ROOT / 'chat.jsonl'
    ln.ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    known = {r['id'] for r in ln.recorded(2)}
    added = []
    with path.open('a', encoding='utf-8') as out:
        for row in rows:
            if row['id'] not in known:
                out.write(json.dumps({**row, 'seen_at': time.time()}, ensure_ascii=False) + '\n')
                known.add(row['id'])
                added.append(row)
    return added


def probe(names):
    global _unlock_failed
    from app.services import phone_control as phone, work_locks
    owner = 'service:line-reply'
    if ln.SERIAL != _DEVICE or work_locks.try_acquire('device:phone', owner, '個人LINEの返信確認'):
        return []
    sleep_again = False
    try:
        power = phone._adb(_DEVICE, 'shell', 'dumpsys', 'power', timeout=10)
        sleeping = bool(re.search(r'mWakefulness=(Asleep|Dozing)', power))
        activities = phone._adb(_DEVICE, 'shell', 'dumpsys', 'activity', 'activities', timeout=10)
        key = 'mLastPausedActivity' if sleeping else 'topResumedActivity'
        top = next((s for s in activities.splitlines() if key in s), '')
        if (ln.PACKAGE + '/' not in top or
                ('ChatHistoryActivity' not in top and 'MainActivity' not in top)):
            return []
        if sleeping:
            if _unlock_failed or not phone._keyguard_locked(_DEVICE):
                return []
            sleep_again = True
            if not phone.unlock(_DEVICE, tries=1):
                # No PIN retries from an unattended poll. Resume after an independent unlock.
                _unlock_failed = True
                print('LINE screen: unlock unavailable', flush=True)
                return []
            time.sleep(1.5)  # let LINE sync on resume
        if phone._keyguard_locked(_DEVICE):
            return []
        _unlock_failed = False
        phone.read(_DEVICE)
        parts = [(p['kind'], p['name']) for p in phone._screens.get(_DEVICE, {}).values()
                 if p['package'] == ln.PACKAGE]
        return save(parse_screen(parts, names, time.time()))
    finally:
        try:
            if sleep_again:
                phone._adb(_DEVICE, 'shell', 'input', 'keyevent', 'KEYCODE_SLEEP')
        finally:
            work_locks.release_owner(owner)
