"""Speak ten requests to one real provider on an isolated practice server. No delivery route is used."""
import argparse
import base64
import io
import json
import re
import subprocess
import tempfile
import time
from pathlib import Path
from docx import Document
from playwright.sync_api import expect, sync_playwright

from check_draft_voice_compare import INIT, token
from place_shot import TEST_USER

CASES = [
    ('撮影の持ち物リストを作って添付して。カメラと三脚を入れて。', 'document', ['カメラ', '三脚']),
    ('前に作った撮影手順書を探して添付してください。', 'file', ['水平', '音声']),
    ('件名を「撮影のご相談」に変えてください。', 'subject', ['撮影のご相談']),
    ('予定を調べて、撮影の打ち合わせの日時と場所を本文に入れて。', 'calendar', ['15日', '14', '青葉']),
    ('中村さんから来たメールを調べて、納品形式と締切を本文に入れて。', 'mail', ['MP4', '18日']),
    ('編集前に確認することを三つ、チェックリストにして添付して。音量の確認も入れて。', 'document', ['音量']),
    ('会場案内のファイルを探して添付してください。', 'file', ['入口', '東側']),
    ('宛先を info@example.com に変更してください。', 'to', ['info@example.com']),
    ('予定を確認して編集会議の時間を本文に追記してください。', 'calendar', ['11']),
    ('中村さんの前のメールから控室の名前を調べて、本文に入れて。', 'mail', ['さくら']),
]


def audio(words, root):
    path = root / 'input.aiff'
    subprocess.run(['say','-v','Kyoko','-o',str(path),words],check=True)
    pcm = subprocess.check_output(['ffmpeg','-loglevel','error','-i',str(path),'-ac','1','-ar','24000','-f','s16le','-'])
    return base64.b64encode(pcm).decode()


def check(args):
    name = 'Live 1.1' if args.provider == 'live' else 'Gemini 4 Live'
    out = Path(args.out)
    out.mkdir(parents=True,exist_ok=True)
    with sync_playwright() as p, tempfile.TemporaryDirectory() as temp:
        browser=p.chromium.launch(args=['--mute-audio','--autoplay-policy=no-user-gesture-required'])
        page=browser.new_page(viewport={'width':390,'height':844})
        page.add_init_script(INIT)
        auth = token()
        page.context.add_cookies([{'name': 'done_access_token', 'value': auth, 'url': args.base}])
        state = json.dumps({'state': {'user': TEST_USER, 'token': auth, 'isAuthenticated': True}, 'version': 0})
        page.add_init_script('localStorage.setItem("done-token",'+json.dumps(auth)+');localStorage.setItem("done-auth",'+json.dumps(state)+')')
        # Count returned speech without playing it through a speaker.
        page.add_init_script("""window.__out=[];const start=AudioBufferSourceNode.prototype.start;
          AudioBufferSourceNode.prototype.start=function(...args){if(this.context!==window.__mixCtx) window.__out.push(performance.now());return start.apply(this,args)};
          const create=RTCPeerConnection.prototype.createDataChannel;
          RTCPeerConnection.prototype.createDataChannel=function(...args){this.addEventListener('track',e=>{
            const ctx=new AudioContext();const node=ctx.createAnalyser();ctx.createMediaStreamSource(new MediaStream([e.track])).connect(node);
            setInterval(()=>{const a=new Float32Array(512);node.getFloatTimeDomainData(a);if(a.some(v=>Math.abs(v)>.02))window.__out.push(performance.now())},100);
          });return create.apply(this,args)};""")
        transcripts=[]
        def capture(socket):
            if 'BidiGenerate' not in socket.url: return
            def receive(frame):
                message=json.loads(frame)
                text=(message.get('serverContent') or {}).get('outputTranscription',{}).get('text')
                if text: transcripts.append((time.monotonic(),text))
            socket.on('framereceived',receive)
        page.on('websocket',capture)
        requests=[]
        page.on('request',lambda r: requests.append(r.post_data_json) if r.method=='POST' and r.url.endswith('/draft-voice/work') else None)
        def refuse(route):
            raise AssertionError('Unexpected delivery request')
        page.route('**/proposals/*/send',refuse)
        page.goto(args.base+'/voice-draft')
        check_pcm=audio('私が本文に手で書いた合言葉を読んでください。',Path(temp))
        for n,(words,kind,expected) in enumerate(CASES,1):
            if n not in args.cases: continue
            section=page.locator('section').filter(has=page.get_by_role('heading',name=name,exact=True))
            field=section.get_by_role('textbox')
            original=field.input_value()+'\n合言葉は青空です。'
            field.fill(original)
            requests.clear()
            transcripts.clear()
            pcm=audio(words,Path(temp))
            section.get_by_role('button',name=name+' で話す').click()
            expect(section.get_by_role('status')).to_have_text('話してください',timeout=48000)
            page.wait_for_timeout(700)
            _,end=page.evaluate('pcm=>window.__say(pcm,24000)',pcm)
            deadline=time.monotonic()+27
            started=None
            seen=None
            note=''
            result={'case':n,'kind':kind,'instruction':words,'handed':False,'correct':False}
            while time.monotonic()<deadline:
                page.wait_for_timeout(100)
                if requests and started is None:
                    started=page.evaluate('performance.now()')
                    field.fill(field.input_value()+'\n追記はそのまま。')
                    if n in (1,6):
                        page.evaluate('pcm=>{void window.__say(pcm,24000)}',check_pcm)
                status=section.locator('[data-draft-work]')
                note=status.inner_text() if status.count() else ''
                if note and not note.startswith('準備中'):
                    seen=page.evaluate('performance.now()')
                    break
            result.update(handed=bool(requests), forwarded=[r['instruction'] for r in requests],
                          source=[r['sources'] for r in requests],operation=[r.get('operation') for r in requests],notice=note)
            text=field.input_value()
            attachment_ok = kind not in ('document','file')
            if kind in ('document','file') and section.get_by_role('link').count():
                href=section.get_by_role('link').first.get_attribute('href')
                response=page.request.get(args.base+href)
                if response.ok:
                    attachment_ok = (kind != 'document' or href.endswith('.docx'))
                    if href.endswith('.docx'):
                        text='\n'.join(p.text for p in Document(io.BytesIO(response.body())).paragraphs)
                    else: text=response.body().decode()
                result['file_contents']=text[:300]
            elif kind in ('subject','to'): text=section.locator('[data-'+kind+']').inner_text()
            result['correct']=bool(seen and attachment_ok and all(x.casefold() in text.casefold() for x in expected))
            result['preserved']=field.input_value().count('合言葉は青空です。') == 1 and field.input_value().count('追記はそのまま。') == 1
            result['correct'] = result['correct'] and result['preserved']
            result['seconds']=round((seen-end)/1000,1) if seen else None
            if seen: page.wait_for_timeout(6500)
            samples=page.evaluate('window.__out')
            result['speech_while_working']=bool(started and seen and any(started<t<seen for t in samples))
            result['speech_after_result']=bool(seen and any(t>seen for t in samples))
            result['connected']=section.get_by_role('button',name='音声を終了',exact=True).count()==1
            result['spoken']=''.join(x[1] for x in transcripts) if args.provider=='gemini' else page.evaluate("window.__ev.filter(e=>e.type==='session.output_transcript.delta').map(e=>e.delta||'').join('')")
            result['screen_body']=field.input_value()
            (out/f'{args.provider}-{n}.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
            if n==1: section.screenshot(path=str(out/f'{args.provider}.png'))
            print(args.provider,n,result['handed'],result['correct'],result['seconds'],note,flush=True)
            stop = section.get_by_role('button',name='音声を終了',exact=True)
            if stop.count():
                stop.click()
            page.goto('about:blank')
            page.goto(args.base+'/voice-draft')
        browser.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--provider',choices=['live','gemini'],required=True)
    parser.add_argument('--base',default='http://localhost:3137')
    parser.add_argument('--out',default='.data/voice-work-results')
    parser.add_argument('--cases',type=int,nargs='+',default=list(range(1,11)))
    check(parser.parse_args())
