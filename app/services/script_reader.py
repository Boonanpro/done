"""Read-only, opt-in access at the existing script URL. Never change Drive permissions."""
import asyncio
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic

from app.services import script_listen as S, script_share

ROOT = Path(os.environ.get('DAN_SCRIPT_READER_DIR', S.STATE / 'readers'))
LOOK = 3    # seconds between looks at the doc for changes made in Google Docs itself, shared by all its readers
HOLD = 20   # how long one request waits for a change; under the proxies' 30 s
_locks = [Lock() for _ in range(32)]


def _key(doc_id):
    if not re.fullmatch(r'[a-zA-Z0-9_-]{20,180}', doc_id):
        raise S.ListenError('台本のリンクを確認してください。', 404)
    return ROOT / doc_id


def enabled(doc_id):
    return _key(doc_id).is_file()


def _body(doc):
    # No comments, proposed edits, links, image URLs, identifiers or working notes above ◎台本.
    parts = script_share.paragraphs(doc, confirmed=True)
    rows = [(p['i'], p['text'].replace(script_share.PICTURE, '').strip())
            for p in parts if p['text'] != script_share.TABLE]
    start = next((n for n, (_, s) in enumerate(rows) if s.startswith(S.SCRIPT_HEADING)), 0)
    lines, cast, who = [], [], None
    for i, text in rows[start:]:
        if not text or text == S.SCRIPT_HEADING:
            continue
        style = doc['body']['content'][i]['paragraph'].get('paragraphStyle', {}).get('namedStyleType', '')
        heading = style.startswith('HEADING_') or style == 'TITLE' or text.startswith(('▼', '◎', '【', '■'))
        tag = None if heading else S.SPEAKER_TAG.match(text)
        if tag:
            who = tag.group(1)
            if who not in cast: cast.append(who)
        line = {'text': text, 'heading': heading}
        if tag: line['tag'] = True
        if who and not heading and not text.startswith('［'): line['who'] = who
        lines.append(line)
    if not lines:
        raise S.ListenError('台本に本文がありません。', 422)
    body = {'title': doc.get('title', ''), 'lines': lines, 'cast': cast}
    # Of what the reader sees only: a comment or a proposed edit must not show as a change.
    body['tag'] = hashlib.sha256(json.dumps(body, ensure_ascii=False).encode()).hexdigest()[:16]
    return body


@lru_cache(maxsize=64)
def _slot(doc_id):
    return {}


def _load(doc_id):
    mark = S.change_mark(doc_id)   # before the read: a write during it is read again
    doc = S.fetch(doc_id)
    result = _body(doc)
    _slot(doc_id).update(until=monotonic() + LOOK, data=result, mark=mark, revision=doc.get('revisionId'))
    return result


def set_enabled(doc_id, allow):
    key = _key(doc_id)
    with _locks[hash(doc_id) % len(_locks)]:
        if allow:
            _load(doc_id)  # Confirm a readable script before granting access.
            ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
            key.touch(mode=0o600)
        else:
            key.unlink(missing_ok=True)
            _slot(doc_id).clear()
    return {'enabled': enabled(doc_id)}


def read(doc_id):
    with _locks[hash(doc_id) % len(_locks)]:
        if not enabled(doc_id):
            raise S.ListenError('この台本は共有されていません。', 404)
        slot = _slot(doc_id)
        if slot.get('data') and slot['mark'] == S.change_mark(doc_id):
            if slot['until'] > monotonic(): return slot['data']
            revision = S.version(doc_id)
            if revision and revision == slot['revision']:
                slot['until'] = monotonic() + LOOK
                return slot['data']
        return _load(doc_id)


async def wait(doc_id, since):
    """The script as soon as it differs from the one the reader has (``since``), or the same one after HOLD."""
    end = monotonic() + HOLD
    while True:
        data = await asyncio.to_thread(read, doc_id)
        if data['tag'] != since or monotonic() >= end: return data
        mark, look = S.change_mark(doc_id), min(end, monotonic() + LOOK)
        while monotonic() < look and S.change_mark(doc_id) == mark and enabled(doc_id):
            await asyncio.sleep(0.2)
