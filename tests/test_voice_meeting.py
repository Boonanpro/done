import json

import pytest
from app.services import voice_router, voice_sideband


def choice(value):
    return {'choice': value, 'probabilities': {value: .95}}


def jobs(names):
    return [{'id': f'job-{n}', 'kind': 'job', 'label': name} for n, name in enumerate(names)]


def test_edit_first_of_six_jobs():
    work = jobs(['面談シート', '審査フォーム', '配信文', '動画', '請求書', '契約書'])
    answers = {'route': choice('document'), 'work_0': choice('change')}
    target = voice_router.questions(work, {})['work_0']
    assert '面談シート' in str(target)
    assert voice_router.decide(answers, work)[0] == 'change:job:job-0'


def test_two_edits_are_not_assigned_to_just_one_job():
    work = jobs(['配信文', '動画'])
    answers = {'route': choice('make'), 'work_0': choice('change'), 'work_1': choice('change')}
    assert voice_router.decide(answers, work) == ('other', 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('condition,spoken', [('面談は中村さんの空いているうち一番早い日。', '最初に話した条件で面談フォームの案を作って'),
                                            ('請求書はまだ送らない。', '先に話した条件で請求書の下書きを出して')])
async def test_long_call_original_reaches_normal_worker(monkeypatch, tmp_path, condition, spoken):
    monkeypatch.setattr(voice_sideband, 'FOLLOWUP_ROOT', tmp_path)
    monkeypatch.setattr('app.services.voice_editor.call_editor', lambda room: None)
    d = voice_sideband.Dialogue()
    d.add('user', condition)
    for _ in range(180):
        d.add('assistant', '別の仕事についての会話。' * 20)
        d.add('user', 'その続きです。')
    d.add('assistant', '聞いています。')
    d.add('user', spoken)
    received = []
    async def accept(params, room, user, **kwargs):
        received.append(params['task'])
        return {'accepted': True, 'receipt': {'id': 'meeting-job'}}
    monkeypatch.setattr('app.services.command_center.execute', accept)
    await voice_router.start_chat_dan('owner', 'meeting', d, spoken)
    task, = received
    assert spoken in task.split(voice_router.TRANSCRIPT)[0]
    files = [p for p in tmp_path.rglob('*.json') if str(p) in task]
    assert len(files) == 1
    record = json.loads(files[0].read_text())
    assert record['turns'] == d.history
    assert record['user_id'] == 'owner' and record['room_id'] == 'meeting'
    assert len(task) < 64000 and files[0].stat().st_mode & 0o077 == 0


@pytest.mark.asyncio
async def test_native_delegation_uses_room_worker_for_long_operational_request(monkeypatch, tmp_path):
    from app.services import voice_responses
    monkeypatch.setenv('DAN_VOICE_PLAIN', '1')
    monkeypatch.setenv('DAN_VOICE_ROUTER', '0')
    monkeypatch.setattr(voice_sideband, 'FOLLOWUP_ROOT', tmp_path)
    monkeypatch.setattr('app.services.command_job_state.list_owned', lambda *args: [])
    received = []
    async def accept(params, room, user, **kwargs):
        received.append(params)
        return {'accepted': True, 'receipt': {'id': 'form-job'}}
    monkeypatch.setattr('app.services.command_center.execute', accept)
    turns = [{'role': 'user', 'text': '面談は下書きまで。'},
             {'role': 'assistant', 'text': 'その間の別の会話。' * 9000},
             {'role': 'user', 'text': '最初の条件でフォームを用意して'}]
    out = await voice_responses.run_function('start_work', {'kind':'operate','task':turns[-1]['text']},
                                            'owner', 'meeting', turns)
    assert out['job_id'] == 'form-job'
    item, = received
    assert item['engine'] == 'make'
    from app.services import command_job_state as state, make_job_runner
    from uuid import uuid4
    monkeypatch.setattr(state, 'ROOT', tmp_path / 'jobs')
    job = state.create(str(uuid4()), user_id='owner', room_id='meeting', task=item['task'])
    worker = await make_job_runner.note_request(job)
    saved, = [p for p in tmp_path.rglob('*.json') if str(p) in worker['task']]
    assert json.loads(saved.read_text())['turns'] == turns


def test_meeting_grade_reads_visible_revision_and_the_attachment():
    from scripts.voice_goal_grade import check_draft_with_word
    from pathlib import Path
    rule = json.loads((Path(__file__).parent / 'voice_goals/meeting_draft.json').read_text())['checks'][0]
    old = '面談シートは木曜日の午後。'
    new = '面談シートは金曜日の午前。'
    draft = {'id': 'one', 'status': 'pending', 'body': new, 'docs': [old]}
    run = {'saved_drafts': [draft], 'shown_drafts': [{'at': 10, 'card': {'id': 'one', 'body': old}},
                                                  {'at': 30, 'card': {'id': 'one', 'body': new}}],
           'turns': [{'role': 'owner', 'text': '金曜日の午前に変えて', 'start': 20}]}
    assert not check_draft_with_word(run, rule)['passed']
    draft['docs'] = [new]
    assert check_draft_with_word(run, rule)['passed']
    run['shown_drafts'][-1]['card']['id'] = 'another'
    assert not check_draft_with_word(run, rule)['passed']


@pytest.mark.asyncio
async def test_readback_after_twenty_newer_completions(monkeypatch, tmp_path):
    from uuid import uuid4
    from app.services import command_job_state as state, voice_responses
    monkeypatch.setattr(state, 'ROOT', tmp_path)
    def create(label, **fields):
        return state.create(str(uuid4()), user_id='owner', origin_room_id='meeting', room_id='meeting',
                            task=label, title=label, **fields)['id']
    target = create('面談用紙')
    began = state.now()
    for n in range(21):
        create(str(n), state='completed')
    other = create('動画')
    assert target not in [job['id'] for job in state.list_owned('owner', 'meeting')]
    assert len(state.list_owned('owner', 'meeting', began)) == 23
    async def control(params, room, user):
        return {'job': state.control(params['job_id'], user, room, params['operation'], params['task'])}
    monkeypatch.setattr('app.services.command_center.execute', control)
    out = await voice_responses.run_function('steer_job', {'kind':'update','instruction':'日時を金曜に','job_id':target},
                                            'owner', 'meeting', [])
    assert out['accepted'] and not out['delivered']
    assert state.read(target)['inputs'] == [{'text':'日時を金曜に','revision':1}]
    assert state.read(other)['inputs'] == []
