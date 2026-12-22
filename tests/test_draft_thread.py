"""A reply draft is laid next to the real conversation before Dan uses it (2026-12-22: the owner had answered nine days earlier)."""
import json
import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import dan_lookup, draft_thread, line_talk, work_continuity
from app.services.line_notices import JST

REAL_CONVERSATION = draft_thread.conversation
TODAY = datetime(2026, 12, 22, tzinfo=JST)
CARD = {'channel': 'line', 'to': '一成', 'to_name': '細田一成さん'}


def node(rid, box, text='', desc=''):
    return {'id': rid, 'text': text, 'desc': desc, 'box': box}


def theirs(text, at='', y=0):
    out = [node('chat_ui_row_clicktarget', (0, y, 1080, y + 90)), node('chat_ui_row_contentview_container', (0, y, 1080, y + 90)),
           node('chat_ui_row_thumbnail', (24, y, 114, y + 90), desc='一成のプロフィール'),
           node('chat_ui_row_message_layout', (129, y, 600, y + 90)), node('chat_ui_message_text', (129, y, 600, y + 90), text)]
    return out + ([node('chat_ui_linear_layout_meta_data', (615, y, 740, y + 90)), node('chat_ui_row_timestamp', (615, y, 740, y + 90), at)] if at else [])


def ours(text, at='', y=0):
    return [node('chat_ui_row_clicktarget', (0, y, 1080, y + 90)),
            *([node('chat_ui_linear_layout_meta_data', (398, y, 533, y + 90)), node('chat_ui_row_timestamp', (417, y, 533, y + 90), at)] if at else []),
            node('chat_ui_row_message_layout', (548, y, 1056, y + 90)), node('chat_ui_message_text', (548, y, 1056, y + 90), text)]


def day(label):
    return [node('chat_ui_date_indicator_text', (415, 0, 666, 74), label)]


FOOT = [node('chathistory_attach_button', (36, 2041, 120, 2149), desc='添付メニュー')]
HEAD = [node('chathistory_root', (0, 0, 1080, 2340))]


def test_both_sides_and_days_are_read():
    page = HEAD + day('12月12日(土)') + theirs('うちの実家きてほしい！', '午後7:40') + ours('あるよ！', '午後9:17') + ours('続き') \
        + day('12月14日(月)') + ours('りょうかいよろしく！', '午後4:34') + FOOT
    items, floating = line_talk.parse(page, TODAY)
    got = line_talk.dated(items, floating)
    assert [(m['mine'], m['text'], m['day'].day) for m in got] == [
        (False, 'うちの実家きてほしい！', 12), (True, 'あるよ！', 12), (True, '続き', 12), (True, 'りょうかいよろしく！', 14)]


def test_a_floating_date_belongs_to_the_top_rows_only():
    page = HEAD + ours('前の話', '午前11:43') + day('昨日') + theirs('新しい話', '午前9:00') + FOOT + day('12月3日(木)')
    got = line_talk.dated(*line_talk.parse(page, TODAY))
    assert [m['day'].day for m in got] == [3, 21]
    assert line_talk._day('1月5日(月)', datetime(2027, 1, 6, tzinfo=JST)).year == 2027
    assert line_talk._day('12月30日(水)', datetime(2027, 1, 6, tzinfo=JST)).year == 2026


def test_pages_join_where_they_overlap():
    def rows(*texts): return [{'mine': i % 2 == 0, 'text': t, 'time': '', 'sender': ''} for i, t in enumerate(texts)]
    all_rows = rows(*'abcdefgh')
    assert line_talk.join(all_rows[:5], all_rows[2:]) == all_rows
    assert line_talk.join(rows('x', 'y', 'z'), all_rows) is None


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(draft_thread, 'SEEN', tmp_path)
    monkeypatch.setattr(draft_thread, 'conversation', REAL_CONVERSATION)
    talk = {'rows': [{'mine': False, 'who': '一成', 'at': '12月12日 午後7:40', 'text': '実家きてほしい！'},
                     {'mine': True, 'who': '本人', 'at': '12月12日 午後9:17', 'text': 'あるよ！'}], 'reads': 0}

    def read(ad):
        talk['reads'] += 1
        if isinstance(talk['rows'], Exception): raise talk['rows']
        return talk['rows']
    monkeypatch.setattr(draft_thread, '_line', read)
    return talk


@pytest.mark.asyncio
async def test_stops_once_per_room_when_the_owner_has_the_last_word(store):
    stop, _ = await draft_thread.stop_reason('u', 'room', CARD)
    assert 'あるよ！' in stop and 'discard' in stop
    assert (await draft_thread.stop_reason('u', 'room', CARD))[0] == ''       # shown: Dan may decide it is still needed
    assert (await draft_thread.stop_reason('u', 'other', CARD))[0]            # another room has not seen it
    assert store['reads'] == 1                                                # seconds apart: the phone is read once
    later = time.time() + 9 * 86400
    draft_thread.time = MagicMock(time=lambda: later, time_ns=time.time_ns)
    try:
        assert (await draft_thread.stop_reason('u', 'room', CARD))[0]         # nine days later it is shown again
    finally:
        draft_thread.time = time


@pytest.mark.asyncio
async def test_an_open_question_passes_and_an_unread_talk_never_reads_as_unanswered(store):
    store['rows'] = store['rows'][:1]
    stop, thread = await draft_thread.stop_reason('u', 'room', CARD)
    assert not stop and '最後に書いたのは相手' in thread
    store['rows'] = line_talk.Unavailable('スマホを別の作業が使っている')
    stop, thread = await draft_thread.stop_reason('u', 'room', {**CARD, 'to': '別の人'})
    assert not stop and '分からない' in thread and '使っている' in thread
    assert await draft_thread.conversation('u', {'channel': 'x_post', 'to': '@a'}) is None
    assert await draft_thread.conversation('u', {'channel': 'email', 'to': 'a@example.test'}) is None


@pytest.mark.asyncio
async def test_the_tool_writes_changes_and_sends_nothing_until_dan_saw_the_answer(store, monkeypatch):
    from app.agent.v2 import tools
    from app.services import outbound_message_service as out
    row = {'id': 'p', 'status': 'pending', 'content': '28か29日かな', 'updated_at': 'x', 'source_room_id': 'room', 'action_data': CARD}
    svc = MagicMock(); svc.get.return_value = row; svc.revise_draft.return_value = row; svc.create_draft.return_value = row
    svc.send = AsyncMock()
    monkeypatch.setattr(out, 'OutboundMessageService', lambda: svc)
    monkeypatch.delenv('DAN_COMMAND_JOB_ID', raising=False)
    revise = {'action': 'revise', 'proposal_id': 'p', 'append_text': '直し'}
    got = await tools._execute_compose_message(revise, 'room', 'u')
    assert not got['success'] and 'あるよ！' in got['error'] and not svc.revise_draft.called
    assert (await tools._execute_compose_message(revise, 'room', 'u'))['success']
    propose = {'action': 'propose', 'channel': 'line', 'to': '一成', 'body': 'x', 'owner_reply': ''}
    assert not (await tools._execute_compose_message(propose, 'room2', 'u'))['success'] and not svc.create_draft.called
    sent = await tools._execute_compose_message({'action': 'send', 'proposal_id': 'p', 'approval': '送って'}, 'room3', 'u')
    assert not sent['success'] and not svc.send.called


@pytest.mark.asyncio
async def test_looking_up_a_card_gives_its_text_age_and_the_talk(store, monkeypatch):
    row = {'id': 'p', 'type': 'outbound', 'status': 'pending', 'content': '27〜29日あたり', 'created_at': '2026-12-13T10:11:27+00:00', 'action_data': CARD}
    q = MagicMock()
    for name in ('select', 'eq', 'order', 'limit'): getattr(q, name).return_value = q
    q.execute.return_value.data = [row]
    client = MagicMock(); client.client.table.return_value = q
    monkeypatch.setattr('app.services.supabase_client.get_supabase_client', lambda: client)
    one = (await dan_lookup.lookup({'source': 'message_cards', 'id': 'p'}, 'u', 'room'))['output']
    assert '27〜29日あたり' in one and '12月13日に作成' in one and 'あるよ！' in one
    listed = (await dan_lookup.lookup({'source': 'message_cards'}, 'u', 'room'))['output']
    assert '27〜29日あたり' in listed and '意味ではない' in listed and 'あるよ！' not in listed
    talk = await dan_lookup.lookup({'source': 'line_talk', 'query': '一成'}, 'u', 'room')
    assert talk['success'] and 'あるよ！' in talk['output']


@pytest.mark.asyncio
async def test_a_forgotten_draft_wakes_its_room_once(store, monkeypatch, tmp_path):
    monkeypatch.setattr(work_continuity, 'DB', tmp_path / 'work.sqlite')
    monkeypatch.setattr(draft_thread, '_waiting_cards', lambda user: [
        {'id': 'p', 'created_at': '2026-12-13T10:11:27+00:00', 'source_room_id': 'room', 'action_data': CARD}])
    noon = MagicMock(); noon.now.return_value = datetime(2026, 12, 22, 12, tzinfo=JST); noon.fromisoformat = datetime.fromisoformat
    monkeypatch.setattr(draft_thread, 'datetime', noon)
    assert await draft_thread.sweep('u') == 'p'
    work = work_continuity.room_work('room')
    assert len(work) == 1 and 'あるよ！' in work[0]['prompt'] and 'WATCH_NO_CHANGE' in work[0]['prompt']
    assert await draft_thread.sweep('u') is None and len(work_continuity.room_work('room')) == 1


def test_a_work_note_carries_its_date(monkeypatch, tmp_path):
    monkeypatch.setattr(work_continuity, 'DB', tmp_path / 'work.sqlite')
    work_continuity.enqueue(key='k', room_id='r', user_id='u', source='conversation', prompt='p', evidence='未送信')
    text = work_continuity.context('r')
    assert '"noted": "' + time.strftime('%Y-%m-%d') in text and '今の状態ではない' in text
