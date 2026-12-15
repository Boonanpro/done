"""Every text the call's speech model is given is recorded with who gave it (「会話の流れ」, 2026-12-15)."""
import asyncio

from app.services import voice_say, voice_sideband


def make_send(rows):
    async def send(event):
        if event.get('type') in voice_sideband.GIVEN_TYPES:
            voice_sideband.given(lambda phase, **f: rows.append((phase, f)), event, __import__('sys')._getframe(1).f_code.co_name)
    return send


def test_say_records_kind_and_caller():
    rows = []
    send = make_send(rows)

    async def reply():   # stands for voice_router.Router.reply
        await voice_say.say(send, 'answer', '今日の予定は19時にきょうすけとご飯です。', None, 'item_1')
    asyncio.run(reply())
    assert rows and rows[0][0] == 'given_text'
    f = rows[0][1]
    assert f['kind'] == 'answer' and f['by'] == 'reply' and f['channel'] == 'commentary' and f['delegation'] is True
    assert 'きょうすけ' in f['text']


def test_direct_send_records_function():
    rows = []
    send = make_send(rows)

    async def job_feed():   # a road that does not go through voice_say
        await send({'type': 'session.commentary.append', 'delegation_id': None, 'content': '結果を1文で伝える。'})
        await send({'type': 'session.input_audio.append', 'audio': ''})
    asyncio.run(job_feed())
    assert len(rows) == 1
    assert rows[0][1]['kind'] == '' and rows[0][1]['by'] == 'job_feed' and rows[0][1]['text'] == '結果を1文で伝える。'
