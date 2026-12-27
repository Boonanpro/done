"""Read-only, opt-in access at the existing script URL. Never change Drive permissions."""
from functools import lru_cache
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic

from app.services import script_listen as S, script_share

ROOT = Path(os.environ.get('DAN_SCRIPT_READER_DIR', S.STATE / 'readers'))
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
    lines = []
    for i, text in rows[start:]:
        if not text or text == S.SCRIPT_HEADING:
            continue
        style = doc['body']['content'][i]['paragraph'].get('paragraphStyle', {}).get('namedStyleType', '')
        heading = style.startswith('HEADING_') or style == 'TITLE' or text.startswith(('▼', '◎', '【', '■'))
        lines.append({'text': text, 'heading': heading})
    if not lines:
        raise S.ListenError('台本に本文がありません。', 422)
    return {'title': doc.get('title', ''), 'lines': lines}


@lru_cache(maxsize=64)
def _slot(doc_id):
    return {}


def _load(doc_id):
    result = _body(S.fetch(doc_id))
    _slot(doc_id).update(until=monotonic() + 6, data=result)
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
        return slot['data'] if slot.get('until', 0) > monotonic() else _load(doc_id)
