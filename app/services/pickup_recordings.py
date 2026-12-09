"""Collect speech by recording time. ASR completes out of order and may lag a live call."""
from datetime import datetime, timedelta
from pathlib import Path
import json
import re

from app.services import lifelog

GAP = 5 * 60
SETTLE = 10 * 60
AUDIO_NAME = re.compile(r'(\d{6})_(\d{3})_(.+)\.ogg')


def transcript(row, labels):
    start = datetime.fromisoformat(row['start'])
    turns = row.get('turns') or []
    if not turns:
        text = row['text']
        return f"{start.isoformat()} " + (text if text.startswith('［') else '［話者不明］' + text)
    from app.services import lifelog_speakers as speakers
    day = row['start'][:10]
    if day not in labels:
        labels[day] = speakers.day_state(day), speakers.people()
    lines = []
    for turn in turns:
        at = start + timedelta(seconds=turn.get('start') or 0)
        name = speakers.label(day, turn.get('voice'), *labels[day])
        lines.append(f"{at.isoformat(timespec='seconds')} ［{name}］{turn['text']}")
    return '\n'.join(lines)


def ingest(q, sources):
    start = q.value('start')
    first_day = datetime.fromtimestamp(start, lifelog.JST).date().isoformat()
    labels = {}
    for path in sorted(lifelog.INDEX_ROOT.glob('*.jsonl')):
        key = 'meeting-index:' + path.stem
        stamp = path.stat().st_mtime_ns
        if path.stem < first_day or q.value(key) == stamp:
            continue
        with q.db:
            for row in lifelog.read_day(path.stem):
                name = Path(row.get('audio', '').replace('\\', '/')).name
                if not row.get('text') or Path(name).stem.split('_')[-1] not in sources:
                    continue
                at = datetime.fromisoformat(row['start']).timestamp()
                if at < start:
                    continue
                clip = path.stem + '/' + name
                old = q.db.execute('SELECT session,original FROM recording WHERE clip=?', (clip,)).fetchone()
                if old and old['original'] == row['text']:
                    continue
                legacy = q.value('clip:' + name + path.stem) if not old else None
                q.db.execute("""INSERT INTO recording(clip,at,ends,words,original,session) VALUES(?,?,?,?,?,?)
                    ON CONFLICT(clip) DO UPDATE SET words=excluded.words,original=excluded.original,ends=excluded.ends""",
                    (clip, at, at + (row.get('seconds') or 0), transcript(row, labels), row['text'],
                     'legacy' if legacy else None))
            q.put(key, stamp)


def pending_audio(q, first, last, sources):
    """Untranscribed sound in, or near enough to join, this session prevents closing it."""
    lower = datetime.fromtimestamp(max(q.value('start'), first - GAP - 60), lifelog.JST)
    upper = datetime.fromtimestamp(last + GAP, lifelog.JST)
    day = lower.date()
    while day <= upper.date():
        directory = lifelog.AUDIO_ROOT / day.isoformat()
        for path in directory.glob('*.ogg'):
            match = AUDIO_NAME.fullmatch(path.name)
            if not match or match[3] not in sources:
                continue
            clock = match[1]
            at = datetime.fromisoformat(f'{day}T{clock[:2]}:{clock[2:4]}:{clock[4:]}+09:00')
            if lower <= at <= upper:
                if q.db.execute('SELECT 1 FROM recording WHERE clip=?', (day.isoformat() + '/' + path.name,)).fetchone():
                    continue
                try:
                    sidecar = json.loads(path.with_suffix('.json').read_bytes())
                except (OSError, ValueError):
                    return True
                if sidecar.get('error') or sidecar.get('text'):
                    return True  # includes the interval between sidecar and index writes
        day += timedelta(days=1)
    return False


def close_group(q, group, end, now, sources):
    fresh = [r for r in group if r['session'] is None]
    if not fresh or now < end + SETTLE:
        return
    if pending_audio(q, group[0]['at'], end, sources):
        return
    session = next((r['session'] for r in group if r['session'] not in (None, 'legacy')), None)
    with q.db:
        if session:
            # An offline upload can arrive even after the quiet period. Keep one transcript and work identity.
            q.db.executemany('UPDATE recording SET session=? WHERE clip=?',
                             [(session, r['clip']) for r in fresh])
            rows = q.db.execute('SELECT words FROM recording WHERE session=? ORDER BY at,clip', (session,))
            body = '\n'.join(r[0] for r in rows)
            q.db.execute('UPDATE event SET body=?,plan=CASE WHEN done=0 THEN NULL ELSE plan END WHERE id=?',
                         (body, session))
        else:
            at = datetime.fromtimestamp(group[0]['at'], lifelog.JST)
            session = '打ち合わせ ' + at.isoformat() + ' ' + group[0]['clip'].split('/')[-1]
            q.add(session, '\n'.join(r['words'] for r in group))
            q.db.executemany('UPDATE recording SET session=? WHERE clip=?',
                             [(session, r['clip']) for r in group])


def collect(q, now, sources):
    ingest(q, sources)
    # An upgrade may find old minute events still waiting for their classifier. Fold their fresh
    # clips back into the complete group; completed legacy events must never be dispatched again.
    for event in q.db.execute("SELECT id FROM event WHERE done=0 AND id LIKE '会話 %'").fetchall():
        interval = event[0].removeprefix('会話 ').split('〜')
        if len(interval) != 2:
            continue
        start = datetime.fromisoformat(interval[0])
        end = datetime.combine(start.date(), datetime.strptime(interval[1], '%H:%M:%S').time(), start.tzinfo)
        if end < start:
            end += timedelta(days=1)
        with q.db:
            moved = q.db.execute("UPDATE recording SET session=NULL WHERE session='legacy' AND at BETWEEN ? AND ?",
                                 (start.timestamp(), end.timestamp() + .999))
            if moved.rowcount:
                q.db.execute('UPDATE event SET done=1 WHERE id=?', (event[0],))
    bounds = q.db.execute('SELECT MIN(at),MAX(ends) FROM recording WHERE session IS NULL').fetchone()
    if bounds[0] is None:
        return
    lower = bounds[0] - GAP
    if q.db.execute("SELECT 1 FROM recording WHERE session='legacy' AND ends>=? AND at<? LIMIT 1",
                    (lower, bounds[0])).fetchone():
        lower = 0  # include the entire older part of a meeting that spanned the upgrade
    group, end = [], 0
    # Include adjacent processed clips when a delayed upload or the migration straddles an old boundary.
    for row in q.db.execute('SELECT * FROM recording WHERE ends>=? AND at<=? ORDER BY at,clip',
                            (lower, bounds[1] + GAP)):
        if group and row['at'] > end + GAP:
            close_group(q, group, end, now, sources)
            group, end = [], 0
        group.append(row)
        end = max(end, row['ends'])
    if group:
        close_group(q, group, end, now, sources)
