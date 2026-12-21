"""A correction reaches one job even if the route decision times out."""
import asyncio
import time
from unittest.mock import AsyncMock
import httpx
import pytest

from app.services import voice_router as router, voice_sideband, voice_progress, voice_calls
from app.services import jev_decisions, command_job_runner, command_job_state


@pytest.mark.asyncio
@pytest.mark.parametrize('active', [True, False])
async def test_no_decision_does_not_discard_a_correction(monkeypatch, active):
    calls = []
    d = voice_sideband.Dialogue()
    d.add('user', '明日の撮影に行く新幹線を調べて')
    d.add('assistant', '13時43分に着きます。')
    r = router.Router('s', 'u', 'r', d, AsyncMock(), lambda *a, **kw: None, {}, observe_only=True)
    r.claim_request()
    words = '早すぎる、14時ちょうどか少し過ぎがいい'
    d.add('user', words)
    d.heard_at = 0
    r.judge = AsyncMock()
    r.judge.choose.return_value = dict(available=False, reason='unavailable', elapsed_ms=1750)
    r.running = lambda: [{'id':'train', 'kind':'job', 'label':'新幹線'}] if active else []
    monkeypatch.setattr(router, 'screen_place', lambda d: '')
    monkeypatch.setattr(router, 'split_request', AsyncMock(return_value=[]))
    monkeypatch.setattr('app.services.draft_voice_work.room_context', lambda *a: {})
    async def execute(params, *a, **kw):
        calls.append(params)
        return {'job': {}, 'accepted': True, 'receipt': {'id':'new'}}
    monkeypatch.setattr('app.services.command_center.execute', execute)
    monkeypatch.setattr('app.services.voice_editor.call_editor', lambda room_id: None)
    await r.answer('auto-test', time.monotonic())
    assert len(calls) == 1 and words in calls[0]['task']
    if active:
        assert calls[0]['job_id'] == 'train' and calls[0]['operation'] == 'update'
    else:
        assert calls[0]['action'] == 'work' and '新幹線' in calls[0]['task']


@pytest.mark.asyncio
async def test_later_turns_can_still_route_after_several_timeouts(monkeypatch):
    monkeypatch.setattr(jev_decisions.budget, 'enabled', lambda: True)
    monkeypatch.setattr(jev_decisions.budget, 'reserve', lambda *a: True)
    monkeypatch.setattr(jev_decisions.Decisions, '_credential', AsyncMock(return_value='fixture'))
    monkeypatch.setattr('app.services.job_process.keep_spare', AsyncMock())
    r = router.Router('s','u','r',voice_sideband.Dialogue(), AsyncMock(), lambda *a, **kw: None, {}, observe_only=True)
    r.targets = {}
    r.closed = True
    await r.warm()
    count = 0
    def respond(req):
        nonlocal count
        count += 1
        if count < 5:
            raise httpx.ReadTimeout('fixture')
        return httpx.Response(200,json={'answers':{'q':{'type':'choice','choice':'a','confidence':1,'probabilities':{'a':1,'b':0}}}})
    async with r.judge as judge:
        judge._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        for i in range(5):
            got = await judge.choose({'turn':i}, {'q':{'criteria':{'a':'a','b':'b'}}})
            assert count == i + 1
            assert got['available'] == (i == 4)


@pytest.mark.asyncio
async def test_typed_words_reach_live_once_and_stay_intact(monkeypatch,tmp_path):
    monkeypatch.setattr(voice_calls,'ROOT',tmp_path)
    voice_calls.begin('room','s')
    d = voice_sideband.Dialogue()
    send = AsyncMock(spec=[])
    text = '新幹線の件です。' + 'あ' * 320 + '最後の条件は14時です。'
    voice_calls.deliver('room',text,kind='typed')
    arrived = asyncio.Event()
    task = asyncio.create_task(voice_sideband.chat_feed(send,'room',d,lambda phase,**kw: arrived.set() if phase=='typed_in_call' else None))
    try:
        await asyncio.wait_for(arrived.wait(), 3)
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
    sent = [c.args[0] for c in send.await_args_list]
    assert [t['text'].strip() for t in d.history if t['role']=='user'] == [text]
    assert all(e['type']=='session.commentary.append' for e in sent)
    assert ''.join(e['content'] for e in sent) == f'本人：「{text}」'


def test_finding_followed_by_a_plan():
    for fact in ['前回の撮影予定にも住所がないので、LINEで確認します。','本店は満席だったので、支店を調べます。']:
        assert voice_progress.fact_of('【途中】'+fact) == fact
    for plan in ['13号車3番C席の隣と後ろの空きを確認します。','住所がないか、予定表を確認します。']:
        assert not voice_progress.fact_of('【途中】'+plan)


@pytest.mark.asyncio
async def test_memory_on_new_and_resumed_worker_turn(monkeypatch,tmp_path):
    from app.agent import backend_parity as parity
    from types import SimpleNamespace
    index = tmp_path/'MEMORY.md'
    monkeypatch.setattr(parity,'MEMORY_INDEX',index)
    monkeypatch.setattr(command_job_state,'ROOT',tmp_path)
    monkeypatch.setattr('app.services.parallel_job_runner.room_model',lambda room:'opus')
    monkeypatch.setattr('app.agent.cli_runner._build_reseed_context',lambda *a,**k:'')
    job = '11111111-1111-1111-1111-111111111111'
    command_job_state.create(job,user_id='u',room_id='r',origin_room_id='r',origin_project_id='p',task='頼み',report_message_id='x')
    turns = []
    async def rpc(method,params):
        if method.startswith('thread/'):
            return {'thread':{'id':'t'}}
        turns.append(params['input'][0]['text'])
        return {'turn':{'id':'turn'}}
    owner = SimpleNamespace(logged_in=True,rpc=rpc)
    for n in range(2):
        if n:
            command_job_state.change(job,lambda x:x.update(persistent_thread=True))
        command_job_state.control(job,'u','r','update',f'追加の条件{n}')
        index.write_text(f'着く時刻の確かめ方{n}')
        await command_job_runner._start_parallel_codex(owner,job,{'room_id':'r','user_id':'u'},{'id':'p'},'指示',{})
    assert [t.count(f'追加の条件{i}') for i,t in enumerate(turns)] == [1,1]
    assert '追加の条件0' not in turns[1]
    assert [t.count(f'着く時刻の確かめ方{i}') for i,t in enumerate(turns)] == [1,1]


@pytest.mark.asyncio
async def test_ambiguous_correction_never_goes_to_both_or_starts_a_duplicate():
    r = router.Router('s','u','r',voice_sideband.Dialogue(),AsyncMock(),lambda *a,**kw:None,{},observe_only=True)
    r.running = lambda: [{'kind':'job','id':'a','label':'美容院'},{'kind':'job','id':'b','label':'新幹線'}]
    r.change, r.reply, r.to_chat_dan = AsyncMock(), AsyncMock(), AsyncMock()
    await r.backup('14時がいい','auto-1',time.monotonic())
    r.reply.assert_awaited_once()
    r.change.assert_not_awaited()
    await r.backup('新幹線は14時で','auto-2',time.monotonic())
    assert r.change.await_count == 1 and r.change.await_args.args[0] == 'change:job:b'
    r.to_chat_dan.assert_not_awaited()


@pytest.mark.asyncio
async def test_followup_title_does_not_invent_a_subject_from_the_split_prompt(monkeypatch):
    words = '早すぎる。14時ちょうどか少し過ぎがいい。もう一度選び直して'
    d = voice_sideband.Dialogue()
    d.add('user', '明日の新幹線を選んで')
    d.add('assistant', '13時43分着です')
    d.add('user', words)
    r = router.Router('s','u','r',d,AsyncMock(),lambda *a,**kw:None,{},observe_only=True)
    monkeypatch.setattr(router,'split_request',AsyncMock(return_value=[{'title':'眉毛の時間変更','words':words}]))
    monkeypatch.setattr('app.services.draft_voice_work.room_context',lambda *a:None)
    submit = AsyncMock(return_value={'accepted': True, 'receipt':{'id':'train'}})
    monkeypatch.setattr(router,'start_chat_dan',submit)
    await r.to_chat_dan(words,'work','auto-1',time.monotonic())
    assert '眉毛' not in submit.await_args.kwargs['title'] and '眉毛' not in r.jobs['train']
    assert submit.await_args.args[3] == words


def test_late_punctuation_is_part_of_the_request_even_when_dan_has_started_speaking():
    d = voice_sideband.Dialogue()
    r = router.Router('s','u','r',d,AsyncMock(),lambda *a,**kw:None,{},observe_only=True)
    d.add('user','会議室を選んで')
    r.claim_request()
    d.add('assistant','青の間です')
    d.add('user','参加者が6人に増えたから、選び直して')
    d.add('assistant','6')
    d.add('user','。')
    d.add('assistant','人なら')
    assert r.conversation() == [{'role':'本人','text':'会議室を選んで'}, {'role':'ダン','text':'青の間です'},
                                {'role':'本人','text':'参加者が6人に増えたから、選び直して。'}]
    assert d.history[-1]['text'] == '人なら'
