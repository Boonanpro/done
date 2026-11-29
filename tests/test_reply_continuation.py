"""A progress claim cannot end either room backend, including after a different hook blocks."""
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from reply_continuation import backed, clauses


@pytest.mark.parametrize('backend', ['claude', 'codex'])
def test_final_reply_requires_a_live_job_for_this_subject(tmp_path, backend):
    title = '動画の画質確認'
    promise = title + 'は、いま裏で進めています。終わったら結果をまとめて返します。'
    room = 'test-room'
    env = {**os.environ, 'DAN_ROOM_ID': room, 'DAN_COMMAND_JOB_ROOT': str(tmp_path / 'jobs'),
           'DAN_REPLY_CHECK_DIR': str(tmp_path / 'reply'), 'DAN_WORK_DB': str(tmp_path / 'work.db')}
    jobs = Path(env['DAN_COMMAND_JOB_ROOT'])
    jobs.mkdir()
    hook = ROOT / 'scripts/hook_reply_check.py'
    transcript = tmp_path / 'session.jsonl'
    if backend == 'claude':
        row = {'type': 'assistant', 'message': {'role': 'assistant', 'content': promise}}
    else:
        row = {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': promise}]}}
        settings = tmp_path / 'settings.json'
        settings.write_text(json.dumps({'hooks': {'Stop': [{'hooks': [{'type': 'command',
                            'command': f'"{sys.executable}" "{hook}"'}]}]}}))
        env['DAN_HOOK_SETTINGS'] = str(settings)
        hook = ROOT / 'scripts/codex_hook_bridge.py'
    transcript.write_text(json.dumps(row))
    payload = {'hook_event_name': 'Stop', 'transcript_path': str(transcript),
               'stop_hook_active': True, 'last_assistant_message': 'REPLY_UNCHANGED'}

    def stopped():
        result = subprocess.run([sys.executable, str(hook)], env=env, input=json.dumps(payload),
                                capture_output=True, text=True, check=True)
        return bool(result.stdout and json.loads(result.stdout)['decision'] == 'block')

    assert stopped()
    assert stopped()  # Repeating the keep marker cannot approve an unsupported promise.
    job_id = str(uuid4())
    job = {'id': job_id, 'room_id': room, 'engine': 'parallel', 'title': title, 'state': 'running'}
    record = jobs / (job_id + '.json')
    for override in [{'title': '別の調査'}, {'room_id': 'other'}, {'state': 'failed'},
                     {'state': 'cancelled'}, {'state': 'completed'}, {'quiet': True}]:
        record.write_text(json.dumps({**job, **override}))
        assert stopped()
    record.write_text(json.dumps(job))
    assert not stopped()
    env['DAN_COMMAND_JOB_ID'] = job_id
    assert stopped()  # A worker cannot hand work off to itself.
    payload['last_assistant_message'] = '画質を確認しました。横幅は1920ピクセルです。'
    assert not stopped()


def test_pending_wake_only_backs_its_own_future_delivery(tmp_path, monkeypatch):
    from app.services import command_job_state, followups, work_continuity
    monkeypatch.setattr(command_job_state, 'ROOT', tmp_path / 'jobs')
    monkeypatch.setattr(work_continuity, 'DB', tmp_path / 'work.sqlite')
    calls = []
    def watches(room):
        calls.append(room)
        return [{'plain_note': '航空券の空席を確認する', 'status': 'pending'}]
    monkeypatch.setattr(followups, 'list_watches', watches)
    assert backed(clauses('「航空券の空席」は後ほど確認します。'), 'r')
    assert not backed(clauses('「商品の在庫」は後ほど確認します。'), 'r')
    assert not backed(clauses('「航空券の空席」をいま調べています。'), 'r')
    assert calls == ['r', 'r']
    work_continuity.enqueue(key='key', room_id='r', user_id='u', source='commitment',
                            prompt='映画を比較する', goal='映画の比較')
    assert backed(clauses('映画の比較は後で出します。'), 'r')
    work_continuity.checkpoint('key', 'r', status='blocked', evidence='情報不足', next_step='返事待ち')
    assert not backed(clauses('映画の比較は後で出します。'), 'r')


def test_reports_and_requests_for_input_do_not_claim_a_handoff():
    for text in ['「いま調べています」で終わる件を直しました。', 'メーカーが現在調べています。',
                 '許可をいただければ後で送ります。', '調査結果をまとめました。']:
        assert not clauses(text)
    for text in ['資料は後で出します。', '作業中です。', '商品はあとでお送りします。',
                 '集客方法は、いま調べています。結果が揃ったら、まとめて返します。']:
        assert clauses(text)
