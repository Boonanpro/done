"""Only a final Stop that passes is delivered to the room; earlier drafts never are."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
DELIVERY = '締切後の案内は、提出した57人と未提出137人に届きました。'
RATE = 'イツキの成約率は、提出625人のうち購入93人で14.9%です。'
PROMISE = '配信の結果は後ほど確認します。'
UPDATE = '12/9の配信結果を確認する予約を入れました。'


@pytest.fixture(params=['claude', 'codex'])
def conversation(tmp_path, request):
    backend = request.param
    transcript = tmp_path / 'chat.jsonl'
    hook = ROOT / 'scripts/hook_reply_check.py'
    env = {**os.environ, 'DAN_ROOM_ID': '', 'DAN_REPLY_CHECK_DIR': str(tmp_path / 'checks'),
           'DAN_PROMPTS_DIR': str(tmp_path / 'prompts')}
    if backend == 'codex':
        settings = tmp_path / 'settings.json'
        settings.write_text(json.dumps({'hooks': {'Stop': [{'hooks': [{'type': 'command',
                            'command': f'"{sys.executable}" "{hook}"'}]}]}}))
        env['DAN_HOOK_SETTINGS'] = str(settings)
        hook = ROOT / 'scripts/codex_hook_bridge.py'

    parts = []
    delivered = []

    def append(role, text, meta=False):
        if backend == 'claude':
            row = {'type': role, 'isMeta': meta, 'message': {'role': role, 'content': text}}
        else:
            row = {'type': 'response_item', 'payload': {'type': 'message', 'role': role,
                   'content': [{'type': 'output_text' if role == 'assistant' else 'input_text', 'text': text}]}}
        with transcript.open('a') as f:
            f.write(json.dumps(row) + '\n')

    def stop(text, active):
        from app.agent.reply_text import resolve_reply
        parts.append(text)
        append('assistant', text)
        payload = {'hook_event_name': 'Stop', 'transcript_path': str(transcript), 'session_id': 'room',
                   'last_assistant_message': text, 'stop_hook_active': active}
        proc = subprocess.run([sys.executable, str(hook)], env=env, input=json.dumps(payload),
                              text=True, capture_output=True, check=True)
        if proc.stdout:
            feedback = json.loads(proc.stdout)
            assert feedback['decision'] == 'block'
            append('user' if backend == 'claude' else 'developer', 'Stop hook feedback:\n' + feedback['reason'], meta=True)
            return feedback['reason']
        delivered.append(resolve_reply(text, parts))
        return ''

    return append, stop, delivered


@pytest.mark.parametrize('supplement', [UPDATE, UPDATE + 'さっきの返事のとおり全部終わっています。'])
def test_room_receives_both_answers_and_the_followup_once(conversation, supplement):
    append, stop, delivered = conversation
    append('user', '配信は終わった？ 審査を出した人の成約率は？')
    assert stop('\n\n'.join([DELIVERY, PROMISE, RATE]), False)
    assert stop(supplement, True), 'the room would receive only the supplement'
    if 'さっきの返事' in supplement:
        assert stop('REPLY_UNCHANGED', True)
    full = '\n\n'.join([DELIVERY, RATE, UPDATE])
    assert not stop(full, True)
    assert delivered == [full]
    # Same room, new question, even if another hook asks for a continuation.
    append('user', '次の配信はいつ？')
    assert not stop('12月9日です。', True)


def test_correction_after_further_work_and_an_unrelated_turn(conversation):
    append, stop, delivered = conversation
    append('user', '会場の利用料と予約日は？')
    price = '利用料は5,000円です。'
    date = '予約日は木曜日です。'
    full = '税込の利用料は5,500円です。' + date
    assert stop(price + date + '明細は後ほど確認します。', False)
    assert stop(full, True)  # A real correction needs no copy of the superseded price.
    assert not stop('REPLY_UNCHANGED', True)
    assert delivered == [full]

    append('user', '昨日の来場人数も調べて。')
    assert stop('来場者は80人です。日別の人数は後ほど確認します。', False)
    append('user', 'もう人数はいいよ、閉館は何時？')
    assert not stop('閉館は18時です。', True)  # The interrupted draft belongs to the previous ask.
    assert delivered[-1] == '閉館は18時です。'
