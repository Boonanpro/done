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
    sources.audio(q, start.timestamp()+610, {'owner'})
    sources.audio(q, start.timestamp()+611, {'owner'})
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
    from scripts import conversation_pickup as worker

    q = sources.Queue(tmp_path/'events')
    monkeypatch.setattr(work, 'DB', tmp_path/'work')
    rooms = [{'room_id': 'home'}]
    cache = {'until': float('inf'), 'rooms': rooms}
    monkeypatch.setattr(worker.user_prefs, 'items', lambda *args: [])
    for event, goal in [('打ち合わせ 12:48 test.ogg', '打ち合わせの候補日を調べる'),
                        ('個人LINE 42', '打ち合わせの日時が届いた')]:
        with q.db:
            q.add(event, goal)
            q.db.execute('UPDATE event SET plan=? WHERE id=?',
                         (json.dumps([{'goal': goal, 'quote': goal}]), event))
        asyncio.run(worker.process(q, 'owner', 'home', cache))
        row, = [r for r in work.room_work('home') if goal in r['goal']]
        assert row['status'] == 'ready'
        assert q.db.execute('SELECT done FROM event WHERE id=?', (event,)).fetchone()[0]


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


def test_call_crosses_midnight_and_waits_for_remaining_transcription(tmp_path, monkeypatch):
    from datetime import timedelta
    q = sources.Queue(tmp_path/'q')
    start = datetime.fromisoformat('2026-12-08T23:57:00+09:00')
    with q.db:
        q.put('start', start.timestamp())
    monkeypatch.setattr(sources.lifelog, 'INDEX_ROOT', tmp_path)
    monkeypatch.setattr(sources.lifelog, 'AUDIO_ROOT', tmp_path)
    def clip(offset, text, indexed=True):
        at = start + timedelta(seconds=offset)
        day = tmp_path/at.date().isoformat()
        day.mkdir(exist_ok=True)
        audio = day/f'{at:%H%M%S}_000_owner.ogg'
        audio.touch()
        if indexed:
            with (tmp_path/(day.name + '.jsonl')).open('a') as f:
                print(json.dumps(dict(start=at.isoformat(), seconds=20, text=text, audio=str(audio))), file=f)
    clip(0, '候補を調べます')
    clip(240, '泊まるのは二人', indexed=False)
    sources.audio(q, start.timestamp()+700, {'owner'})
    assert q.db.execute('SELECT count(*) FROM event').fetchone()[0] == 0
    clip(240, '泊まるのは二人')
    sources.audio(q, start.timestamp()+700, {'owner'})
    assert q.db.execute('SELECT count(*) FROM event').fetchone()[0] == 0
    clip(1450, '別の会話')
    for _ in range(2):
        sources.audio(q, start.timestamp()+2100, {'owner'})
    calls = q.db.execute('SELECT body FROM event ORDER BY id').fetchall()
    assert len(calls) == 2
    assert '候補を調べます' in calls[0][0] and '泊まるのは二人' in calls[0][0]
    assert '別の会話' not in calls[0][0] and '別の会話' in calls[1][0]


def test_meeting_is_one_full_job_with_covered_work_on_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(work, 'DB', tmp_path/'work')
    items = [dict(goal=g, existing=None, room='project', update=False) for g in ['日程を確認','宿を調べる']]
    items.append(dict(goal='資料は用意済み', existing='known', room='project', update=False))
    known = {'known': {'id':'known','room_id':'project','status':'done'}}
    event = {'id':'打ち合わせ 2026-12-09T10:00:00+09:00 record.ogg',
             'body':'10:00 ［甲］資料ありがとう\n10:02 ［乙］まず日程と宿を調べます'}
    for _ in range(2):
        pickup.file_meeting(items,event,'owner','home',[{'room_id':'project'}],known)
    row, = work.room_work('project')
    payload = json.loads(row['prompt'].splitlines()[-1])
    assert payload['全文'] == event['body'] and payload['用件'] == items
    assert payload['既存の宿題'] == [known['known']]
    assert row['source'] == 'meeting'
    assert pickup.file_meeting(items[-1:],dict(event,id='別の通話'),'owner','home',[],known) is None


def test_chatwork_says_who_wrote_to_whom_and_only_the_new_message_is_picked(tmp_path, monkeypatch):
    q = sources.Queue(tmp_path/'q')
    with q.db:
        q.put('start', 100)
        q.put('crm:chatwork', ['7'])
    me, them = dict(account_id=1, name='本田 樹'), dict(account_id=2, name='中村ひろき')
    messages = [dict(message_id='a', send_time=200, account=them, body='動画でお送りする形にしましょうか'),
                dict(message_id='b', send_time=300, account=me, body='それでお願いします\nなんでも大丈夫です')]

    async def get(user, path, params=None, *, fresh=False):
        return {'/rooms': [dict(room_id=7, name='中村ひろき', type='direct', last_update_time=300)], '/me': me}.get(path, messages)
    monkeypatch.setattr(sources.chatwork_read, '_get', get)
    asyncio.run(sources.chatwork(q, 'owner'))
    (key, body), = q.db.execute('SELECT id, body FROM event').fetchall()
    lines = body.splitlines()
    assert key == 'Chatwork 7 b' and '/ 本人' not in body
    assert '中村ひろきさん → みきさん: 動画でお送りする形にしましょうか' in lines[2]
    assert lines[lines.index(pickup.NEW_MARK) + 1].startswith('みきさんが中村ひろきさんに送った文')

    from app.agent import cli_runner
    said = [dict(goal=g, line=n, existing=None, update=False, room=None) for g, n in [('前の文', 3), ('今回の文', len(lines))]]
    monkeypatch.setattr(cli_runner, 'run_oneshot_cli', lambda *a, **k: json.dumps({'items': said}))
    assert [i['goal'] for i in pickup.classify(body, [], {})] == ['今回の文']
