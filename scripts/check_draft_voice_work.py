"""Run a spoken research request on an existing, unsent test-account card on a local Dan instance."""
import argparse
import base64
import io
import json
import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

from docx import Document
from playwright.sync_api import expect, sync_playwright

from place_shot import TEST_USER, token
from voice_goal_call import INIT


def audio(words, root):
    path = root / 'input.aiff'
    subprocess.run(['say','-v','Kyoko','-o',str(path),words],check=True)
    pcm = subprocess.check_output(['ffmpeg','-loglevel','error','-i',str(path),'-ac','1','-ar','24000','-f','s16le','-'])
    return base64.b64encode(pcm).decode()


def check(args):
    if urlparse(args.base).hostname not in ('localhost', '127.0.0.1'):
        raise ValueError('開発用の通話にだけ接続します')
    args.out.mkdir(parents=True, exist_ok=True)
    name = 'Live 1.1' if args.provider == 'live' else 'Gemini 4 Live'
    with sync_playwright() as pw, tempfile.TemporaryDirectory() as tmp:
        browser = pw.chromium.launch(args=['--mute-audio', '--autoplay-policy=no-user-gesture-required'])
        page = browser.new_page(viewport={'width':390,'height':844})
        auth = token()
        page.context.add_cookies([{'name':'done_access_token','value':auth,'url':args.base}])
        state = json.dumps({'state':{'user':TEST_USER,'token':auth,'isAuthenticated':True},'version':0})
        page.add_init_script('localStorage.setItem("done-token",'+json.dumps(auth)+');localStorage.setItem("done-auth",'+json.dumps(state)+')')
        page.add_init_script(INIT)
        page.route('**/proposals/*/send', lambda route:route.abort())
        url = f'{args.base}/api/v1/chat/proposals/{args.proposal}'
        def card():
            response = page.request.get(url,headers={'Authorization':'Bearer '+auth})
            assert response.ok, '試験用アカウントの送信案を読めません'
            body = response.json()
            assert body['status'] == 'pending' and body['type'] == 'outbound'
            return body
        before = card()
        if args.project:
            page.goto(f'{args.base}/chat/{args.project}')
            if args.provider == 'gemini':
                page.locator('[data-chat-plus]').click()
                page.get_by_role('button',name='Gemini 4 Live で通話').click()
            else:
                page.get_by_role('button',name='通話を始める',exact=True).click()
                page.wait_for_function('document.querySelector("audio")?.srcObject')
        else:
            page.goto(f'{args.base}/voice-draft?proposal={args.proposal}')
        if not args.project or args.provider == 'gemini':
            page.get_by_role('button',name=name+' で話す').click()
            expect(page.get_by_text('話してください',exact=True)).to_be_visible(timeout=45000)
        words = '撮影用の三脚とプロンプターを調べて、販売価格と商品リンクを本文に書き、ワードの資料も添付してください。'
        page.evaluate('pcm=>window.__say(pcm,24000)',audio(words,Path(tmp)))
        deadline = time.monotonic()+args.timeout
        existing = {f['url'] for f in before['action_data'].get('attachments') or []}
        while time.monotonic()<deadline:
            page.wait_for_timeout(1800)
            after = card()
            added = [f for f in after['action_data'].get('attachments') or [] if f['url'] not in existing]
            if added and after['content'] != before['content']:
                break
        else:
            raise AssertionError('送信案に本文と添付がそろいませんでした')
        doc = next(f for f in added if f['url'].endswith('.docx'))
        response = page.request.get(args.base+doc['url'])
        assert response.ok
        document = Document(io.BytesIO(response.body()))
        links = {r.target_ref for r in document.part.rels.values() if r.reltype.endswith('/hyperlink')}
        shared = {u for u in links if u.startswith('https://') and u in after['content']}
        assert len(shared)>=2 and all(urlparse(u).hostname not in ('example.com','www.example.com') for u in shared)
        assert re.search(r'[0-9,]+円', after['content']) and 'プロンプター' in after['content'] and '三脚' in after['content']
        (args.out/'sample.docx').write_bytes(response.body())
        (args.out/'card.json').write_text(json.dumps({'body':after['content'],'links':sorted(shared),'status':after['status']},ensure_ascii=False))
        page.screenshot(path=str(args.out/'screen.png'))
        browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', required=True)
    parser.add_argument('--proposal', required=True)
    parser.add_argument('--project', help='通常のチャットの通話を使う')
    parser.add_argument('--provider', choices=['live','gemini'], required=True)
    parser.add_argument('--timeout', type=int, default=480)
    parser.add_argument('--out', type=Path, required=True)
    check(parser.parse_args())
