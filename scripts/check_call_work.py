"""Read a saved meeting, drive /call with a local peer. No call or writes to the API.
Use the original session, work IDs and requested routing, and anonymize the cards before rendering.
Run from a worktree with python scripts/check_call_work.py BASE ROOM --audio-dir PATH.
"""
import argparse
import asyncio
import base64
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
from datetime import datetime, timezone
from playwright.sync_api import sync_playwright
from check_call_plain import INIT, PEER
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import voice_stage, voice_worker_screen, voice_router, call_work, command_job_state as jobs


def replay(room):
    stage = voice_stage.read_state(room)
    assert stage and stage.get('session_id'), 'no saved stage'
    rows = [json.loads(p.read_text()) for p in jobs.ROOT.glob('*.json') if room in p.read_text()]
    rows = [j for j in rows if j.get('origin_room_id')==room and (j.get('draft_context') or {}).get('session')==stage['session_id']]
    video = next(j for j in rows if j.get('screen') and '動画' in call_work.words_for(j))
    sender = next(j for j in rows if call_work.wants_send(call_work.words_for(j)) and j.get('draft_context',{}).get('proposal'))
    live = [dict(video,state='running')]
    user=video['user_id']
    real_stage = NS(user_id=user,version=1,session_id=stage['session_id'],results=[],listening=False,
        dialogue=NS(work_board=True),image='',_live=lambda:'',_apply=lambda *a,**kw:setattr(real_stage,'image',kw['image']))
    follower=voice_worker_screen.Follower(real_stage,user,room,video['created_at'])
    screens=[s for s in voice_stage.stage_file(room).with_suffix('').with_suffix('.screens').glob('*.jpg')
             if s.stat().st_mtime>=datetime.fromisoformat(video['created_at']).timestamp()]
    for s in screens:
        follower.update([dict(live[0],screen=dict(video['screen'],url='/api/v1/voicelog/stage/'+room+'/image/'+s.name))])
        assert not real_stage.image
    assert screens
    requests=[i['text'].partition(': ')[2] for i in video['inputs'] if call_work.wants_send(i['text'])]
    assert requests, 'missing misrouted utterance'
    async def reroute():
        for words in requests:
            d=NS(history=[dict(role='user',text=words)],began_iso=video['created_at'])
            router=voice_router.Router(stage['session_id'],user,room,d,None,lambda *a,**kw:None,{},observe_only=True)
            router.to_chat_dan=AsyncMock()
            router.reply=AsyncMock()
            command=AsyncMock(return_value={'job':{}})
            with patch('app.services.command_job_state.list_owned',return_value=live), patch('app.services.command_center.execute',command):
                await router.run('change:job:'+video['id'],'','','test',0)
                if len(live)==1:
                    command.assert_not_awaited()
                    router.to_chat_dan.assert_awaited_once()
                    live.append(dict(sender,state='running'))
                else:
                    assert command.await_args.args[0]['job_id']==sender['id']
    asyncio.run(reroute())
    print('blocked screens:',len(screens),'redirected:',len(requests))
    # Project only saved times and counts into the synthetic screen.
    from dotenv import load_dotenv
    load_dotenv(Path.home()/'done/.env',override=False)
    board=call_work.snapshot(user,room)
    sent=next(item for item in board['items'] if len(item['cards'])==4)
    assert sent['status']=='完了' and all(c['sent'] for c in sent['cards'])
    print('sent:',[c['sent'][11:19] for c in sent['cards']])
    return sent['cards']


def drive(base, saved, out, device, wav):
    expected='pinebuds' if 'PineBuds' in device else 'laptop'
    phone=expected=='pinebuds'
    now=datetime.now(timezone.utc).isoformat()
    cards=[dict(id='card'+str(i),name='参加者'+chr(65+i)+'さん',sent=None,status='pending') for i in range(4)]
    video=dict(id='video',title='動画の編集',words='２台のカメラを切り替えて、冒頭にダイジェストを入れて',status='作業中',note='３本目を書き出しています',media=[],created=now,updated=now,cards=[],result='')
    send=dict(video,id='send',title='LINE · 面談日時の確定連絡',words='決まった人にこのまま送ってください',cards=cards,note='４件の本文と宛先を確認',status='送信待ち')
    table=dict(video,id='table',title='面談日時の一覧',words='誰に送る必要がある？',note='面談日時が決まった４人です',result='|宛先|日時|\n|---|---|\n|参加者A|12/14 10時|',status='完了')
    items=[video]
    project={'id':'local','title':'Done','room_id':'local','metadata':{'role':'command_center'}}
    started=[]
    def route(r):
        req=r.request
        path=urlsplit(req.url).path
        if path.startswith('/api/') or req.method!='GET':
            data={'accepted':True,'jobs':[],'user':{'id':'local'},'messages':[],'events':[],'models':[],'options':[],'artifacts':[]}
            if path.rstrip('/').endswith('/projects'): data={'projects':[project]}
            elif path.endswith('/projects/local'):data=project
            elif path.endswith('/live/session'):
                started.append(req.post_data_json)
                data={'session':{'id':'local'},'transport':{'sdp':'local'}}
            elif '/voicelog/work/' in path: data={'items':items,'session':'local'}
            elif '/voicelog/stage/' in path: data={'version':1,'active':False,'session_id':'local'}
            elif '/chat/proposals/card' in path:
                card=cards[int(path[-1])]
                data={'id':card['id'],'type':'outbound','status':card['status'],'content':card['name']+'、面談のお申し込みありがとうございます。\n面談の日時が決まりましたので、お知らせします。','action_data':{'to_name':card['name'],'to':card['name'],'channel':'line','revision':1,'sent_at':card['sent']}}
            r.fulfill(json=data)
        elif urlsplit(req.url).netloc==urlsplit(base).netloc:r.continue_()
        else:r.abort()
    with sync_playwright() as pw:
        b=pw.chromium.launch(args=['--mute-audio'])
        page=b.new_page(viewport=({'width':687,'height':492} if phone else {'width':1366,'height':768}),service_workers='block')
        page.route('**/*',route)
        page.route_web_socket('**/*',lambda ws:ws.connect_to_server() if urlsplit(ws.url).netloc==urlsplit(base).netloc and '/_next/' in ws.url else None)
        page.set_default_timeout(9000)
        page.on('pageerror', lambda e: print('page error:',str(e)[:140]))
        page.add_init_script(INIT+PEER+"""
          const capture=navigator.mediaDevices.getUserMedia;
          navigator.mediaDevices.getUserMedia=async c=>{
            const s=await capture(c);Object.defineProperty(s.getAudioTracks()[0],'label',{value:"""+json.dumps(device)+"""});return s;
          };
        """)
        page.goto(base+'/call',wait_until='domcontentloaded')
        page.get_by_role('button',name='ダンに電話する').wait_for(timeout=30000)
        page.get_by_role('button',name='ダンに電話する').click()
        page.wait_for_function('window.remote && window.playingAll()')
        assert started[-1]['work_board'] and started[-1]['microphone']==expected
        assert page.evaluate('window.micConstraints.audio.noiseSuppression && micTrack===sentTracks[0]')
        if wav:
            pcm=subprocess.check_output(['ffmpeg','-loglevel','error','-i',str(wav),'-t','3','-ar','16000','-ac','1','-f','s16le','-'])
            assert any(pcm)
            page.evaluate('b => window.__say(b,16000)',base64.b64encode(pcm).decode())
            assert page.evaluate('window.playingAll()')
        items[:]=[send,video,table]
        page.locator('[data-work-id=send]').click()
        page.wait_for_function("Array.from(document.querySelectorAll('textarea')).filter(t=>t.value.includes('面談のお申し込みありがとうございます')).length===4",timeout=6000)
        assert page.locator('[data-work-id]').count()==3
        page.locator('[data-work-id=table]').click()
        page.locator('table').get_by_text('12/14 10時').wait_for(timeout=4000)
        page.locator('[data-work-id=send]').click()
        for i,c in enumerate(cards): c.update(status='sent',sent=saved[i]['sent'])
        send.update(status='完了',note='4件中4件を送信済み',created=saved[0]['created'],updated=saved[-1]['sent'])
        page.locator('tbody tr').nth(3).wait_for(timeout=6000)
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        page.mouse.move(2,2)
        page.evaluate('document.activeElement.blur()')
        page.screenshot(path=str(out/(expected+'.png')))
        page.get_by_role('button',name='通話を終了',exact=True).first.click()
        video.update(status='完了',note='書き出しが終わりました')
        page.locator('[data-work-id=video]').get_by_text('書き出しが終わりました').wait_for(timeout=8000)
        page.goto(base+'/command-center',wait_until='domcontentloaded')
        page.locator('[data-work-id=video]').get_by_text('書き出しが終わりました').wait_for(timeout=20000)
        print(expected,'pass')
        b.close()


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('base')
    p.add_argument('room')
    p.add_argument('--audio-dir',type=Path)
    a=p.parse_args()
    out=Path('.data/call-work')
    out.mkdir(exist_ok=True,parents=True)
    cards=replay(a.room)
    for device,name in [('Microphone Array','pc-call-live-input.wav'),('PineBuds Pro','whisper-both-ears-fbmic.wav')]:
        drive(a.base,cards,out,device,a.audio_dir/name if a.audio_dir else None)
