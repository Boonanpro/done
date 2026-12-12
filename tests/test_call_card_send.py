"""通話で確認済みの案を送る。実際の外部送信は行わない。"""
from types import SimpleNamespace

import pytest

from app.agent.v2.tools import _execute_compose_message as compose
from app.services import command_job_state, outbound_message_service as outbound
from app.services import supabase_client
from tests.test_chat_shapes_answer_to import FakeDB


@pytest.fixture
def call(monkeypatch):
    heard = 'このまま送ってください'
    job = dict(from_call=True, user_id='owner', room_id='room', origin_room_id='room',
               created_at='2026-12-12T02:18:57Z', draft_context={'instruction': heard, 'proposal': 'other'})
    owner = dict(id='spoken', content='🎙 ' + heard, sender_type='human', sender_id='owner',
                 room_id='room', created_at='2026-12-12T02:18:35Z')
    drafts = [dict(id=pid, type='outbound', source_room_id='room', user_id='owner', status='pending',
                   created_at='2026-12-12T02:14:00Z', updated_at='2026-12-12T02:14:00Z',
                   content='ご案内' + pid, action_data={'channel': 'line', 'to': pid})
              for pid in ('A', 'B', 'C', 'other')]
    shown = [dict(room_id='room', sender_type='ai', content=outbound.card_marker(pid),
                  created_at='2026-12-12T02:14:01Z') for pid in 'ABC']
    sb = FakeDB({'dan_proposals': drafts, 'chat_messages': [owner, *shown]})
    cards = {r['id']: r for r in sb.tables['dan_proposals']}
    message = sb.tables['chat_messages'][0]
    monkeypatch.setattr(supabase_client, 'get_supabase_client', lambda: SimpleNamespace(client=sb))
    monkeypatch.setenv('DAN_COMMAND_JOB_ID', 'job')
    monkeypatch.setattr(command_job_state, 'read', lambda _: job)
    service = outbound.OutboundMessageService(sb)
    monkeypatch.setattr(outbound, 'OutboundMessageService', lambda: service)
    notices = []
    monkeypatch.setattr(service, '_post_room_message', lambda room, text: notices.append(text))

    async def run(pid, action='send', **kwargs):
        return await compose(dict(action=action, proposal_id=pid, approval=heard, **kwargs), 'room', 'owner')
    return SimpleNamespace(job=job, cards=cards, message=message, run=run, heard=heard, notices=notices, db=sb)


@pytest.mark.asyncio
async def test_three_reviewed_cards_once_even_when_another_card_is_open(call):
    for pid in 'ABC':
        result = await call.run(pid)
        assert result.get('locked'), result
        assert result['draft']['body'] == 'ご案内' + pid
        assert not (await call.run(pid))['success']
        assert (await call.run(pid, 'mark_sent'))['success']
        assert call.cards[pid]['status'] == 'sent'
    assert len(call.notices) == 3
    assert all(call.cards[pid]['action_data']['sent_by'] == 'dan' for pid in 'ABC')
    assert call.cards['other']['status'] == 'pending'


@pytest.mark.asyncio
async def test_independent_explicit_request(call):
    call.message['content'] = '🎙 田中さんに案内を送信してください'
    call.job['draft_context'].update(instruction='田中さんに案内を送信してください', proposal='B')
    call.cards['B']['action_data']['to'] = '田中さん'
    wrong = await compose(dict(action='send', proposal_id='A', approval='案内を送信してください'), 'room', 'owner')
    assert not wrong['success']
    result = await compose(dict(action='send', proposal_id='B', approval='案内を送信してください'), 'room', 'owner')
    assert result.get('locked'), result
    assert call.cards['B']['status'] == 'sending'


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['changed', 'new', 'foreign', 'denied', 'question', 'hold',
                                  'unrelated', 'internal', 'no_quote', 'pending_mark', 'pending_release'])
async def test_not_authorized(call, case):
    row = call.cards['A']
    if case == 'changed': row['updated_at'] = '2026-12-12T02:18:36Z'
    if case == 'new': row['created_at'] = row['updated_at'] = '2026-12-12T02:18:40Z'
    if case == 'foreign': row['source_room_id'] = 'elsewhere'
    if case == 'unrelated': call.job['draft_context']['instruction'] = '文案を見せて'
    if case == 'internal': call.job['internal_check'] = True
    if case == 'no_quote': call.message['content'] = '🎙 いいね'
    if case in ('denied', 'question', 'hold'):
        text = call.heard + dict(denied='。やっぱり送らないで', question='と言った？', hold='、いや待って')[case]
        call.message['content'] = '🎙 ' + text
        call.job['draft_context']['instruction'] = text
    action = dict(pending_mark='mark_sent', pending_release='release').get(case, 'send')
    assert not (await call.run('A', action))['success']
    assert not call.notices and row['status'] == 'pending'


@pytest.mark.asyncio
async def test_unshown_and_unclaimed_do_not_send(call):
    assert not (await call.run('other'))['success']
    assert (await call.run('B'))['locked']
    call.cards['B']['action_data']['voice_job_id'] = 'different-job'
    for action in ('mark_sent', 'release'):
        assert not (await call.run('B', action))['success']
    assert call.cards['B']['status'] == 'sending'
    assert not call.notices


@pytest.mark.asyncio
async def test_approval_after_interruption_and_changed_focus(call):
    words = 'もう送信してって言ってるのに、送信できてないので、直しつつちゃんと送信してください'
    call.job['draft_context']['instruction'] = '何も言ってないです\n' + words.replace('、', '、\n')
    call.message['content'] = '🎙 ' + words
    request = dict(action='send', proposal_id='A', approval='直しつつちゃんと送信してください')
    assert (await compose(request, 'room', 'owner'))['locked']
    assert (await call.run('A', 'release'))['success']
    assert call.cards['A']['status'] == 'pending'
    assert 'voice_job_id' not in call.cards['A']['action_data']


def test_voice_handoff_includes_send_request_and_scope(tmp_path, monkeypatch):
    from app.services import draft_voice_work, voice_responses, prompt_store
    monkeypatch.setenv('DAN_PROMPTS_DIR', str(tmp_path / 'prompts'))
    prompt_store._cache.clear()
    try:
        note = draft_voice_work.context_note({'proposal': 'other'})
        assert 'other' in note and 'action="send"' in note and 'approval=' in note
        assert '開いているカードが別の相手なら対象に含めない' in note
        assert '送信は本人が送信案カード' not in voice_responses.INSTRUCTIONS
        assert 'このまま送って' in voice_responses.INSTRUCTIONS
    finally:
        prompt_store._cache.clear()


@pytest.mark.asyncio
async def test_delivery_question_during_group_delivery(call, monkeypatch):
    # The owner asks about progress after authorizing the visible set.
    from tests.test_chat_shapes_answer_to import _Query
    monkeypatch.setattr(_Query, 'gt', lambda self, key, value: self, raising=False)
    call.job['id'] = 'job'
    later = dict(call.message, id='question', created_at='2026-12-12T02:22:14Z',
                 content='🎙 全員に送れた？それともまだ送ってない人がいる？それだけ教えて')
    call.db.tables['chat_messages'].insert(0, later)
    assert (await call.run('A'))['locked']
    assert (await call.run('A', 'mark_sent'))['success']
    assert (await call.run('B'))['locked']
    later['content'] = 'まだ送ってない人がいる？残りは送らないで'
    assert not (await call.run('C'))['success']
    later['content'] = '今何時？'
    call.cards['A']['action_data']['voice_job_id'] = 'different-job'
    assert not (await call.run('C'))['success']
