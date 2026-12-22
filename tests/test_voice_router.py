"""The call's requests routed by Jev (voice_router, 2026-11-05). In the owner's 0:59 call a salon's free slots went to
the short web lookup three times and came back 「確認できなかった」; 「今どういう状況？」 took a 6 s backend round and was
answered twice. Here: where each request goes, what the call hears, and what it does not."""
import asyncio
import io
import json
import re
import time
from types import SimpleNamespace

import pytest

from app.services import voice_router, voice_lookup
from app.services.voice_sideband import Dialogue


@pytest.fixture(autouse=True)
def router_on(monkeypatch):
    monkeypatch.setattr('app.services.voice_editor.call_editor', lambda room_id: None)   # no room is a work's room here
    monkeypatch.setenv('DAN_VOICE_ROUTER', '1')
    monkeypatch.setenv('DAN_VOICE_PLAIN', '1')
    monkeypatch.delenv('DAN_VOICE_BACKGROUND', raising=False)


def answer(choice, p, kind='choice'):
    return {'type': kind, 'choice': choice, 'probabilities': {choice: p}, 'confidence': p}


class Judge:
    """Jev's answers given in order; the state and questions it was asked are kept."""
    def __init__(self, *answers, available=True):
        self.answers, self.available, self.asked = list(answers), available, []

    async def choose(self, state, questions, *, model="jev-latest"):
        self.asked.append((state, questions))
        if not self.available:
            return {'available': False, 'elapsed_ms': 1}
        return {'available': True, 'answers': self.answers.pop(0), 'elapsed_ms': 150}

    async def __aexit__(self, *a):
        return None


def router(monkeypatch, judge, *, jobs=(), backend=None, said=('尼崎駅の近くでプールのあるジムを探して',)):
    sent, log = [], []
    async def send(event): sent.append(event)
    dialogue = Dialogue()
    for text in said:
        dialogue.add('user', text)
    dialogue.heard_at = 0.0
    r = voice_router.Router('s', 'u', 'r', dialogue, send, lambda phase, **f: log.append((phase, f)), {}, backend=backend)
    r.judge = judge
    r.targets = {'X運用室': '/artifacts/x-operation'}
    monkeypatch.setattr('app.services.command_job_state.list_owned', lambda user, room, *scope: list(jobs))
    return r, sent, log


def test_the_session_hands_its_delegations_to_this_server():
    from app.services import voice_live
    config = voice_live.session_config(room_id='r', user_id='u')
    assert config['delegation'] == {'type': 'client', 'acknowledgement_delay_ms': 800}
    assert config['_backend']['model'] and any(t['name'] == 'run_in_background' for t in config['_backend']['tools'])
    # the work's state is not given: it is one of the backend's tools, read when wanted, like the time of day
    assert 'latest work state' not in config['instructions'] and '今の日時、この通話の作業と調べものの今の様子・結果の全文' in config['instructions']


def test_a_word_about_running_work_wins_over_a_new_route():
    running = [{'label': 'しゅんさんとみひろさんの空き', 'kind': 'job', 'id': 'j1'}]
    # 「ホットペッパーで確認するんだって」: as a route it was a new site job; asked about the running work it is its correction
    route, p = voice_router.decide({'route': answer('site', .96), 'work_0': answer('change', .9)}, running)
    assert route == 'change:job:j1'
    route, p = voice_router.decide({'route': answer('other', .4), 'work_0': answer('status', .9)}, running)
    assert route == 'status'
    route, p = voice_router.decide({'route': answer('lookup', .9), 'work_0': answer('new', .9)}, running)
    assert route == 'lookup'
    route, p = voice_router.decide({'route': answer('site', .5)}, [])
    assert route == 'other'   # unsure: the earlier backend decides


@pytest.mark.asyncio
async def test_status_is_answered_at_once_from_the_job_files_as_the_one_thing_said(monkeypatch):
    job = {'id': 'j1', 'state': 'running', 'task': '今回のユーザー発言（原文）:\nしゅんさんとみひろさんの空き' + voice_router.TRANSCRIPT + '…',
           'created_at': '2026-11-05T00:00:00+00:00', 'last_tool': {'name': 'browser', 'action': 'open_target'},
           'last_observation': {'text': 'URL: https://beauty.hotpepper.jp/slnH000000/\nタイトル: LIPPS hair 梅田annex'},
           'events': [{'seq': 1, 'kind': 'progress', 'text': '【途中】みひろさんは6日15:30から予約が入っている', 'at': ''},
                      {'seq': 2, 'kind': 'tool', 'text': 'browser', 'label': 'browser:open_target', 'at': ''}]}
    r, sent, log = router(monkeypatch, Judge({'route': answer('status', .97), 'calendar': answer('other', .9), 'work_0': answer('status', .97)}),
                          jobs=[job], said=['今どういう状況？'])
    await r.answer('del_1', time.monotonic())
    assert [e['type'] for e in sent] == ['session.commentary.append']
    assert sent[0]['delegation_id'] == 'del_1'
    said = sent[0]['content']
    assert 'しゅんさんとみひろさんの空き' in said and 'LIPPS hair 梅田annex' in said and 'みひろさんは6日15:30から' in said
    assert 'browser' not in said and 'open_target' not in said   # no tool names in what is said
    assert ('route_chosen', ) == (log[0][0],) and log[0][1]['route'] == 'status'


@pytest.mark.asyncio
async def test_site_work_goes_to_chat_dan_with_the_calls_transcript(monkeypatch):
    started = []
    async def execute(params, room_id, user_id, voice_handoff=False, internal_check=False):
        started.append((params, voice_handoff, internal_check))
        return {'accepted': True, 'receipt': {'id': 'job-1'}}
    monkeypatch.setattr('app.services.command_center.execute', execute)
    monkeypatch.setattr('app.services.parallel_job_runner.room_model', lambda room: 'opus')
    r, sent, log = router(monkeypatch, Judge({'route': answer('site', .9), 'calendar': answer('other', .9)}),
                          said=['しゅんさんとみひろさんなんですけど', '六日までに両方空いてる時間を、続けて入れられる所で'])
    created = time.monotonic()
    await r.answer('del_2', created)
    params, handoff, internal_check = started[0]
    assert not internal_check
    assert params['engine'] == 'make' and 'model' not in params and handoff
    head, transcript = params['task'].split(voice_router.TRANSCRIPT, 1)
    assert 'しゅんさんとみひろさんなんですけど' in head and '六日までに' in head   # the request said over two turns
    assert '本人: しゅんさんとみひろさんなんですけど' in transcript and '【途中】' in transcript
    # nothing is given: Dan acknowledges it in his own words (2026-12-17, the owner: 「作業中。結果はチャットに届く」は要らない)
    assert not [e for e in sent if e.get('delegation_id') == 'del_2']
    assert [f['spoken'] for p, f in log if p == 'route_answered'] == [False]
    assert r.jobs == {'job-1': voice_router.label_of('しゅんさんとみひろさんなんですけど六日までに両方空いてる時間を、続けて入れられる所で')}


@pytest.mark.asyncio
async def test_past_the_acknowledgement_a_notice_of_work_begun_is_silent(monkeypatch):
    monkeypatch.setattr('app.services.draft_voice_work.room_context', lambda *a: {'session':'s', 'provider':'live', 'room':'r', 'proposal':None})
    async def execute(params, room_id, user_id, voice_handoff=False, internal_check=False, draft_context=None):
        assert draft_context['instruction'] == 'LINEでこすもすさんに送っておいて'
        return {'accepted': True, 'receipt': {'id': 'job-2'}}
    monkeypatch.setattr('app.services.command_center.execute', execute)
    monkeypatch.setattr('app.services.parallel_job_runner.room_model', lambda room: 'opus')
    r, sent, log = router(monkeypatch, Judge({'route': answer('app', .9), 'calendar': answer('other', .9)}), said=['LINEでこすもすさんに送っておいて'])
    await r.answer('del_3', time.monotonic() - 2)   # the speech model was asked for its own 「やっとくね」 already
    assert sent == []


@pytest.mark.asyncio
async def test_a_correction_replaces_the_running_lookup(monkeypatch):
    starts = []
    class Call:
        closed = False
        lookups = {'bg_1': SimpleNamespace(id='bg_1', state='running', label='プールのあるジム', task='頼み: この辺でプールのあるジム', progress=[], started=time.monotonic())}
        def start(self, task, label, replaces=''):
            starts.append((task, label, replaces))
    monkeypatch.setattr(voice_lookup, 'for_call', lambda u, r: Call())
    r, sent, log = router(monkeypatch, Judge({'route': answer('lookup', .9), 'calendar': answer('other', .9), 'work_0': answer('change', .9)}),
                          said=['あまがさきなんですけど俺が住んでるの'])
    await r.answer('del_4', time.monotonic())
    task, label, replaces = starts[0]
    assert replaces == 'bg_1' and 'あまがさき' in task and 'プールのあるジム' in task


@pytest.mark.asyncio
async def test_without_jev_the_words_go_to_the_work_not_to_luna(monkeypatch):
    """12/17: Luna is no longer the fallback. In the salon call Jev did not answer, Luna read the whole call and passed the
    owner's condition to the running work and said so; the speech model got the same news three times in 18 s."""
    calls, handed = [], []
    class Client:
        def __init__(self): self.responses = self
        async def create(self, **kw):
            calls.append(kw)
            return SimpleNamespace(id='resp', output=[], output_text='x')
    monkeypatch.setattr(voice_lookup, '_client', lambda model=None: Client())
    backend = {'model': 'gpt-6-luna', 'instructions': 'i', 'tools': [], 'tool_choice': 'auto', 'parallel_tool_calls': True, 'reasoning': {'effort': 'low'}}
    r, sent, log = router(monkeypatch, Judge(available=False), backend=backend, said=['郵便番号なんだっけ'])
    r.dialogue.prefetch = SimpleNamespace(last_kind=('郵便番号なんだっけ', 'read'))   # what the ear judged while he spoke
    monkeypatch.setattr(r, 'running', lambda: [])
    async def to_chat_dan(words, route, delegation_id, created, carried=''): handed.append(words)
    monkeypatch.setattr(r, 'to_chat_dan', to_chat_dan)
    await r.answer('del_5', time.monotonic())
    assert calls == [] and handed and '郵便番号なんだっけ' in handed[0]
    assert not [e for e in sent if e.get('type') == 'session.commentary.append']   # Dan acknowledges in his own words


@pytest.mark.asyncio
async def test_without_jev_while_one_work_runs_the_words_join_it_silently(monkeypatch):
    changed = []
    r, sent, log = router(monkeypatch, Judge(available=False), said=['明日は名古屋だからその前後は無理'])
    async def flash(text): return 'work'   # no judgement while he spoke: the kind is asked now
    r.dialogue.prefetch = SimpleNamespace(last_kind=None, _flash=flash)
    monkeypatch.setattr(r, 'running', lambda: [{'kind': 'job', 'id': 'job-7', 'label': '美容院'}])
    async def change(route, words, delegation_id, created): changed.append((route, words))
    monkeypatch.setattr(r, 'change', change)
    await r.answer('del_6', time.monotonic())
    assert changed and changed[0][0] == 'change:job:job-7' and '名古屋' in changed[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize('delegation_id', ['del_n', 'auto-n'])
async def test_jev_alone_decides_that_nothing_starts_whoever_asked(monkeypatch, delegation_id):
    """12/18: what the speech model delegated became work even when Jev said none. Now none starts nothing either way,
    and the speech model answers in its own words (nothing is given to it)."""
    started = []
    r, sent, log = router(monkeypatch, Judge({'route': answer('none', .95)}), said=['さっきの1軒目、駅から何分だっけ？'])
    monkeypatch.setattr(r, 'running', lambda: [])
    async def to_chat_dan(*a, **k): started.append(a)
    monkeypatch.setattr(voice_router.Router, 'to_chat_dan', to_chat_dan)
    await r.answer(delegation_id, time.monotonic())
    assert started == []
    assert not [e for e in sent if e.get('type') in ('session.commentary.append', 'conversation.item.create')]


@pytest.mark.asyncio
async def test_a_reply_with_no_one_to_answer_starts_nothing_even_when_delegated(monkeypatch):
    started = []
    r, sent, log = router(monkeypatch, Judge({'route': answer('reply', .9)}), said=['うん'])
    monkeypatch.setattr(r, 'running', lambda: [])
    async def to_chat_dan(*a, **k): started.append(a)
    monkeypatch.setattr(voice_router.Router, 'to_chat_dan', to_chat_dan)
    await r.answer('del_r', time.monotonic())
    assert started == []


@pytest.mark.asyncio
async def test_a_stuck_lookup_goes_to_chat_dan_and_says_nothing(monkeypatch):
    handed = []
    async def start_chat_dan(user_id, room_id, dialogue, words, carried=''):
        handed.append((words, carried))
        return {'accepted': True, 'receipt': {'id': 'job-9'}}
    monkeypatch.setattr(voice_router, 'start_chat_dan', start_chat_dan)
    monkeypatch.setattr(voice_lookup, 'SECONDS', .05)
    class Slow:
        def __init__(self): self.responses = self
        async def create(self, **kw):
            await asyncio.sleep(1)
    monkeypatch.setattr(voice_lookup, '_client', lambda: Slow())
    monkeypatch.setattr(voice_lookup, 'instructions', lambda: 'i')
    monkeypatch.setattr(voice_lookup, 'tools', lambda: [])
    sent = []
    async def send(event): sent.append(event)
    call = voice_lookup.Call('s', 'u', 'r', Dialogue(), send, lambda *a, **k: None)
    lookup, _ = call.start('この通話で本人が今頼んだこと（言葉のまま）: しゅんさんの6日の空き', 'しゅんさんの空き')
    await lookup.task_handle
    assert lookup.state == 'handed_over' and handed[0][0].startswith('しゅんさんの6日の空き')
    assert not [e for e in sent if e['type'] == 'session.commentary.append']   # no 「答えが出なかった」


def test_a_lookup_only_reads_when_the_call_is_routed():
    names = [t['name'] for t in voice_lookup.tools()]
    assert 'hand_over' in names and 'places' in names
    assert not {'browser', 'browser_plan', 'phone', 'dan_tool', 'dan_tool_help', 'show_external_screen'} & set(names)
    assert 'hand_over' in voice_lookup.instructions()


@pytest.mark.asyncio
async def test_a_jobs_steps_are_not_given_and_what_it_marked_for_the_owner_is_told_when_the_call_is_quiet():
    from app.services import voice_sideband, voice_progress
    sent, log = [], []
    async def send(event): sent.append(event)
    clock = [100.0]
    pacer = voice_progress.Pacer(lambda job: '' if job.get('auto_title') else job.get('title', ''), now=lambda: clock[0])
    job = {'id': 'j1', 'state': 'running', 'task': '今回のユーザー発言（原文）:\nはい、押したよ', 'title': '作業', 'auto_title': True, 'events': []}
    events = [{'seq': 1, 'kind': 'tool', 'text': 'browser', 'label': 'browser:open_target'},
              {'seq': 2, 'kind': 'progress', 'text': 'まず入れたか確認してみる'},
              {'seq': 3, 'kind': 'progress', 'text': '【途中】しゅんさんは6日の16時と17時が空いている'}]
    pacer.observe(job, events)
    await voice_sideband.tell_notes(send, pacer, [job], None, lambda phase, **f: log.append(phase))
    assert sent == []   # Dan has just acknowledged it himself
    clock[0] += voice_progress.FIRST_S
    await voice_sideband.tell_notes(send, pacer, [job], None, lambda phase, **f: log.append(phase))
    # one fact, said; no steps, no clock, and no name made of the owner's reply (11/7 12:25)
    assert [(e['type'], e['content']) for e in sent] == [('session.commentary.append', '途中経過: しゅんさんは6日の16時と17時が空いている。')]
    assert log == ['call_given', 'job_finding_spoken']
    pacer.observe(job, events)   # read again by the next tick: not told twice
    clock[0] += voice_progress.GAP_S
    await voice_sideband.tell_notes(send, pacer, [job], None, lambda *a, **k: None)
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_everything_given_to_the_call_may_be_said_as_it_is():
    from app.services import voice_say
    sent = []
    async def send(event): sent.append(event)
    await voice_say.say(send, 'summon', '呼び出した用件: スマホのLINEで認証番号 802227 を入れてください（3分で切れます）')
    assert '8・0・2・2・2・7（6桁）' in sent[-1]['content'] and '3分' in sent[-1]['content']
    await voice_say.say(send, 'result', '「新幹線の予約」が終わった。のぞみ2号は14,320円、15:30発で空席あり（12:25:07）。詳しくは https://smart-ex.jp/x にある。')
    said = sent[-1]['content']
    assert '14320円' in said and '15:30発' in said and '12:25:07' not in said and 'https://' not in said and '・' not in said
    assert all(e['type'] == 'session.commentary.append' for e in sent)
    with pytest.raises(ValueError):
        await voice_say.say(send, 'state', '作業の今: ページを開いている')   # not a kind the call is given
    long = '結果の一文目です。' + '細かい話。' * 200
    await voice_say.say(send, 'result', long)
    assert len(sent[-1]['content']) <= voice_say.SHORT


def test_nothing_else_in_the_plain_call_gives_the_speech_model_anything():
    """The call's one entry (voice_say): the modules of the plain call send nothing to the speech model themselves."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / 'app' / 'services'
    for name in ('voice_router.py', 'voice_lookup.py'):
        assert not re.search(r"session\.(?:thinking|commentary)\.append", (root / name).read_text()), name
    text = (root / 'voice_sideband.py').read_text()
    plain = text[text.index('if plain:'):text.index("material = {'result'")]
    assert 'session.' not in plain


@pytest.mark.asyncio
async def test_the_time_of_day_is_a_tool_not_given(monkeypatch):
    r, sent = router_for(monkeypatch, 'clock')
    r.dialogue.add('user', '今は何時？')
    try:
        await r.answer('d1', time.monotonic())
        assert re.search(r'今は\d+月\d+日（.曜日）の\d+時\d+分。', sent[-1]['content']) and sent[-1]['delegation_id'] == 'd1'
    finally:
        await r.close()


@pytest.mark.asyncio
async def test_a_reply_to_a_summons_goes_to_the_room_that_called_and_starts_no_work(monkeypatch):
    posted, started = [], []
    class Chat:
        async def send_message(self, room, user, text, sender_type=''): posted.append((room, text, sender_type))
    monkeypatch.setattr('app.services.chat_service.ChatService', Chat)
    async def start(*a, **k): started.append(a); return {'accepted': True}
    monkeypatch.setattr(voice_router, 'start_chat_dan', start)
    r, sent = router_for(monkeypatch, 'site', reply=.93)
    r.dialogue.summons.append({'id': 's1', 'room_id': 'calling-room', 'reason': 'LINEの認証番号', 'at': time.monotonic()})
    r.dialogue.add('assistant', '認証番号を入れてください。')
    r.dialogue.add('user', 'はい、押したよ')
    try:
        await r.answer('d1', time.monotonic())
        assert posted == [('calling-room', 'はい、押したよ', 'human')] and not started
        assert sent[-1]['delegation_id'] == 'd1' and '伝えた' in sent[-1]['content']
    finally:
        await r.close()


def router_for(monkeypatch, route, reply=0.0):
    sent = []
    async def send(event): sent.append(event)
    d = Dialogue()
    r = voice_router.Router('s', 'u', 'r', d, send, lambda *a, **k: None, {'dan_words': 0.0})
    class Judge:
        async def choose(self, state, asked, *, model="jev-latest"):
            answers = {'route': answer(route, .95)}
            if reply: answers['reply'] = answer('reply', reply)
            return {'available': True, 'answers': answers, 'elapsed_ms': 1}
        async def __aexit__(self, *a): pass
    r.judge = Judge()
    monkeypatch.setattr(r, 'running', lambda: [])
    return r, sent


@pytest.mark.asyncio
@pytest.mark.parametrize('router', ['0', '1'])
async def test_the_screen_does_not_draw_the_talk_by_itself(monkeypatch, tmp_path, router):
    monkeypatch.setenv('DAN_VOICE_ROUTER', router)
    from app.services import voice_stage
    monkeypatch.setattr(voice_stage, 'ROOT', tmp_path)
    stage = voice_stage.Stage('room-x', 's', Dialogue(), lambda *a, **k: None, user_id='u')
    stage.heard('assistant', 'みひろさんのところで眉毛を整えてから、しゅんさんのところで髪を切る流れがいいと思う。')
    assert stage._timer is None and not stage.listening


def test_a_flat_white_screenshot_is_not_shown(monkeypatch, tmp_path):
    from PIL import Image
    from app.services import voice_screen_media
    monkeypatch.setattr(voice_screen_media, 'ROOT', tmp_path)
    folder = tmp_path / 'room.screens'; folder.mkdir()
    Image.new('RGB', (400, 300), 'white').save(folder / ('a' * 32 + '.png'))
    page = Image.new('RGB', (400, 300), 'white')
    for x in range(0, 400, 20):
        for y in range(0, 300, 3): page.putpixel((x, y), (20, 20, 20))
    page.save(folder / ('b' * 32 + '.png'))
    assert voice_screen_media.blank('/api/v1/voicelog/stage/room/image/' + 'a' * 32 + '.png')
    assert not voice_screen_media.blank('/api/v1/voicelog/stage/room/image/' + 'b' * 32 + '.png')
    assert not voice_screen_media.blank('https://example.com/x.png')   # not judged


@pytest.mark.asyncio
async def test_the_room_gets_no_line_for_a_call_request(monkeypatch):
    from app.services import make_job_runner
    posted, saved = [], {}
    task = '今回のユーザー発言（原文）:\nしゅんさんの空き' + voice_router.TRANSCRIPT + '…:\n本人: …' + voice_router.CALL_JOB_NOTE
    monkeypatch.setattr(make_job_runner.state, 'read', lambda job_id: {'task': task})
    monkeypatch.setattr(make_job_runner.state, 'change', lambda job_id, f: (f(saved), saved)[1])
    class Chat:
        async def send_message(self, room, user, text, sender_type=''): posted.append(text)
    monkeypatch.setattr('app.services.chat_service.ChatService', Chat)
    await make_job_runner.note_request({'id': 'j', 'room_id': 'r', 'user_id': 'u'})
    assert posted == []   # nothing is written in the chat for the owner (「📞 通話からの依頼」, 11/6 and 11/7)
    assert voice_router.TRANSCRIPT in saved['task'] and saved['title'] == 'しゅんさんの空き'


def test_the_routed_follower_comes_back_to_the_work_but_holds_a_page_just_shown():
    from app.services.voice_worker_screen import Follower
    class Stage:
        user_id, room_id, version, image, frame, listening, _last_replace = 'u', 'r', 1, '', '', False, -1e9
        def _live(self): return ''
        def _apply(self, caption, image):
            self.image = image; self.version += 1
    def job(at, url):
        return dict(id='j', user_id='u', origin_room_id='r', state='running', browser_room='w', screen=dict(at=at, url=url, browser_room='w'))
    stage = Stage(); f = Follower(stage, 'u', 'r', '2026-11-05T00:00:00')
    f.update([job('2026-11-05T00:01:00', '/api/v1/files/first.png')]); assert stage.image.endswith('first.png')
    stage._apply('a page the owner asked for', image='/api/v1/files/page.png'); stage._last_replace = time.monotonic()
    f.update([job('2026-11-05T00:02:00', '/api/v1/files/second.png')]); assert stage.image.endswith('page.png')   # held
    stage._last_replace = time.monotonic() - 60
    f.update([job('2026-11-05T00:03:00', '/api/v1/files/third.png')]); assert stage.image.endswith('third.png')   # follows the work again


@pytest.mark.asyncio
@pytest.mark.parametrize('request_parts', [
    None,
    ['オッケー、あー、ちょっと考えてみるから、とりあえず電話切', 'って'],
    ['ダン、通話を切ってください。'],
    ['電話切', 'って'],
    ['電話切った？'],
    ['電話切って', 'って言ったらどうなる？'],
    ['動画の最後を切ってください'],
    ['電話切って', 'ほしくない'],
])
async def test_a_client_delegation_on_the_real_sideband_is_answered_with_its_id(monkeypatch, tmp_path, request_parts):
    """The real sideband loop with a fake socket: the owner's words, then a client delegation; the answer goes back on the
    same connection with the delegation's id, before the acknowledgement delay."""
    import websockets
    from app.services import voice_sideband as S, voice_stage, voice_calls, voice_prefetch, jev_decisions
    monkeypatch.setattr(voice_stage, 'ROOT', tmp_path)
    monkeypatch.setattr(voice_prefetch, 'enabled', lambda: False)
    monkeypatch.setattr(voice_calls, 'begin', lambda *a: None)
    monkeypatch.setattr(voice_calls, 'end', lambda *a: None)
    monkeypatch.setattr(S, 'note', lambda *a, **kw: None)
    async def idle(*a, **k): await asyncio.Event().wait()
    for name in ('job_feed', 'chat_feed', 'finish_call', 'call_log'):
        monkeypatch.setattr(S, name, idle if name.endswith('feed') else (lambda *a, **k: asyncio.sleep(0)))
    monkeypatch.setattr(voice_lookup, 'open_call', lambda *a, **k: SimpleNamespace(router=None, lookups={}, closed=False, close=lambda: None, user_id='u', room_id='r'))
    monkeypatch.setattr(voice_lookup, 'close_call', lambda call: None)
    monkeypatch.setattr('app.services.command_job_state.list_owned', lambda user, room, *scope: [])
    class Jev:
        def __init__(self, *a, **k): pass
        async def choose(self, state, questions, *, model="jev-latest"):
            assert state['conversation'][-1] == {'role': '本人', 'text': '今どうなってる？'}
            return {'available': True, 'elapsed_ms': 150, 'answers': {'route': answer('status', .95), 'calendar': answer('other', .9)}}
        async def __aexit__(self, *a): return None
    monkeypatch.setattr(jev_decisions, 'Decisions', Jev)
    monkeypatch.setattr(voice_router.Router, 'targets_now', lambda self: asyncio.sleep(0, result={}))
    out = []
    class Socket:
        count = 0
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def send(self, text): out.append(json.loads(text))
        async def recv(self):
            self.count += 1
            if request_parts:
                if request_parts == ['電話切', 'って'] and self.count == 3:
                    return json.dumps({'type': 'session.input_transcript.delta', 'delta': 'って'})
                if self.count <= len(request_parts):
                    if request_parts == ['電話切', 'って'] and self.count == 2:
                        return json.dumps({'type': 'session.output_transcript.delta', 'delta': 'うん'})
                    await asyncio.sleep(.03)
                    return json.dumps({'type': 'session.input_transcript.delta', 'delta': request_parts[self.count - 1]})
                # A closed event only comes back in response to a close command.
                for _ in range(35):
                    if any(event['type'] == 'session.close' for event in out):
                        return json.dumps({'type': 'session.closed'})
                    await asyncio.sleep(.02)
                return json.dumps({'type': 'session.closed'})  # end the simulated observation
            if self.count == 1: return json.dumps({'type': 'session.input_transcript.delta', 'delta': '今どうなってる？'})
            if self.count == 2: return json.dumps({'type': 'session.delegation.created', 'delegation': {'id': 'item_x', 'type': 'delegation', 'target': 'client'}})
            for _ in range(60):
                if out: break
                await asyncio.sleep(.05)
            return json.dumps({'type': 'session.closed'})
    monkeypatch.setattr(websockets, 'connect', lambda *a, **kw: Socket())
    if not request_parts:
        monkeypatch.setattr(voice_router, 'TURN_QUIET_S', .3)
    began = time.monotonic()
    await S._run('call-1', 'u', 'r', 'key', True, backend={'model': 'gpt-6-luna', 'instructions': 'i', 'tools': []})
    if request_parts:
        command = ''.join(request_parts).endswith(('電話切って', '通話を切ってください。'))
        assert [e['type'] for e in out] == (['session.close'] if command else [])
        return
    # 12/21: the delegation starts nothing and is not answered; the owner's settled words reach Jev from the ear, and
    # the answer is said on the call
    assert not [e for e in out if e.get('delegation_id') == 'item_x']
    answers = [e for e in out if e['type'] == 'session.commentary.append']
    assert answers and '動いている作業や調べものは無い' in answers[0]['content']


@pytest.mark.asyncio
async def test_words_said_on_after_a_request_are_judged_alone(monkeypatch):
    """No words of Dan between the request and 「今どういう状況？」: the transcript keeps them as one turn. Judged as one,
    the request was started again (backend run 2026-11-05 salon2)."""
    async def execute(params, room_id, user_id, voice_handoff=False, internal_check=False): return {'accepted': True, 'receipt': {'id': 'job-1'}}
    monkeypatch.setattr('app.services.command_center.execute', execute)
    monkeypatch.setattr('app.services.parallel_job_runner.room_model', lambda room: 'astra')
    judge = Judge({'route': answer('site', .9), 'calendar': answer('other', .9)},
                  {'route': answer('status', .9), 'calendar': answer('other', .9), 'work_0': answer('status', .95)})
    job = {'id': 'job-1', 'state': 'running', 'task': '今回のユーザー発言（原文）:\n髪と眉毛の空き', 'created_at': '2026-11-05T00:00:00+00:00', 'events': []}
    r, sent, log = router(monkeypatch, judge, jobs=[job], said=['しゅんさんとみひろさんの両方空いてる時間を探して'])
    await r.answer('d1', time.monotonic())
    r.dialogue.add('user', '今どういう状況？')
    await r.answer('d2', time.monotonic())
    second = judge.asked[1][0]['conversation']
    assert second[-1] == {'role': '本人', 'text': '今どういう状況？'} and second[-2]['text'].startswith('しゅんさん')
    assert [f['route'] for p, f in log if p == 'route_chosen'] == ['site', 'status']
    assert sent[-1]['type'] == 'session.commentary.append' and sent[-1]['delegation_id'] == 'd2' and 'しゅんさんとみひろさん' in sent[-1]['content']


def test_a_long_call_still_fits_in_one_request_to_jev():
    running = [{'label': '作業', 'kind': 'job', 'id': str(i)} for i in range(4)]
    asked = voice_router.questions(running, {f'成果物{i}' * 3: f'「成果物{i}」' for i in range(120)})
    state = {'conversation': [{'role': '本人', 'text': 'あ' * 600}] * 9 + [{'role': '本人', 'text': '今の頼み'}], 'running_work': [], 'screen': ''}
    voice_router.fit(state, asked)
    assert len(json.dumps({'model': 'jev-latest', 'state': state, 'questions': asked}, ensure_ascii=False).encode()) <= 24000
    assert state['conversation'][-1]['text'] == '今の頼み' and 'route' in asked


def test_the_connection_follows_the_model_named_not_the_lookups_model(monkeypatch):
    """2026-11-12 22:14: six requests in one call were refused because gpt-6-luna was sent to DeepSeek."""
    monkeypatch.setattr(voice_lookup, 'MODEL', 'deepseek-v4-pro')
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'k'); monkeypatch.setenv('OPENAI_API_KEY', 'k')
    assert 'deepseek' in str(voice_lookup._client().base_url)
    assert 'deepseek' in str(voice_lookup._client('deepseek-v4-pro').base_url)
    assert 'openai.com' in str(voice_lookup._client('gpt-6-luna').base_url)


def test_notice_of_work_begun_is_never_the_line_dan_says(monkeypatch):
    """2026-11-22: the notice reached the speech model before its own acknowledgement and was said as it was, the same
    sentence every call. 2026-12-17: given silently after it, it was still read out (「今の条件を作業に伝えた」). It is not
    given at all; an answer is still said."""
    sent, log = [], []
    async def send(event): sent.append(event)
    monkeypatch.setattr(voice_router, 'ACK_DELAY_MS', 60)
    async def run():
        r = voice_router.Router('s', 'u', 'r', SimpleNamespace(), send, lambda phase, **f: log.append((phase, f)), {})
        began = time.monotonic()
        await r.reply('d1', began, '作業「台本の直し」は作業の部屋で始まっている。', spoken=False)
        await r.reply('d2', time.monotonic(), '明日は晴れ。')
    asyncio.run(run())
    assert [(e['type'], e['delegation_id']) for e in sent] == [('session.commentary.append', 'd2')]
    assert [f['spoken'] for p, f in log if p == 'route_answered'] == [False, True]


@pytest.mark.asyncio
async def test_board_reports_the_inputs_and_decision_before_and_after_edit(monkeypatch, tmp_path):
    from app.services import prompt_store
    from app.api import voicelog_routes
    from app.services import voice_live
    monkeypatch.setenv('DAN_PROMPTS_DIR', str(tmp_path))
    judged = {'route': answer('work', .75), 'look': answer('look', .75)}
    class Model:
        async def choose(self, state, questions, *, model):
            return {'available': True, 'answers': judged, 'elapsed_ms': 178, 'model': model}

    r, _, _ = router(monkeypatch, Model(), said=('この字幕を大きくして',))
    monkeypatch.setattr(r, 'running', lambda: [])
    monkeypatch.setattr(voicelog_routes, '_get_user', lambda req: SimpleNamespace(user_id='u'))
    monkeypatch.setitem(voice_live._sessions, 's', {'user_id':'u', 'dialogue':r.dialogue})
    first = await r.route()
    # The normal handoff advances the request boundary here. No work is dispatched in this comparison.
    r.mark = (0, len(r.dialogue.history[0]['text']))
    prompt_store.save('call/router-threshold', '0.9', by='owner')
    prompt_store.save('call/router-model', 'jev-1.13.0', by='owner')
    r.dialogue.add('assistant', '続けてどうぞ')
    r.dialogue.add('user', 'この図を小さくして')
    second = await r.route()
    snapshot = await voicelog_routes.live_routing('s', None)
    after, before = [row['decisions'][0] for row in snapshot['turns']]
    assert first[0] == 'work' and before['route'] == '作業（並行作業へ）' and before['look'] is True
    assert before['words'] == 'この字幕を大きくして' and before['ms'] == 178
    assert before['criterion'] and '60%' in before['reason']
    assert second[0] == 'other' and after['route'] == '決めきれず並行作業へ' and after['look'] is False
    assert after['words'] == 'この図を小さくして' and after['model'] == 'jev-1.13.0' and '90%' in after['reason']
    assert not any('routing' in turn for turn in r.dialogue.history)


@pytest.mark.asyncio
@pytest.mark.parametrize("route, words", [
    ("contact", "中村さんから連絡は来てる？"),
    ("rooms", "制作の部屋はどうなってる？"),
])
async def test_call_accepts_a_second_question_before_slow_answer(monkeypatch, route, words):
    release = asyncio.Event()
    received = []
    async def backend(**kwargs):
        received.append(kwargs["input"][0]["content"])
        await release.wait()
        return SimpleNamespace(id="resp", output=[], output_text="最初の質問への答えです。")

    async def read_contacts(*args, **kwargs):
        await release.wait()
        return "連絡の一覧", 1

    monkeypatch.setattr("app.services.contact_read.everything", read_contacts)
    monkeypatch.setattr(voice_lookup, "_client", lambda model: SimpleNamespace(
        responses=SimpleNamespace(create=backend)))
    judge = Judge({"route": answer(route, .99)}, {"route": answer("clock", .99)})
    r, sent, log = router(monkeypatch, judge, backend={"model": "stub"}, said=[words])
    first = asyncio.create_task(r.answer("first", time.monotonic()))
    try:
        async def acknowledgement():   # released after Dan's own acknowledgement, with nothing given
            while not any(p == "route_answered" for p, f in log):
                await asyncio.sleep(.005)
        await asyncio.wait_for(acknowledgement(), 2)
        assert sent == []
        r.dialogue.add("assistant", "うん")
        r.dialogue.add("user", "ところで今何時？")
        await r.answer("second", time.monotonic())
        assert sent[-1]["delegation_id"] == "second" and "今は" in sent[-1]["content"]
        release.set()
        await first
        assert len(received) == 1 and words in received[0] and "ところで今何時" not in received[0]
        assert [(e["delegation_id"], e["content"]) for e in sent[1:]] == [(None, "最初の質問への答えです。")]
    finally:
        release.set()
        await first
        await r.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('route', ['message','lookup','document','make','other'])
async def test_room_receives_spoken_request_with_card_context(monkeypatch, route):
    requests = []
    async def submit(user, room, conversation, words, carried='', *, draft_context, title=''):
        requests.append((room, words, draft_context['proposal']))
        return {'accepted':True,'receipt':{'id':'job'}}
    monkeypatch.setattr(voice_router, 'start_chat_dan', submit)
    monkeypatch.setattr('app.services.draft_voice_work.room_context', lambda *args:{'proposal':'selected'})
    words = '三脚の販売ページと価格を本文に入れて'
    r, sent, _ = router(monkeypatch, Judge({'route':answer(route,.99)}), said=[words])
    await r.run(route, '', '', 'first', time.monotonic())
    assert requests == [(r.room_id, words, 'selected')]
    assert sent == []
    await r.close()


@pytest.mark.asyncio
async def test_work_received_while_routing_stays_with_its_own_request(monkeypatch):
    deciding = asyncio.Event()
    resume = asyncio.Event()
    requests = []
    first = '昨日の録画から撮影用台本を作って。関係する映像もカットしてまとめて。'
    second = '別件の動画の音量を確認して、公開設定を準備して。'
    third = '合否両方の文面、画像とLPも見せて。'

    class PausedJudge(Judge):
        async def choose(self, state, questions, **kwargs):
            if not deciding.is_set():
                deciding.set()
                await resume.wait()
            return {'available': True, 'answers': {'route': answer('make', .99)}, 'elapsed_ms': 1}

    async def submit(user, room, dialogue, words, **kwargs):
        requests.append((words, dialogue.request_words))
        return {'accepted': True, 'receipt': {'id': str(len(requests))}}

    monkeypatch.setattr(voice_router, 'start_chat_dan', submit)
    monkeypatch.setattr('app.services.draft_voice_work.room_context', lambda *args: {'proposal': None})
    r, sent, _ = router(monkeypatch, PausedJudge(), said=[first])
    pending = asyncio.create_task(r.answer('first', time.monotonic()-3))
    try:
        await asyncio.wait_for(deciding.wait(), 3)
        for text in (second, third):
            r.dialogue.add('assistant', '確認するね。')
            r.dialogue.add('user', text)
            await r.answer(text[:2], time.monotonic()-3)
        resume.set()
        await pending
        await r.answer('duplicate', time.monotonic()-3)
        assert sorted(requests) == sorted((s, s) for s in (first, second, third))
    finally:
        resume.set()
        await pending
        await r.close()


@pytest.mark.asyncio
async def test_filler_is_not_an_instruction_to_create_work():
    from app.services import voice_calls
    assert voice_calls.is_chat_answer('承認: 別画面の予約')
    assert not voice_calls.is_chat_answer('添付した資料を見て')
    out = await voice_router.start_chat_dan('fixture', 'fixture', [], 'んうん')
    assert not out['accepted'] and out['no_request']


@pytest.mark.asyncio
async def test_an_answer_dan_started_himself_says_nothing_when_it_has_nothing(monkeypatch):
    # 2026-12-12 11:31: the owner typed in silence; Dan's own 「送れたら短く言うね」 was taken as a promise, the backend
    # had nothing to answer, and the owner heard 「今の頼みにはまだ答えを出せていないよ」.
    import time as _time
    from app.services import voice_router
    from app.services.voice_sideband import Dialogue
    monkeypatch.setattr(voice_router, 'ACK_DELAY_MS', 0)
    dialogue = Dialogue()
    dialogue.add('user', '面談のLINEを送って')
    sent, log = [], []
    async def send(event): sent.append(event)
    router = voice_router.Router('session', 'u', 'r', dialogue, send, lambda phase, **f: log.append(phase), {},
                                 backend={'model': 'gpt-6-luna'}, observe_only=True)
    async def nothing(*args, **kwargs): return '', False
    monkeypatch.setattr(router, '_luna_loop', nothing)
    await router.luna('auto-1', _time.monotonic())
    assert not sent and 'route_answered' not in log
    await router.luna('item_asked', _time.monotonic())     # the owner asked: he is told it found no answer
    assert sent and '答えを出せなかった' in str(sent)


@pytest.mark.asyncio
async def test_routed_end_closes_without_sending_a_spoken_completion(monkeypatch):
    r, sent, _ = router(monkeypatch, None, said=['もう切って'])
    closed = []
    async def close():
        closed.append(True)
    r.end_call = close
    await r.run('end', None, None, 'request', time.monotonic())
    assert closed == [True] and not sent


def test_options_handled_in_the_same_place_count_as_one_choice():
    """12/16 15:52: 「スカイダイブってChatGPTが出した機能ってどういうもの？」 split between lookup and other (both go to chat
    Dan), the top one was 50% under the 60% bar, and the request was taken as undecided. The place was sure."""
    split = {'route': {'type': 'choice', 'choice': 'lookup', 'probabilities': {'lookup': .5, 'other': .4, 'status': .1}}}
    assert voice_router.decide(split, [], .6) == ('lookup', .9)
    # two places really in doubt stay undecided
    doubt = {'route': {'type': 'choice', 'choice': 'work', 'probabilities': {'work': .5, 'status': .45, 'end': .05}}}
    assert voice_router.decide(doubt, [], .6) == ('other', .5)
    # the reading office (contact, rooms) is one place, and not chat Dan's
    assert voice_router.destination('contact') == voice_router.destination('rooms') == 'luna'
    assert {voice_router.destination(r) for r in ('work', 'lookup', 'site', 'app', 'make', 'dan', 'document', 'message', 'other')} == {'parallel'}
    assert voice_router.destination('status') != voice_router.destination('clock')


def test_every_option_jev_is_given_has_a_place_that_handles_it():
    """No option may be one the code no longer tells apart (the 12/16 fault) or one it does not handle at all."""
    from app.services import prompt_store
    options = set(prompt_store.parse_sections((prompt_store.SEED / 'call' / 'router-routes.md').read_text(encoding='utf-8')))
    handled = set(voice_router.TO_PARALLEL) | set(voice_router.TO_LUNA) | set(voice_router.TO_SEEK) | {'status', 'clock', 'calendar', 'show', 'end', 'none'}
    assert options <= handled
    places = [voice_router.destination(o) for o in options]
    assert places.count('parallel') == 1 and places.count('luna') == 2 and places.count('seek') == 1


def test_work_goes_to_chat_dan(monkeypatch):
    r, sent, log = router(monkeypatch, Judge(), said=('スカイダイブってどういう機能？',))
    went = []
    async def to_chat_dan(words, route, delegation_id, created, carried=''):
        went.append(route)
    monkeypatch.setattr(r, 'to_chat_dan', to_chat_dan)
    asyncio.run(r.run('work', '', '', 'd', time.monotonic()))
    assert went == ['work']


def test_the_owner_moves_an_option_and_adds_one(monkeypatch):
    """12/17 the owner: 「Jevの選択肢を可視化しよう。必要なら中身を自分で書き換えたり挙動の調整できるようにしたい」. Where each
    option is handled is his file (call/router-places): an option he moves goes there, an option he adds goes where he said."""
    from app.services import prompt_store
    table = {'contact': 'astra', 'quick': 'seek', 'status': 'luna'}
    monkeypatch.setattr(voice_router, 'places', lambda: table)
    monkeypatch.setattr(voice_router, 'route_keys', lambda: ['status', 'contact', 'work', 'quick'])
    assert voice_router.place_of('contact') == 'astra' and voice_router.destination('contact') == 'parallel'
    assert voice_router.place_of('quick') == 'seek' and voice_router.destination('quick') == 'seek'
    assert voice_router.place_of('end') == 'here'          # ending the call cannot be moved
    assert voice_router.place_of('reply') == '' and voice_router.place_of('stop:job:1') == ''
    # the same place counts as one choice with his places too
    split = {'route': {'type': 'choice', 'choice': 'contact', 'probabilities': {'contact': .4, 'work': .35, 'status': .25}}}
    assert voice_router.decide(split, [], .6) == ('contact', .75)
    went = []
    r, sent, log = router(monkeypatch, Judge())
    async def to_chat_dan(words, route, delegation_id, created, carried=''): went.append(('astra', route))
    async def lookup(words, delegation_id, created): went.append(('seek', words))
    async def luna(delegation_id, created, route=None): went.append(('luna', route))
    monkeypatch.setattr(r, 'to_chat_dan', to_chat_dan)
    monkeypatch.setattr(r, 'lookup', lookup)
    monkeypatch.setattr(r, 'luna', luna)
    for route in ('contact', 'quick', 'status'):
        asyncio.run(r.run(route, '', '', 'd', time.monotonic()))
    assert [w[0] for w in went] == ['astra', 'seek', 'luna']
    # the file is checked before it is saved
    assert prompt_store.problems('call/router-places', 'end: astra')
    assert not prompt_store.problems('call/router-places', 'contact: astra\nquick: seek')
    routes = (prompt_store.SEED / 'call' / 'router-routes.md').read_text(encoding='utf-8')
    assert not prompt_store.problems('call/router-routes', routes + '\n\n## tiny\n短い事実の質問')
    assert prompt_store.problems('call/router-routes', routes + '\n\n## lookup\n名前が別の意味')


def test_the_saved_places_send_each_option_where_it_went_before(monkeypatch):
    from app.services import prompt_store
    seed = voice_router.parse_places((prompt_store.SEED / 'call' / 'router-places.md').read_text(encoding='utf-8'))
    options = prompt_store.parse_sections((prompt_store.SEED / 'call' / 'router-routes.md').read_text(encoding='utf-8'))
    assert set(seed) == set(options)
    assert all(seed[k] == voice_router.default_place(k) for k in options)


@pytest.mark.asyncio
async def test_not_a_request_picked_up_by_the_router_starts_nothing(monkeypatch):
    """12/17 test call: 「もしもし、聞こえてる？」 was read as work by the ear and the router started work from it 4 times."""
    started = []
    r, sent, log = router(monkeypatch, Judge({'route': answer('none', .99)}), said=['もしもし、聞こえてる？'])
    async def to_chat_dan(*a, **k): started.append(a)
    monkeypatch.setattr(voice_router.Router, 'to_chat_dan', to_chat_dan)
    await r.answer('auto-1', time.monotonic())
    assert started == []


@pytest.mark.asyncio
async def test_an_answer_picked_up_by_the_router_with_nothing_to_answer_starts_nothing(monkeypatch):
    started = []
    r, sent, log = router(monkeypatch, Judge({'route': answer('reply', .9)}), said=['うん'])
    async def to_chat_dan(*a, **k): started.append(a)
    monkeypatch.setattr(voice_router.Router, 'to_chat_dan', to_chat_dan)
    await r.answer('auto-2', time.monotonic())
    assert started == []


def test_none_is_answered_on_the_call_and_cannot_be_moved():
    assert voice_router.default_place('none') == 'here' and voice_router.allowed_places('none') == ('here',)


def test_several_things_asked_at_once_start_one_named_job_each(monkeypatch):
    """12/18 12:28: eSIM, the salon and brows, a study meeting and a LINE flow went to one job that did them in turn, and
    「勉強会は今日予約して」 then started a second job on the same booking: the first job was named after the eSIM."""
    r, sent, log = router(monkeypatch, Judge(), said=('明日韓国行くからeSIM取って、あと美容院の予約もして',))
    started = []
    async def split(words):
        return [{'title': 'eSIM', 'words': '明日韓国行くからeSIM取って'}, {'title': '美容院の予約', 'words': '美容院の予約もして'}]
    async def start(user_id, room_id, dialogue, words, carried='', *, internal_check=False, draft_context=None, title=''):
        started.append((title, words))
        return {'accepted': True, 'receipt': {'id': f'job-{len(started)}'}}
    monkeypatch.setattr(voice_router, 'split_request', split)
    monkeypatch.setattr(voice_router, 'start_chat_dan', start)
    monkeypatch.setattr('app.services.draft_voice_work.room_context', lambda *a: None)
    asyncio.run(r.to_chat_dan('明日韓国行くからeSIM取って、あと美容院の予約もして', 'work', 'd', time.monotonic()))
    assert [t for t, _ in started] == ['eSIM', '美容院の予約']
    assert '「美容院の予約」は、別の作業が同時に進めている' in started[0][1] and started[0][1].startswith('明日韓国行くからeSIM取って')
    assert r.jobs == {'job-1': 'eSIM', 'job-2': '美容院の予約'}
    assert not [e for e in sent if e.get('type') == 'session.commentary.append']   # Dan acknowledges it himself


def test_one_thing_or_no_answer_from_the_splitter_is_one_job(monkeypatch):
    class Reply:
        def __init__(self, text): self.choices = [SimpleNamespace(message=SimpleNamespace(content=text))]
    def client(answer):
        async def create(**kw):
            if isinstance(answer, Exception): raise answer
            return Reply(answer)
        return lambda model=None: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(voice_router, '_PROMPTS', {**voice_router._PROMPTS, 'SPLIT': lambda: '分ける'})
    monkeypatch.setattr(voice_lookup, '_client', client('{"jobs":[{"title":"焼肉","words":"焼肉屋を2軒探して"}]}'))
    assert asyncio.run(voice_router.split_request('焼肉屋を2軒探して')) == [{'title': '焼肉', 'words': '焼肉屋を2軒探して'}]
    monkeypatch.setattr(voice_lookup, '_client', client(TimeoutError()))
    assert asyncio.run(voice_router.split_request('焼肉屋を2軒探して')) == []
    monkeypatch.setattr(voice_lookup, '_client', client('{"jobs":[{"title":"a","words":"x"},{"title":"b","words":"y"}]}'))
    assert len(asyncio.run(voice_router.split_request('xとy'))) == 2


def test_words_more_likely_about_running_work_go_to_it_not_to_new_work():
    """12/21 15:44: 「冷凍の鯖とか鮭で…」 went on from the ふるさと納税 work running; Jev did not put 「change」 at 60% and a
    second job did the same thing. New work or more for the running one is chosen between the two."""
    running = [{'kind': 'job', 'id': 'j1', 'label': 'ふるさと納税の寄付先', 'about': 'ふるさと納税してなかったんで何円できるんでしたっけ'}]
    answers = {'route': answer('work', .82), 'work_0': {'choice': 'change', 'probabilities': {'change': .5, 'new': .3, 'status': .2}}}
    assert voice_router.route_choice(answers, running, .6)[0] == 'change:job:j1'
    answers['work_0'] = {'choice': 'new', 'probabilities': {'change': .2, 'new': .8}}
    assert voice_router.route_choice(answers, running, .6)[0] == 'work'   # about something else: new work
    answers = {'route': answer('none', .9), 'work_0': {'choice': 'change', 'probabilities': {'change': .55, 'new': .45}}}
    assert voice_router.route_choice(answers, running, .6)[0] == 'none'   # no request: nothing, not a change
    asked = voice_router.questions(running, {})
    assert 'ふるさと納税してなかったんで' in asked['work_0']['instructions']


def test_the_running_work_is_named_by_whole_words_not_transcript_pieces():
    assert voice_router.label_of('あのふるさと納税してなかったん\nで、し\nないといけないんですけど') .startswith('ふるさと納税してなかったんで、しないと')
    assert voice_router.label_of('?、どーんな感じですかね?') == 'どーんな感じですかね?'
    assert voice_router.spoken_text('GPT\nLive 1.2') == 'GPT Live 1.2'


@pytest.mark.asyncio
async def test_a_backchannel_while_work_runs_says_and_starts_nothing(monkeypatch):
    """12/21 test call: every 「うん」 of the owner reached Jev, which read status at 71-79%, and Dan told the status each time."""
    judge = Judge({'route': answer('status', .79)})
    r, sent, log = router(monkeypatch, judge, said=['うん'])
    r.dialogue.history.insert(0, {'role': 'assistant', 'text': '今、食べログで空きを見てるところだよ。'})
    monkeypatch.setattr(r, 'running', lambda: [{'kind': 'job', 'id': 'j', 'label': '焼肉屋'}])
    await r.answer('auto-1', time.monotonic())
    assert not judge.asked and not sent
    r2, sent2, _ = router(monkeypatch, Judge({'route': answer('work', .9)}), said=['うん'])
    r2.dialogue.history.insert(0, {'role': 'assistant', 'text': 'じゃあ尼崎の焼肉屋、探してみようか？'})
    started = []
    async def to_chat_dan(*a, **k): started.append(a)
    monkeypatch.setattr(r2, 'to_chat_dan', to_chat_dan)
    monkeypatch.setattr(r2, 'running', lambda: [])
    await r2.answer('auto-2', time.monotonic())
    assert started   # an answer to Dan's question goes to Jev as before


@pytest.mark.asyncio
async def test_without_jev_words_that_ask_for_nothing_start_nothing(monkeypatch):
    """12/21 test call: Jev did not answer 「ちょっと、静かにしてて」 and a job named after it started."""
    started = []
    r, sent, log = router(monkeypatch, Judge(available=False), said=['ちょっと、静かにしてて'])
    async def flash(text): return 'talk'
    r.dialogue.prefetch = SimpleNamespace(last_kind=None, _flash=flash)
    monkeypatch.setattr(r, 'running', lambda: [{'kind': 'job', 'id': 'job-7', 'label': '焼肉屋'}])
    async def to_chat_dan(*a, **k): started.append(a)
    async def change(*a, **k): started.append(a)
    monkeypatch.setattr(r, 'to_chat_dan', to_chat_dan)
    monkeypatch.setattr(r, 'change', change)
    await r.answer('auto-3', time.monotonic())
    assert started == []


def test_undecided_words_about_running_work_ask_its_status_or_go_to_it():
    running = [{'kind': 'job', 'id': 'j1', 'label': 'ふるさと納税'}]
    split = {'choice': 'status', 'probabilities': {'status': .49, 'work': .45}}
    answers = {'route': split, 'work_0': {'choice': 'status', 'probabilities': {'status': .7, 'change': .2, 'new': .1}}}
    assert voice_router.route_choice(answers, running, .6)[0] == 'status'
    answers['work_0'] = {'choice': 'change', 'probabilities': {'status': .2, 'change': .5, 'new': .3}}
    assert voice_router.route_choice(answers, running, .6)[0] == 'change:job:j1'
    answers['work_0'] = {'choice': 'new', 'probabilities': {'status': .1, 'change': .2, 'new': .7}}
    assert voice_router.route_choice(answers, running, .6)[0] == 'other'   # about something else: Jev undecided as before


def test_a_short_question_goes_to_the_lookup_and_one_about_the_screen_to_astra(monkeypatch):
    """12/22 the owner: 「進めて」. 「今日の天気は」 took Astra 29 s; the lookup settles it in seconds. The lookup reads no
    pictures, so a short question about what is on his screen goes to Astra."""
    went = []
    r, sent, log = router(monkeypatch, Judge(), said=('今日の天気は',))
    async def to_chat_dan(words, route, delegation_id, created, carried=''): went.append('astra')
    async def lookup(words, delegation_id, created): went.append('flash')
    async def read_screen(dialogue, words): return []
    monkeypatch.setattr(r, 'to_chat_dan', to_chat_dan)
    monkeypatch.setattr(r, 'lookup', lookup)
    monkeypatch.setattr(r, 'read_screen', read_screen)
    monkeypatch.setattr(voice_router, 'places', lambda: {})
    for look in (False, True):
        r.look = look
        asyncio.run(r.run('quick', '', '', 'd', time.monotonic()))
    assert went == ['flash', 'astra']
    # unsure between a short question and work: Astra
    doubt = {'route': {'type': 'choice', 'choice': 'quick', 'probabilities': {'quick': .52, 'work': .45}}}
    assert voice_router.decide(doubt, [], .6)[0] == 'other'
