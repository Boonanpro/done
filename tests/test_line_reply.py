"""A reply on the cabled Galaxy wakes the original room once, even after a recorder restart."""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import contact_read, followup_poller, followups, line_notices as notices


def at(hm):
    return datetime.fromisoformat('2026-12-14T' + hm + ':00+09:00')


def watch(name='k', channel='any'):
    spec = {'from': name, 'channel': channel, 'until': at('12:00').isoformat()}
    return dict(id='watch', user_id='owner', room_id='editor', status='pending',
                created_at=at('01:35').isoformat(), updated_at=at('01:35').isoformat(),
                fire_at=spec['until'], note=followups.encode_watch_note('reply', '素材を確認', spec))


def dump(name, hm, text, mid=1, group=False):
    title = '                android.conversationTitle=String (group)\n' if group else ''
    return ('    NotificationRecord(0xabc: pkg=jp.naver.line.android user=0\n'
            '            extras={\n' + title +
            '                  [0] Bundle[{extras=Bundle[{MESSAGE_ID=%d}], sender_person=person, '
            'sender=%s, text=%s, time=%d}]\n' % (mid, name, text, at(hm).timestamp()*1000))


class Store:
    def __init__(self, row):
        self.row = row
        self.writes = 0

    def table(self, name):
        assert name == followups.TABLE
        self.where, self.values = {}, {}
        return self

    def select(self, *args):
        return self

    def eq(self, key, value):
        self.where[key] = value
        return self

    def update(self, values):
        self.values = values
        return self

    def execute(self):
        if not all(self.row[k] == v for k, v in self.where.items()):
            return SimpleNamespace(data=[])
        if self.values:
            self.writes += 1
            self.row.update(self.values)
        return SimpleNamespace(data=[dict(self.row)])


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(notices, 'ROOT', tmp_path)
    monkeypatch.setattr(notices.time, 'time', lambda: at('10:21').timestamp())
    db = Store(watch())
    monkeypatch.setattr(followups, '_sb', lambda: db)
    return db


def test_recorded_reply_reaches_original_room_once(monkeypatch, store):
    data = dump('k', '01:55', '送ります') + dump('k', '02:03', '写真を7枚送信しました', 2) + dump('k', '02:04', '以上です', 3)
    monkeypatch.setattr(notices, '_dump', lambda serial: data)
    assert notices.record_once(set()) == 3
    monkeypatch.setattr(notices, '_dump', lambda serial: '')
    assert len(asyncio.run(contact_read.personal())) == 3
    for _ in range(2):
        notices.check_replies('owner')
    row = followups.decode_watch_row(store.row)
    assert row['kind'] == 'at' and datetime.fromisoformat(row['fire_at']) <= at('10:21')
    assert store.writes == 1 and '素材を確認' in row['plain_note']
    from app.services import work_continuity
    execute = AsyncMock(return_value=('ok', True))
    monkeypatch.setattr(work_continuity, 'execute', execute)
    monkeypatch.setattr(followup_poller, '_discard_no_change_report', AsyncMock(return_value=False))
    monkeypatch.setattr(followups, 'mark_status', lambda wid, status: store.row.update(status=status))
    asyncio.run(followup_poller._fire(store.row))
    assert execute.await_count == 1 and execute.await_args.kwargs['room_id'] == 'editor'
    assert store.row['status'] == 'done'


def test_notice_time_is_not_a_chat_time(store):
    message = notices.parse(dump('k', '01:55', '一括で届いた通知'))[0]
    digest = contact_read.line_digest({'personal': [message]})
    assert '通知時刻' in digest and '1:55' in digest


@pytest.mark.parametrize('other', [
    {'status': 'cancelled'}, {'status': 'done'}, {'user_id': 'another'},
    {'note': watch(channel='email')['note']}, {'created_at': at('02:03').isoformat()},
    {'note': followups.encode_watch_note('reply', '期限切れ', {'from': 'k', 'until': at('01:50').isoformat()})},
])
def test_ignore_other_watches(store, monkeypatch, other):
    store.row.update(other)
    monkeypatch.setattr(notices, '_dump', lambda serial: dump('k', '01:55', '本文'))
    assert notices.record_once(set()) == 1
    assert notices.check_replies('owner') == store.writes == 0


def test_wrong_person_group_old_and_delayed_batch(store, monkeypatch):
    data = (dump('k', '00:20', '前の話') + dump('aki', '02:01', '名前の一部', 2)
            + dump('k', '02:02', 'グループ', 3, True) + dump('k', '02:03', '古い通知', 4)
            + dump('b', '02:03', 'b', 5) + dump('c', '02:03', 'c', 6))
    monkeypatch.setattr(notices, '_dump', lambda serial: data)
    assert notices.record_once(set()) == 6
    assert notices.check_replies('owner') == store.writes == 0


def test_only_photo_and_channel_line(store, monkeypatch):
    store.row = watch('田中', 'line')
    monkeypatch.setattr(notices, '_dump', lambda serial: dump('田中', '09:22', '写真を送信しました'))
    assert notices.record_once(set()) == 1
    assert notices.check_replies('owner') == store.writes == 1
    assert '田中' in followups.decode_watch_row(store.row)['plain_note']


@pytest.mark.parametrize('channel', ['any', 'line'])
def test_no_notice_s24_resumes_chat(store, monkeypatch, channel):
    from app.services import line_reply_screen as screen, phone_control, work_locks
    monkeypatch.setattr(work_locks, 'LOCKS', notices.ROOT / 'locks')
    monkeypatch.setattr(screen, '_previous', {})
    # S24 order: our time precedes the bubble; their time follows it.
    b, t = 'ボタン', '文字'
    row = (b, 'chat_ui_row_clicktarget')
    parts = [(b, 'main_view_group'), (t, 'k'), row, (t, '既読'), (t, '午前1:35'), (t, '依頼'),
             row, (b, 'kのプロフィール'), (t, '承知しました'), (t, '午前1:55'), row,
             *((b, f'chat_ui_image_item_{i}') for i in range(7)), (t, '午前2:03'), row,
             (t, 'こちらです'), (t, '午前2:04'), (t, '今日')]
    calls = []
    def adb(serial, *args, **kw):
        calls.append(args[-1])
        return {'power': 'mWakefulness=Dozing',
                'activities': 'mLastPausedActivity: ' + notices.PACKAGE + '/.activity.chathistory.ChatHistoryActivity'}.get(args[-1], '')
    monkeypatch.setattr(phone_control, '_adb', adb)
    monkeypatch.setattr(phone_control, '_keyguard_locked', lambda serial: 'unlock' not in calls)
    monkeypatch.setattr(phone_control, 'unlock', lambda serial, tries: calls.append('unlock') or True)
    monkeypatch.setattr(phone_control, 'read', lambda serial: calls.append('read'))
    monkeypatch.setattr(phone_control, '_screens', {screen._DEVICE: {
        i: dict(kind=k, name=v, package=notices.PACKAGE) for i, (k, v) in enumerate(parts)}})
    monkeypatch.setattr(screen.time, 'sleep', lambda _: None)
    store.row = watch('k', channel)
    store.row['created_at'] = '2026-12-13T16:35:54.91575+00:00'
    monkeypatch.setattr(notices, '_dump', lambda serial: dump('k', '00:20', '過去の連絡'))
    notices.record_once(set())
    assert notices.check_replies('owner', screen.probe) == 1
    assert calls[-3:] == ['unlock', 'read', 'KEYCODE_SLEEP']
    rows = sorted((r for r in notices.recorded() if r.get('clock') == 'chat'), key=lambda r: r['at'])
    assert [r['at'] for r in rows] == [at(t).timestamp() for t in ('01:55','02:03','02:04')]
    assert '7枚' in rows[1]['text']
    assert screen.save(rows) == []
    assert notices.check_replies('owner') == 0
    assert not work_locks.holder('device:phone', 'another')
    assert 'こちらです' not in store.row['note']


def test_cancel_during_check(store):
    store.row = watch('橘', 'line')
    def cancel(names):
        store.row['status'] = 'cancelled'
        return [dict(id='z', sender='橘', talk='橘', at=at('02:01').timestamp())]
    assert notices.check_replies('owner', cancel) == 0 and store.writes == 0


def test_preview_and_outgoing(store):
    from app.services.line_reply_screen import parse_screen
    b, t = 'ボタン', '文字'
    parts = [(b, 'header'), (t, 'トーク'), (b, 'root'), (b, 'thumbnail'), (t, '橘'),
             (t, '午前9:02'), (t, '写真を送信しました')]
    assert not parse_screen(parts, {'橘'}, at('10:00').timestamp())
    assert parse_screen(parts + [(t, '1')], {'橘'}, at('10:00').timestamp())[0]['at'] == at('09:02').timestamp()
    parts = [(b, 'main_view_group'), (t, '橘'), (t, '今日'), (b, 'chat_ui_row_clicktarget'),
             (t, '既読'), (t, '午前9:02'), (t, '自分の送信')]
    assert not parse_screen(parts, {'橘'}, at('10:00').timestamp())


def test_disconnected_lookup_still_shows_recorded_reply(store, monkeypatch):
    monkeypatch.setattr(notices, '_dump', lambda serial: dump('k', '01:55', '受信済み'))
    notices.record_once(set())
    def disconnected(serial):
        raise notices.Unavailable()
    monkeypatch.setattr(notices, '_dump', disconnected)
    monkeypatch.setattr(contact_read, 'official', AsyncMock(return_value=[]))
    result = asyncio.run(contact_read.line('owner', 'k'))
    assert result['failed'] and result['personal'][0]['text'] == '受信済み'
