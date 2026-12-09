import asyncio
import json
from datetime import datetime
from pathlib import Path

from app.services import conversation_pickup as pickup, lifelog_archive, pickup_sources as sources, work_continuity as work


def test_audio_catches_late_transcript_and_excludes_other_accounts(tmp_path, monkeypatch):
    q = sources.Queue(tmp_path/'q')
    start = datetime.fromisoformat('2026-12-08T19:32:00+09:00')
    with q.db:
        q.put('start', start.timestamp() - 1)
    monkeypatch.setattr(sources.lifelog, 'INDEX_ROOT', tmp_path)
    path = tmp_path/'2026-12-08.jsonl'
    row = dict(start=start.isoformat(), seconds=5, text='行ける時間をあとで送ります', audio='193200_001_owner.ogg')
    foreign = dict(row, text='another account', audio='193200_001_other.ogg')
    path.write_text(json.dumps(foreign)+'\n'+json.dumps(row)+'\n')
    sources.audio(q, start.timestamp()+20, {'owner'})
    assert not q.db.execute('select 1 from event').fetchone()
    sources.audio(q, start.timestamp()+100, {'owner'})
    sources.audio(q, start.timestamp()+101, {'owner'})
    rows = q.db.execute('select body from event').fetchall()
    assert len(rows) == 1 and row['text'] in rows[0][0] and 'another' not in rows[0][0]


def test_new_and_covered_work_go_to_owners_rooms_once(tmp_path, monkeypatch):
    monkeypatch.setattr(work, 'DB', tmp_path/'work')
    rooms = [{'room_id':'project'}]
    work.enqueue(key='existing', room_id='project', user_id='owner', source='commitment', prompt='依頼')
    items = [{'goal':'面談の下書き', 'existing':'existing','update':False,'quote':'日時を後で'},
             {'goal':'行き方を調べる', 'room':None, 'quote':'場所を調べて'},
             {'goal':'資料を準備する', 'room':'project', 'quote':'前回の控え'},
             {'goal':'私生活の用事', 'room':'unrelated-account', 'quote':'帰りの予定'}]
    for _ in range(2):
        result = pickup.file_items(items, 'conversation 1', 'owner', 'home', rooms, pickup.known_work('owner'))
        assert result[0] == ('covered','existing')
    assert {r['goal'] for r in work.room_work('home')} == {'行き方を調べる','私生活の用事'}
    assert len(work.room_work('project')) == 2
    assert not work.room_work('unrelated-account')


def test_recording_queues_work_without_posting_the_goal(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from scripts import conversation_pickup as worker

    q = sources.Queue(tmp_path/'events')
    monkeypatch.setattr(work, 'DB', tmp_path/'work')
    rooms = [{'room_id': 'home'}]
    cache = {'until': float('inf'), 'rooms': rooms}
    announce = AsyncMock()
    monkeypatch.setattr(worker, 'announce', announce)
    monkeypatch.setattr(worker.user_prefs, 'items', lambda *args: [])
    for event, goal in [('会話 12:48', '打ち合わせの候補日を調べる'),
                        ('個人LINE 42', '打ち合わせの日時が届いた')]:
        with q.db:
            q.add(event, goal)
            q.db.execute('UPDATE event SET plan=? WHERE id=?',
                         (json.dumps([{'goal': goal, 'quote': goal}]), event))
        asyncio.run(worker.process(q, 'owner', 'home', cache))
        row, = [r for r in work.room_work('home') if r['goal'] == goal]
        assert row['status'] == 'ready'
        assert q.db.execute('SELECT done FROM event WHERE id=?', (event,)).fetchone()[0]
        if event.startswith('会話 '):
            announce.assert_not_awaited()
        else:
            announce.assert_awaited_once_with('owner', row['id'])


def test_archive_remains_readable_and_preserves_conflicting_files(tmp_path):
    import pytest
    src, dest = tmp_path/'original.ogg', tmp_path/'nas'/'old.ogg'
    src.write_bytes(b'immutable audio')
    lifelog_archive.move_one(src, dest)
    assert src.is_symlink() and src.read_bytes() == dest.read_bytes() == b'immutable audio'
    other = tmp_path/'different.ogg'
    other.write_bytes(b'other')
    with pytest.raises(OSError):
        lifelog_archive.move_one(other, dest)
    assert other.read_bytes() == b'other' and not other.is_symlink()


def test_official_cursor_is_replay_safe(tmp_path, monkeypatch):
    q = sources.Queue(tmp_path/'q')
    async def read(*args):
        if 'MAX(id)' in args[1]:
            return [{'last_id': 4}]
        return [dict(id=5, channel_key='vip', display_name='登録者', payload=json.dumps({'message':{
            'type':'text', 'id':'8', 'text':'受け取りました'}}))]
    monkeypatch.setattr(sources.contact_read, '_d1', read)
    for _ in range(2):
        asyncio.run(sources.official(q, 'owner'))
    assert q.value('official-id') == 5
    assert [r['id'] for r in q.db.execute('select id from event')] == ['公式LINE vip 8']
