"""No network, no microphone, no dispatch. Requests include split transcript chunks."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from app.services import voice_router, command_job_state, command_center, voice_worker_screen

def job(key, words, **extra):
    return dict(id=key, user_id='owner', origin_room_id='room', room_id='room', state='running',
                created_at='2026-12-12T02:18:00+00:00', updated_at='2026-12-12T02:19:00+00:00',
                draft_context={'session':'call','instruction':words}, task=words, from_call=True, **extra)

def test_send_does_not_steer_video(monkeypatch):
    video = job('video','スヤさんの動画を編集して')
    send = job('send','このまま送ってください')
    rows = [video, send]
    monkeypatch.setattr(command_job_state,'list_owned',lambda *a:rows)
    mock = AsyncMock(return_value={'job':{}})
    monkeypatch.setattr(command_center,'execute',mock)
    def run(words):
        d = NS(history=[dict(role='user',text=words)], began_iso='2026-12-12T02:05:00+00:00')
        r = voice_router.Router('call','owner','room',d,None,lambda *a,**kw:None,{},observe_only=True)
        r.reply = AsyncMock()
        r.to_chat_dan = AsyncMock()
        asyncio.run(r.run('change:job:video','','','d',0))
        return r
    run('早く送れって、だから！早く送\nれや')
    assert mock.call_args.args[0]['job_id']=='send'
    mock.reset_mock()
    rows.pop()
    r = run('メッセージに関しては問題ないので、このまま送ってください')
    mock.assert_not_called()
    assert r.to_chat_dan.call_args.args[1]=='message'
    run('冒頭を短くして。まだ送らないで')
    assert mock.call_args.args[0]['job_id']=='video'

def test_worker_cannot_take_over():
    stage=NS(user_id='owner',version=1,session_id='call',results=[],listening=False,
             dialogue=NS(work_board=True), image='', _live=lambda:'', _apply=lambda *a,**kw: setattr(stage,'image',kw['image']))
    row=job('v','動画を編集', browser_room='b',screen={'url':'/api/v1/files/admin.jpg','at':'2026','browser_room':'b'})
    voice_worker_screen.Follower(stage,'owner','room','2025').update([row])
    assert not stage.image

def test_device_policy():
    from app.services.voice_live import speech_wake
    assert speech_wake('laptop')['wake_policy']['vad_threshold'] > .5
    assert speech_wake('pinebuds') == speech_wake('default') == {}

def test_delivery_without_markdown():
    from app.services.call_work import assemble
    row=job('work','映像を編集して')
    row.update(state='completed',result='動画１\n/api/v1/files/first.mp4\n\n動画２\nhttps://dan.paina.info/api/v1/files/second.mp4\n[もう一度](/api/v1/files/first.mp4)')
    assert assemble('owner','room',dict(session_id='call'),[row],[])[0]['media']==['/api/v1/files/first.mp4','/api/v1/files/second.mp4']


def test_board():
    from app.services.call_work import assemble
    rows=[job('sending','確定した人に送信して'),job('video','動画を仕上げて'),job('outside','別の人の依頼')]
    rows[2]['user_id']='other'
    rows[0].update(state='completed', result='まだ未送信です')
    rows[1].update(result='[画像](/api/v1/files/test.jpg)')
    cards=[dict(type='outbound', user_id='owner',source_room_id='room', id=str(i), status='sent' if i else 'pending',
                created_at='2026-12-12T02:14:00+00:00',action_data={'channel':'line','intent':'面談日時','to_name':str(i)}) for i in range(4)]
    stage={'session_id':'call','began':'2026-12-12T02:05:00+00:00','active':False}
    items=assemble('owner','room',stage,rows,cards)
    assert len(items)==2
    send=next(i for i in items if i['cards'])
    assert len(send['cards'])==4 and send['status']=='送信待ち'
    cards[0]['status']='sent'
    assert next(i for i in assemble('owner','room',stage,rows,cards) if i['cards'])['status']=='完了'


def test_only_the_displayed_confirmation_can_be_accepted(tmp_path,monkeypatch):
    from uuid import uuid4
    import pytest
    from app.api import voicelog_routes as api
    from app.services import command_job_state as state
    from fastapi import HTTPException
    monkeypatch.setattr(state,'ROOT',tmp_path)
    key=str(uuid4())
    row=job(key,'予約の内容を確認して')
    row.update(state='awaiting_confirmation',revision=3,confirmation={'id':'fresh','revision':3,'summary':'候補を確認'})
    state.change(key,lambda _:row)
    monkeypatch.setattr(api,'_get_user',lambda _:NS(user_id='owner'))
    monkeypatch.setattr(api,'ChatService',lambda:NS(get_room=AsyncMock(return_value={'id':'room'})))
    def press(cid,summary):
        return asyncio.run(api.approve_call_work('room', key, NS(headers={'X-Dan-Confirmation':'owner-click'}),
                           api.CallWorkApproval(confirmation_id=cid,summary=summary)))
    for cid,summary in [('old','候補を確認'),('fresh','別の内容')]:
        with pytest.raises(HTTPException):
            press(cid,summary)
        assert state.read(key)['state']=='awaiting_confirmation'
    assert press('fresh','候補を確認')['accepted']
    with pytest.raises(HTTPException):
        press('fresh','候補を確認')


def test_send_destination_is_not_permission():
    from app.services.call_work import wants_send
    for phrase in ('送ってくれてありがとう','もう送れてる？','送信しないで','送っていい？','動画を直して','頼み: 送って\\n本人の答え: やめる'):
        assert not wants_send(phrase)
    for phrase in ('このまま送ってください','早く送れや','メールで返信して'):
        assert wants_send(phrase)


def test_live_workboard_is_scoped_to_the_active_call(tmp_path,monkeypatch):
    from app.services import voice_stage, call_work
    monkeypatch.setattr(voice_stage,'ROOT',tmp_path)
    stage=voice_stage.Stage('room','call',NS(work_board=True),lambda *a,**kw:None,user_id='owner')
    call_work.board_request(stage,'d1','資料を作って')
    read=lambda:call_work.assemble('owner','room',voice_stage.read_state('room'),[],[])
    assert read()[0]['status']=='作業中'
    call_work.board_request(stage,'bg_abcd1234','予定を調べて',lookup=True)
    stage.close()
    call_work.finish_lookup(NS(room_id='room',session_id='call',user_id='owner'),
        NS(id='bg_abcd1234',answer='金曜日の朝'), '完了','確認済み')
    assert next(r for r in read() if r['id']=='bg_abcd1234')['result']=='金曜日の朝'
    call_work.board_request(stage,'d1','資料を作って',status='完了')
    assert not voice_stage.read_state('room')['active']
