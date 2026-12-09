"""Private, work-specific originals for video_learning. A captured edit has no approval status."""
import contextlib
import hashlib
import json
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.services import video_learning

log = logging.getLogger(__name__)


@contextlib.contextmanager
def database():
    directory = video_learning.ROOT
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / 'edit-sources.sqlite3'
    path.touch(mode=0o600, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path, timeout=8)) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS source (
            room TEXT, work TEXT, source TEXT, ref TEXT, at TEXT, detail TEXT,
            PRIMARY KEY(room, work, source, ref))''')
        yield db


def store(room, work, source, ref, at, detail, db=None):
    if db is None:
        with database() as db:
            return store(room, work, source, ref, at, detail, db)
    at = at or datetime.now(timezone.utc).isoformat()
    db.execute('INSERT OR IGNORE INTO source VALUES (?,?,?,?,?,?)',
               (room, work, source, ref, at, json.dumps(detail, ensure_ascii=False)))


def read(room, work, source=None):
    with database() as db:
        rows = db.execute('SELECT source,ref,at,detail FROM source WHERE room=? AND work=? '
                          'AND (? IS NULL OR source=?) ORDER BY at,source,ref', (room, work, source, source))
        return [dict(source=s, ref=r, at=a, detail=json.loads(d)) for s, r, a, d in rows]


def manual(room, work, entry, db=None):
    if entry.get('kind') == 'owner' and entry.get('changes'):
        store(room, work, 'manual', str(entry['t']), datetime.fromtimestamp(entry['t'], timezone.utc).isoformat(),
              {'changes': entry['changes'], 'count': entry['count']}, db)


def clip(room, work, ann, job, db=None):
    data = ann.get('data') or {}
    if ann.get('kind') == 'clip' and job and ann.get('note'):
        store(room, work, 'clip', job, ann.get('created_at'),
              dict(comment=ann.get('id'), quote=ann['note'], clips=data.get('clip_ids') or [],
                   start=ann.get('start'), end=ann.get('end')), db)


def message(room, work, origin, msg, db=None):
    text = (msg.get('content') or '').strip()
    if msg.get('sender_type') in video_learning.OWNER and text:
        store(room, work, 'voice' if text.startswith('🎙') else 'chat', msg['id'], msg.get('created_at'),
              dict(quote=text, room=origin), db)


def loom(room, work, url, transcript, clock, quote):
    # Record only an excerpt the editor actually found in the time-coded transcription.
    lines = Path(transcript).read_text(encoding='utf-8').splitlines()
    if not quote.strip() or not any(line.startswith('[' + clock + ']') and quote in line for line in lines):
        raise ValueError('指定した録画時刻の行にその発言がありません')
    key = hashlib.sha256(json.dumps([url, clock, quote], ensure_ascii=False).encode()).hexdigest()
    store(room, work, 'loom', key, None, dict(recording=url, clock=clock, quote=quote))


def loom_transcript(room, work, recording_id, lines):
    """Keep the complete timed source alongside the editor's scene-specific excerpts."""
    lines = [line.strip() for line in lines if line.strip()]
    if not lines or any(not re.fullmatch(r'\[\d+(?::\d{2}){1,2}(?:[.,]\d+)?\]\s*\S.*', line) for line in lines):
        raise ValueError('各行に [分:秒] とその時刻の発言が必要です')
    store(room, work, 'loom', 'transcript:' + recording_id, None,
          dict(recording='https://www.loom.com/share/' + recording_id, quote='\n'.join(lines)))


def capture_loom_transcripts(room, work, recording_ids):
    from app.services.owner_recordings import cached_timed_lines
    with database() as db:
        saved = {ref for ref, in db.execute(
            "SELECT ref FROM source WHERE room=? AND work=? AND source='loom' AND ref LIKE 'transcript:%'",
            (room, work))}
    missing = []
    for ident in recording_ids:
        if 'transcript:' + ident in saved:
            continue
        lines = cached_timed_lines(ident)
        if lines:
            loom_transcript(room, work, ident, lines)
        else:
            missing.append(ident)
    return missing


def collect(room, work):
    """Import older saved evidence and catch up owner messages even without a chat turn after a call."""
    from app.services import timeline_draft, timeline_authors
    from app.services.supabase_client import get_supabase_client
    content = timeline_draft._find_content(timeline_draft._read_contents_raw(room), work)
    if not content:
        raise ValueError('指定した部屋で作品を見つけられません')
    with database() as db:
        for e in timeline_authors.read(room, work)['log']:
            manual(room, work, e, db)
        for ann in (content.get('timeline') or {}).get('annotations') or []:
            clip(room, work, ann, (ann.get('data') or {}).get('job_id'), db)
    sb = get_supabase_client().client
    editors = sb.table('projects').select('room_id,metadata').eq('origin_room_id', room).execute().data or []
    for editor in editors:
        info = (editor.get('metadata') or {}).get('editor') or {}
        if info.get('content_id') != work or info.get('asset_room_id') != room:
            continue
        origin = editor['room_id']
        offset = 0
        while True:
            rows = (sb.table('chat_messages').select('id,sender_type,content,created_at')
                    .eq('room_id', origin).in_('sender_type', list(video_learning.OWNER))
                    .order('created_at').order('id').range(offset, offset + 499).execute().data or [])
            with database() as db:
                for msg in rows:
                    message(room, work, origin, msg, db)
            if len(rows) < 500:
                break
            offset += len(rows)


def from_other_room(room, work, origin, mid):
    from app.services.supabase_client import get_supabase_client
    rows = (get_supabase_client().client.table('chat_messages').select('id,sender_type,content,created_at')
            .eq('id', mid).eq('room_id', origin).in_('sender_type', list(video_learning.OWNER)).execute().data)
    if not rows:
        raise ValueError('その部屋で本人の発言を見つけられません')
    message(room, work, origin, rows[0])


def learn(room, work, scene, version, refs, basis_ref, words, applied):
    """Queue one evidenced decision in the existing learning ledger. Retried submissions are idempotent."""
    if not all(str(s).strip() for s in (scene, version, words, applied)):
        raise ValueError('場面、対象の版、本人の言葉、反映した内容が必要です')
    by_ref = {r['source'] + '/' + r['ref']: r for r in read(room, work)}
    refs = sorted(set([*refs, basis_ref]))
    if any(k not in by_ref for k in refs):
        raise ValueError('この作品の記録にない出典です')
    basis = by_ref[basis_ref]
    if words not in basis['detail'].get('quote', ''):
        raise ValueError('採用の根拠にした本人の言葉を確認できません')
    key = hashlib.sha256(json.dumps([room, work, scene, version, refs, words], ensure_ascii=False).encode()).hexdigest()
    evidence = [by_ref[k] for k in refs]
    with video_learning.editing() as data:
        if not any(r['id'] == key for r in data['records']):
            data['records'].append({
                'id': key, 'room': room, 'at': video_learning.now().isoformat(), 'video': version,
                'applied': applied, 'other': [], 'by': 'edit_sources', 'job': None,
                'work': work, 'scene': scene, 'source_evidence': evidence,
                'feedback': [{'id': key, 'kind': 'feedback', 'text': words, 'at': basis['at']}],
            })
    video_learning.maybe_start()
    return key


def decisions(room, work):
    data = video_learning.load()
    return [dict(scene=r['scene'], version=r['video'], at=r['at'], applied=r['applied'],
                 words=r['feedback'][0]['text'], refs=[s['source'] + '/' + s['ref'] for s in r['source_evidence']],
                 learning=(data['jobs'].get(r.get('job')) or {}).get('status', 'waiting'))
            for r in data['records'] if r.get('by') == 'edit_sources' and r['room'] == room and r['work'] == work]
