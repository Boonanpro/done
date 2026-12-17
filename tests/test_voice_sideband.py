import asyncio
import json

import pytest

from app.services import voice_sideband as S


def test_only_metadata_is_kept_never_words_or_audio():
    kept = S.summary({'type': 'session.delegation.created', 'delegation': {'id': 'dlg_1', 'target': 'client'}, 'request': '郵便番号を確認して', 'audio': 'AAAA'})
    assert kept['event'] == 'session.delegation.created' and kept['delegation_id'] == 'dlg_1' and kept['request_chars'] == 9
    kept = S.summary({'type': 'session.input_transcript.delta', 'delta': 'カード番号は', 'role': 'user'})
    assert 'カード' not in json.dumps(kept, ensure_ascii=False) and kept['delta_chars'] == 6
    kept = S.summary({'type': 'error', 'error': {'type': 'invalid_request_error', 'code': 'x', 'message': 'bad event'}})
    assert kept['error']['message'] == 'bad event'   # why a call ended is worth keeping


def test_switch_and_missing_key_do_nothing(monkeypatch):
    monkeypatch.setenv('DAN_VOICE_SIDEBAND', '0')
    assert S.attach('sess_1', 'u', 'room', 'key', own=True) is False
    monkeypatch.delenv('DAN_VOICE_SIDEBAND')
    assert S.attach('sess_1', 'u', 'room', '', own=True) is False and not S._tasks


def test_consecutive_deltas_of_one_speaker_are_one_turn():
    d = S.Dialogue()
    for role, text in (('user', '郵便'), ('user', '番号は?'), ('assistant', '確認'), ('assistant', 'します'), ('user', 'まだ?')):
        d.add(role, text)
    assert d.recent() == [{'role': 'user', 'text': '郵便番号は?'}, {'role': 'assistant', 'text': '確認します'}, {'role': 'user', 'text': 'まだ?'}]


def test_long_answers_are_cut_at_sentence_ends_under_the_append_limit():
    parts = list(S.chunks('あ'*250+'。'+'い'*250+'。'))
    assert all(len(p) <= S.CHUNK for p in parts) and parts[0].endswith('。') and ''.join(parts) == 'あ'*250+'。'+'い'*250+'。'


@pytest.mark.asyncio
async def test_job_feed_speaks_results_at_once_and_pushes_nothing_else(monkeypatch):
    """Results are spoken the moment they appear. The running work's state is never pushed: the backend reads it with
    job_status when the owner asks (pushing it made the speech model say 「もう少し待って」 unprompted)."""
    monkeypatch.setenv('DAN_VOICE_PLAIN', '0')   # the earlier call: material as thinking, then a cue
    sent, jobs = [], []
    async def send(event): sent.append(event)
    monkeypatch.setattr('app.services.command_job_state.list_owned', lambda u, r, *scope: [dict(j) for j in jobs])
    monkeypatch.setattr(S, 'FEED_SECONDS', .01)
    feed = asyncio.create_task(S.job_feed(send, 'u', 'room', lambda *a, **k: None, '2026-09-22T03:00:00+00:00'))
    try:
        jobs.append({'id': 'job-1', 'task': '今回のユーザー発言（原文）:\n24日の新幹線を取って\n参考の直前会話: ...', 'state': 'running', 'seq': 2, 'created_at': '2026-09-22T03:01:00+00:00',
                     'events': [{'seq': 1, 'kind': 'progress', 'text': '依頼内容を確認しています'}, {'seq': 2, 'kind': 'tool', 'text': 'browser:open_target'}],
                     'current_tool': {'name': 'browser', 'action': 'open_target'}, 'last_observation': {'text': 'URL: https://smart-ex.jp/x\nタイトル: スマートEX'}})
        await asyncio.sleep(.05)
        assert sent == []   # a running job pushes nothing: its state is read on demand (job_status)
        jobs[0].update(seq=3, state='completed', events=jobs[0]['events']+[{'seq': 3, 'kind': 'result', 'text': 'のぞみ2号を予約可能です'}])
        await asyncio.sleep(.05)
        assert all(e['type'] == 'session.thinking.append' for e in sent[:-1])
        assert sent[-1]['type'] == 'session.commentary.append'
        assert 'のぞみ2号' in ''.join(e['content'] for e in sent[:-1])
    finally:
        feed.cancel()


@pytest.mark.asyncio
async def test_job_feed_ignores_work_finished_before_the_call(monkeypatch):
    sent = []
    async def send(event): sent.append(event)
    old = {'id': 'job-0', 'task': '昔の作業', 'state': 'completed', 'seq': 1, 'created_at': '2026-09-21T00:00:00+00:00', 'events': [{'seq': 1, 'kind': 'result', 'text': '済み'}]}
    monkeypatch.setattr('app.services.command_job_state.list_owned', lambda u, r, *scope: [old])
    monkeypatch.setattr(S, 'FEED_SECONDS', .01)
    feed = asyncio.create_task(S.job_feed(send, 'u', 'room', lambda *a, **k: None, '2026-09-22T03:00:00+00:00'))
    await asyncio.sleep(.05); feed.cancel()
    assert sent == []


@pytest.mark.asyncio
async def test_parallel_function_calls_are_answered_together_with_one_response_create(monkeypatch):
    sent, pending = [], {}
    async def send(event): sent.append(event)
    async def fake_run(name, args, user_id, room_id, dialogue, **_): return {'ok': name}
    monkeypatch.setattr('app.services.voice_responses.run_function', fake_run)
    d = S.Dialogue(); rec = lambda *a, **k: None
    for call_id, name in (('c1', 'get_calendar'), ('c2', 'get_saved_information')):
        await S.handle_response_event(send, 's', 'u', 'r', {'type': 'response.event', 'delegation_id': 'd1', 'event': {'type': 'response.output_item.done', 'item': {'type': 'function_call', 'call_id': call_id, 'name': name, 'arguments': '{}'}}}, d, rec, pending)
    assert sent == []   # nothing goes back until the response is complete
    await S.handle_response_event(send, 's', 'u', 'r', {'type': 'response.event', 'delegation_id': 'd1', 'event': {'type': 'response.completed'}}, d, rec, pending)
    assert [e['type'] for e in sent] == ['response.item.create', 'response.item.create', 'response.create']
    assert {e['item']['call_id'] for e in sent[:2]} == {'c1', 'c2'} and pending == {}


@pytest.mark.asyncio
async def test_end_call_closes_immediately_and_only_once(monkeypatch):
    monkeypatch.setattr(S, 'ENDING', {})
    monkeypatch.setattr('app.services.voice_calls.end', lambda *args: None)
    sent, pending = [], {}
    async def send(event): sent.append(event)
    async def fake_run(name, args, user_id, room_id, dialogue, **_): return {'ok': True}
    monkeypatch.setattr('app.services.voice_responses.run_function', fake_run)
    d = S.Dialogue(); rec = lambda *a, **k: None
    await S.handle_response_event(send, 's', 'u', 'r', {'type': 'response.event', 'delegation_id': 'd1', 'event': {'type': 'response.output_item.done', 'item': {'type': 'function_call', 'call_id': 'c1', 'name': 'end_call', 'arguments': '{}'}}}, d, rec, pending)
    await S.handle_response_event(send, 's', 'u', 'r', {'type': 'response.event', 'delegation_id': 'd1', 'event': {'type': 'response.completed'}}, d, rec, pending)
    assert [e['type'] for e in sent] == ['session.close']
    await S.end_session('s', 'r', send, rec, 'owner_words')
    assert [e['type'] for e in sent] == ['session.close']


@pytest.mark.asyncio
async def test_what_the_call_left_undone_becomes_work_reported_in_the_room(monkeypatch):
    """Hung up before Dan answered or handed it on: the call is read once and each thing left is worked on afterwards."""
    started = []
    async def execute(spec, room_id, user_id): started.append((room_id, spec['task'])); return {'accepted': True}
    monkeypatch.setattr('app.services.command_center.execute', execute)
    monkeypatch.setattr('app.services.command_job_state.list_owned', lambda u, r, *scope: [])
    class Model:
        def start(self, *a): self.seen = a
        async def step(self): return {'text': '{"left": [{"task": "来週金曜の朝、新大阪→品川の新幹線の空きを確認する"}]}'}
    monkeypatch.setattr('app.services.api_job_providers.make', lambda model: Model())
    monkeypatch.setattr('app.services.inbox._env', lambda: None)
    turns = [{'role': 'user', 'text': '来週の新幹線見といて。あ、着いた、切るわ'}, {'role': 'assistant', 'text': 'わかった、確認し'}]
    assert await S.after_call('u', 'room-1', turns, '2026-10-01T00:00:00') == ['来週金曜の朝、新大阪→品川の新幹線の空きを確認する']
    assert started[0][0] == 'room-1' and 'チャットに文章で報告' in started[0][1]
    started.clear()
    assert await S.after_call('u', 'room-1', [{'role': 'assistant', 'text': 'もしもし'}], '2026-10-01T00:00:00') == [] and not started


def test_result_scope_keeps_request_and_freezes_received_changes():
    from app.services.command_job_state import event
    job = {'id': 'job-1', 'task': '/some/long/path/' * 15 + 'の案内文を短くする',
           'applied_revision': 1, 'inputs': [{'revision': 1, 'text': '定員20人は残して'}]}
    event(job, 'result', '案内文を短くして保存しました。')
    original = job['events'][0]
    job['applied_revision'] = 2
    job['inputs'].append({'revision': 2, 'text': '参加費は無料にして'})
    material = S.result_material(job, original)
    scope = json.loads(material.split('\n', 1)[1])
    assert scope['original_request'].endswith('の案内文を短くする')
    assert scope['worker_received_revision'] == 1
    assert scope['worker_received_changes'] == [{'revision': 1, 'text': '定員20人は残して'}]
    assert '無料' not in material
    assert scope['verified_result'] == '案内文を短くして保存しました。'
    # A legacy result has unknown scope; never fill it from newer job state.
    legacy = dict(original)
    del legacy['applied_revision']; del legacy['applied_inputs']
    scope = json.loads(S.result_material(job, legacy).split('\n', 1)[1])
    assert scope['worker_received_revision'] is None
    assert scope['worker_received_changes'] is None

@pytest.mark.asyncio
async def test_result_waits_for_new_words_and_decision_then_is_delivered_once(monkeypatch):
    monkeypatch.setenv('DAN_VOICE_PLAIN', '0')   # the server-side wait belongs to the earlier call
    from app.services.voice_turn_intake import TurnIntake
    sent = []
    async def send(event): sent.append(event)
    monkeypatch.setattr(S, 'RESULT_SETTLE_SECONDS', .02)
    d = S.Dialogue(); d.intake = TurnIntake(0)
    d.intake.heard('参加費は無料にして', 100)
    job = {'id': 'job-1', 'task': '短くする', 'state': 'completed', 'seq': 1,
           'created_at': '2026-09-22T03:01:00+00:00',
           'events': [{'seq': 1, 'kind': 'result', 'text': '短くしました'}]}
    monkeypatch.setattr('app.services.command_job_state.list_owned', lambda u, r, *scope: [job])
    monkeypatch.setattr(S, 'FEED_SECONDS', .01)
    feed = asyncio.create_task(S.job_feed(send, 'u', 'room', lambda *a, **k: None,
                                        '2026-09-22T03:00:00+00:00', dialogue=d))
    try:
        await asyncio.sleep(.04)
        assert not sent
        d.intake.begin('d1', 100)
        await asyncio.sleep(.04)
        assert not sent
        d.intake.finish('d1')
        await asyncio.sleep(.05)
        assert sum(e['type'] == 'session.commentary.append' for e in sent) == 1
        await asyncio.sleep(.04)
        assert sum(e['type'] == 'session.commentary.append' for e in sent) == 1
    finally:
        feed.cancel()
        with pytest.raises(asyncio.CancelledError): await feed


def test_result_waits_for_quiet_even_after_conversation_was_handled():
    from app.services.voice_turn_intake import TurnIntake
    d = S.Dialogue(); d.intake = TurnIntake(1.5)
    d.intake.heard('うん', 100)
    d.intake.local_reply_revision = d.intake.revision
    assert not S.result_can_interrupt(d)
    d.intake.changed_at -= 2
    assert S.result_can_interrupt(d)


@pytest.mark.asyncio
async def test_plain_call_is_given_the_result_as_a_fact_and_says_it_itself(monkeypatch):
    """Like ChatGPT's voice (2026-11-03): the result goes in as commentary, which GPT-Live paraphrases and says when it
    fits; no cue on how to word it, and no wait decided by the server."""
    monkeypatch.setenv('DAN_VOICE_PLAIN', '1')
    sent, jobs = [], []
    async def send(event): sent.append(event)
    monkeypatch.setattr('app.services.command_job_state.list_owned', lambda u, r, *scope: [dict(j) for j in jobs])
    monkeypatch.setattr(S, 'FEED_SECONDS', .01)
    feed = asyncio.create_task(S.job_feed(send, 'u', 'room', lambda *a, **k: None, '2026-09-22T03:00:00+00:00'))
    try:
        jobs.append({'id': 'job-1', 'task': '作業への引継ぎ:\n24日の新幹線を調べて\n参考の直前会話: ...', 'state': 'completed', 'seq': 1,
                     'created_at': '2026-09-22T03:01:00+00:00', 'events': [{'seq': 1, 'kind': 'result', 'text': '## 結果\n- のぞみ2号は14,320円で空席あり'}]})
        await asyncio.sleep(.05)
        assert [e['type'] for e in sent] == ['session.commentary.append']
        said = sent[0]['content']
        assert said.startswith('作業結果。') and 'のぞみ2号は14320円で空席あり' in said   # a job not named yet is not named
        assert not any(w in said for w in ('伝える', 'ください', '##', '- '))
        # the whole short report, its question too (12/17 20:45: cut to two sentences, 「予約していい？」 was dropped)
        jobs.append({'id': 'job-3', 'task': '新幹線', 'state': 'completed', 'seq': 1, 'created_at': '2026-09-22T03:01:30+00:00',
                     'events': [{'seq': 1, 'kind': 'result', 'text': '最寄りは川名駅だよ。のぞみ400号なら、[御器所で乗り換えて川名駅に14:46着](https://www.google.com/maps/dir/?api=1)、'
                                 '[そこから徒歩9分](https://www.homes.co.jp/x/)で14:55ごろに着くよ。\n\n明日の行きの窓側、6,480円で予約していい？\n\n[スマートEXで見る](https://smart-ex.jp/)'}]})
        await asyncio.sleep(.05)
        said = sent.pop()['content']
        assert '徒歩9分' in said and said.endswith('6480円で予約していい？') and '[' not in said and 'http' not in said
        jobs.append({'id': 'job-2', 'task': '資料を作って', 'title': '提案資料づくり', 'state': 'completed', 'seq': 1, 'created_at': '2026-09-22T03:02:00+00:00',
                     'events': [{'seq': 1, 'kind': 'result', 'text': '資料を作りました。' + 'くわしい説明。' * 120}]})
        await asyncio.sleep(.05)
        later = sent[1:]
        # a long report: its start only, said; the whole is read when wanted (voice_router 'status'), never given silently
        assert [e['type'] for e in later] == ['session.commentary.append'] and len(later[0]['content']) <= 300
        assert later[0]['content'].startswith('「提案資料づくり」の結果。資料を作りました。')
    finally:
        feed.cancel()


def test_plain_text_drops_chat_formatting():
    from app.services.voice_plain import plain_text
    assert plain_text('## 見出し\n- **太字**の点\n| a | b |\n|---|---|\n1. 番号') == '見出し\n太字の点\na 、 b\n番号'
