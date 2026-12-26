"""How long after 「出して」 a call shows the thing, on the real call page, with the owner's real works.

    python scripts/check_call_open.py http://localhost:3002 <tag> --user <owner id> --uploads <uploads folder>

A simulated call: no phone line, muted, no model (what Jev would answer is given, after its usual 150 ms). Works are only
read; a write of the page is refused and new editor rooms are not made. Pictures go to .tmp/open/.
"""
import argparse
import asyncio
import concurrent.futures
import json
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
from check_call_direct import FRAME
from check_call_plain import INIT, PEER
from playwright.sync_api import sync_playwright

ap = argparse.ArgumentParser()
ap.add_argument('base'); ap.add_argument('tag'); ap.add_argument('--user', required=True); ap.add_argument('--uploads', required=True)
ap.add_argument('--phone', action='store_true'); ap.add_argument('--videos', action='store_true', help='only the two timelines, with what the page waited for')
a = ap.parse_args()
out = Path('.tmp/open'); out.mkdir(parents=True, exist_ok=True)
from app.services import call_catalog, call_open, editor_rooms, thumbnail_doc, timeline_draft as td, timeline_revs, voice_router, voice_sideband, voice_stage

from app.api import production_asset_routes
td.UPLOAD_ROOT = production_asset_routes.ASSET_ROOT = Path(a.uploads) / 'production-assets'
found = asyncio.run(call_catalog.rows(a.user))
call_catalog.rows = AsyncMock(return_value=found)
call_catalog.known = lambda user: found
editor_rooms.ensure_room = AsyncMock(side_effect=lambda user, room, content: {'room_id': room})
voice_sideband.Dialogue.set_focus = lambda self, room, title='': (setattr(self, 'focus_room', room), setattr(self, 'focus_title', title))
voice_stage.ROOT = Path(tempfile.mkdtemp())
d = voice_sideband.Dialogue(); d.standalone_call = True; d.session_id = 'local'
stage = voice_stage.Stage('phone', 'local', d, lambda *x, **k: None, user_id='local'); stage.direct_allowed = True
router = voice_router.Router('local', 'local', 'phone', d, AsyncMock(), lambda *x, **k: print(x, k) if x and 'failed' in str(x[0]) else None, {}, stage=stage, observe_only=True)
router.reply = AsyncMock(); router.running = lambda: []; router._settle = AsyncMock(); router.found = found; d.opener = router
state = {}


async def choose(given, questions, **k):
    await asyncio.sleep(.15)
    lines = questions['target']['criteria']
    spread = {next(key for key, line in lines.items() if key.startswith(kind) and word in line): .9 for kind, word in state['want']}
    if len(spread) > 1: spread = {k: .45 for k in spread}
    spread['none'] = .1
    return {'available': True, 'elapsed_ms': 150, 'answers': {'route': {'choice': 'show', 'probabilities': {'show': .95}},
            'target': {'choice': max(spread, key=spread.get), 'probabilities': spread}}}
router.judge = SimpleNamespace(choose=choose)
router.route_judge = lambda: router.judge


def drawn(room, content):
    """A thumbnail not drawn at its newest shape yet: drawn beside, not into the owner's folder."""
    path = voice_stage.ROOT / f'{content}.png'
    if not path.exists():
        began = time.monotonic(); thumbnail_doc.render(room, content, path, out_w=640); print(f'  絵を描く {time.monotonic() - began:.2f}秒', flush=True)
    return [path]


def serve(r):
    req, url = r.request, urlsplit(r.request.url)
    path, q = url.path, {k: v[0] for k, v in parse_qs(url.query).items()}
    if url.netloc != urlsplit(a.base).netloc: return r.abort()
    if req.resource_type == 'eventsource': return r.fulfill(status=204)
    if path.startswith('/api/v1/files/') or path in ('/api/v1/video-review/media', '/api/v1/production-assets/media', '/api/v1/production-assets/filmstrip', '/api/v1/production-assets/peaks'):
        return r.continue_(url='http://127.0.0.1:3000' + path + ('?' + url.query if url.query else ''))
    if not path.startswith('/api/') and req.method == 'GET': return r.continue_()
    data = {'accepted': True, 'jobs': [], 'user': {'id': 'local'}, 'messages': [], 'events': [], 'models': [], 'options': [], 'artifacts': []}
    room = q.get('room_id', '')
    if path.endswith('/cover'):
        content = path.split('/')[-2]
        made = sorted((td.UPLOAD_ROOT / room / 'thumbnails' / content).glob('cover_rev*.png')) or drawn(room, content)
        return r.fulfill(path=str(made[-1]), content_type='image/png') if made else r.fulfill(status=404)
    if path.endswith('/thumbnail') and req.method == 'GET':
        data = thumbnail_doc.get(room, path.split('/')[-2])
    elif path == '/api/v1/production-assets': data = json.loads((td.UPLOAD_ROOT / room / 'assets.json').read_text())
    elif path == '/api/v1/production-assets/contents':
        from app.api.production_asset_routes import one_work
        data = one_work(td._read_contents_raw(room), q.get('only') or '-'); timeline_revs.stamp_contents(room, data)
    elif path == '/api/v1/production-assets/jobs': data = []
    elif path.startswith('/api/v1/production-assets/') and req.method != 'GET': return r.fulfill(status=403)
    elif path.rstrip('/').endswith('/projects'): data = {'projects': [{'id': 'local', 'room_id': 'phone', 'title': 'Done', 'metadata': {'role': 'command_center'}}]}
    elif path.endswith('/live/session'): data = {'session': {'id': 'local'}, 'transport': {'sdp': 'local'}}
    elif path.endswith('/prompts'): data = {'places': [], 'prompts': []}
    elif '/voicelog/stage/' in path or '/live/backend/stage/' in path:
        from app.services import call_direct
        if path.endswith('/focus'): data = call_direct.focus(stage, req.post_data_json)
        elif path.endswith('/open'):
            b = req.post_data_json; data = {'accepted': run(call_open.press(stage, 'local', b['rev'], b['id']))}
        else:
            time.sleep(.05); data = voice_stage.read_state(stage.room_id)
    r.fulfill(json=data)


def run(job):
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        router.stage_requests = asyncio.Lock()
        return pool.submit(asyncio.run, job).result()


with sync_playwright() as pw:
    b = pw.chromium.launch(channel='chrome', args=['--mute-audio'])
    page = b.new_page(viewport={'width': 390, 'height': 844} if a.phone else {'width': 1440, 'height': 900}, service_workers='block')
    page.route('**/*', serve)
    page.route_web_socket('**/*', lambda ws: ws.connect_to_server() if '/_next/' in ws.url else None)
    page.on('pageerror', lambda e: print('page error', str(e)[:200]))
    page.add_init_script('if(window === window.top){' + INIT + PEER + '}')
    page.goto(a.base + '/call', wait_until='domcontentloaded')
    page.get_by_role('button', name='ダンに電話する').click()
    page.locator('section[aria-label="通話の資料"]').wait_for()
    page.wait_for_timeout(500)

    def ask(tag, words, want, seen):
        state['want'] = want
        d.add('user', words); router.mark = (len(d.history) - 1, 0)
        began = d.heard_at = time.monotonic()
        run(router.answer('check-' + tag, began))
        served = time.monotonic() - began
        try:
            seen(page)
            print(f'OK {tag} 画面の指示 {served:.2f}秒 見えるまで {time.monotonic() - began:.2f}秒', flush=True)
        except Exception as exc:
            print(f'NG {tag} {type(exc).__name__} {str(exc)[:200]} {router.reply.await_args}', flush=True)
        d.add('assistant', 'うん、出したよ')
        page.wait_for_timeout(600)
        page.screenshot(path=str(out / f'{a.tag}-{tag}.png'))

    def timeline(p):
        editor = p.frame_locator(f"[data-direct=video] iframe[src*='{stage.direct['id']}']")
        if a.phone:
            editor.locator('video').first.wait_for(timeout=9000); editor.get_by_text('0:05', exact=True).first.wait_for(timeout=9000); return
        editor.locator('[data-clip-id]').first.wait_for(timeout=9000)
        next(f for f in p.frames if 'content_id=' + stage.direct['id'] in f.url).wait_for_function(FRAME, timeout=9000)

    def pictures(p):
        p.locator('[data-direct=gallery] li').first.wait_for(timeout=9000)
        p.wait_for_function("[...document.querySelectorAll('[data-direct=gallery] li')].every(l=>[...l.querySelectorAll('img')].every(i=>i.complete&&i.naturalWidth)&&!l.querySelector('.animate-pulse'))", timeout=9000)

    ask('video', 'スヤさんの5本目のエディター出して', [('video', '12体')], timeline)
    ask('video2', 'ポルノアンチの1本目の動画出して', [('video', '3年以上')], timeline)
    if a.videos:
        f = next(f for f in page.frames if 'content_id=' + stage.direct['id'] in f.url)
        for row in f.evaluate("performance.getEntriesByType('resource').filter(r=>r.duration>150).map(r=>[Math.round(r.startTime),Math.round(r.duration),r.name.replace(location.origin,'').slice(0,90)]).concat(performance.getEntriesByType('navigation').map(n=>[0,Math.round(n.domContentLoadedEventEnd),'dom']))"): print('  ', row)
        b.close(); sys.exit()
    ask('thumbs', 'ポルノアンチの1本目のサムネ出して', [('thumbs', '3年以上')], pictures)
    d.add('assistant', 'うん、出したよ'); d.add('user', '2番大きくして'); d.heard_at = began = time.monotonic(); router.mark = (len(d.history) - 1, 0)
    run(router.answer('big', began))
    page.set_default_timeout(9000)
    page.get_by_role('button', name='一覧に戻る').wait_for()
    print(f'OK 2番 {time.monotonic() - began:.2f}秒'); page.wait_for_timeout(5000); page.screenshot(path=str(out / f'{a.tag}-big.png'))
    page.get_by_role('button', name='一覧に戻る').click(); pictures(page); print('OK 一覧に戻る')
    ask('offer', 'スヤさんの4本目か5本目の動画出して', [('video', '12体'), ('video', '買ったのは')], lambda p: p.locator('[data-direct=offer] li').first.wait_for(timeout=9000))
    page.locator('[data-direct=offer] button').nth(0).click(); began = time.monotonic(); timeline(page); print(f'OK 押して開く {time.monotonic() - began:.2f}秒')
    script = lambda p: p.locator('iframe[data-call-script]').wait_for(timeout=9000)
    ask('script', 'AI社員の台本出して', [('script', 'AI社員')], script)

    # 前の画面へ: press, words, press; each lands on the screen shown before and the call goes on
    def back(tag, seen, words=''):
        button, leaving, began = page.locator('button', has_text='に戻る').first, stage.scene_version, time.monotonic()
        try:
            box = button.bounding_box(); wide = page.viewport_size
            assert box['x'] >= 0 and box['y'] >= 0 and box['x'] + box['width'] <= wide['width'] and box['y'] + box['height'] <= wide['height'], box
            if words:
                d.add('user', words); router.mark = (len(d.history) - 1, 0); d.heard_at = began
                run(router.answer('back-' + tag, began))
            else: button.click()
            seen(page)
            assert stage.scene_version != leaving and page.get_by_role('button', name='通話を終了').is_visible()
            print(f'OK 戻る {tag} 見えるまで {time.monotonic() - began:.2f}秒', flush=True)
        except Exception as exc:
            print(f'NG 戻る {tag} {type(exc).__name__} {str(exc)[:200]} {router.reply.await_args}', flush=True)
        d.add('assistant', 'うん、戻したよ')
        page.wait_for_timeout(600); page.screenshot(path=str(out / f'{a.tag}-back-{tag}.png'))
    offered = lambda p: p.locator('[data-direct=offer] li').first.wait_for(timeout=9000)
    back('timeline', timeline); back('offer', offered, '前の画面に戻して'); back('gallery', pictures); back('video2', timeline, 'さっきの動画に戻して')
    back('video', timeline)
    print('OK' if not page.locator('button', has_text='に戻る').count() else 'NG', '最初の画面では戻るが出ない')
    b.close()
