"""Puts a row of call_catalog on the screen of the owner's call, whatever room it lives in (2026-12-26).

Opening is only showing: nothing is changed, sent or started, so it may happen while the owner is still speaking
(voice_prefetch) and be replaced by the next thing. What is shown also decides where the work he then asks for runs: a
video or its thumbnails bring the room of that work in the editor (voice_sideband.Dialogue.set_focus), so 「ここのテロップ」
reaches the Dan who has that timeline, without the owner naming a room.
"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from urllib.parse import quote

from app.services import call_catalog, call_direct
from app.services import timeline_live as tl

PICK = re.compile(r'(\d+)(?:番目?|つ目|枚目|個目)')
OPENING = re.compile(r'(?:出して|見せて|開いて|大きくして|拡大して|表示して|にして|選んで|で|を|これ|それ)?(?:ください|くれる)?$')


def allowed(stage, user_id, session_id):
    from app.services.voice_stage import for_room
    return bool(stage and user_id and stage.user_id == user_id and stage.session_id == session_id
                and getattr(stage, 'direct_allowed', False) and getattr(stage.dialogue, 'standalone_call', False)
                and for_room(stage.room_id) is stage)


def workspace(room, content):
    return f'/production-workspace?room_id={quote(room)}&content_id={quote(content)}&app=0&call=1'


def picture_rows(row):
    out = []
    for p in row.get('pictures') or []:
        if row['kind'] == 'thumbs':
            image = f"/api/v1/production-assets/contents/{quote(p['id'])}/cover?room_id={quote(row['room'])}&v={quote(p['updated'])}"
            out.append({'id': p['id'], 'label': p['label'], 'image': image, 'path': workspace(row['room'], p['id'])})
        else:
            out.append({'id': p['path'], 'label': p['label'], 'image': p['path'], 'path': p['path'], 'video': p['video']})
    return out


def name_of(row):
    return row['title'] + ('のサムネ' if row['kind'] == 'thumbs' else '')


def shown_id(stage):
    """The catalog id of what the screen shows now, or ''."""
    view = stage.direct or {}
    if view.get('kind') == 'flow': view = view.get('underlay') or {}
    if view.get('kind') == 'video':   # a hand edit makes a new version of the same work
        return 'video:' + view['id']
    item = getattr(stage, 'opened', None)
    return item['id'] if item and item['version'] == stage.scene_version else ''


async def open_row(stage, user_id, session_id, row, dialogues=()):
    """{shown, message}. The same thing already on the screen stays as it is (position and hand edits kept)."""
    if not allowed(stage, user_id, session_id):
        return {'shown': False, 'message': 'この通話の画面には出せません。'}
    started, title = time.monotonic(), name_of(row)
    if shown_id(stage) == row['id']:
        await follow(stage, user_id, row, dialogues)
        return {'shown': True, 'title': title, 'message': f'「{title}」は画面に出ている。'}
    if row['kind'] == 'video':
        content, seq = await asyncio.to_thread(tl.live_sequence, row['room'], row['content'])
        if not seq:
            return {'shown': False, 'message': f'「{title}」を読み込めなかった。'}
        call_direct.present(stage, await asyncio.to_thread(call_direct.video, row['room'], content))
    elif row.get('pictures'):
        rows = picture_rows(row)
        if len(rows) == 1:
            stage._apply(title[:60], frame=rows[0]['path'])
        else:
            call_direct.present(stage, {'kind': 'choices', 'title': title, 'rows': rows, 'gallery': True})
    else:
        from app.services.voice_stage import frame_path
        path = frame_path(row['path'])
        if not path:
            out = await stage.show_page(row['path'], note=row['title'])
            return {'shown': bool(out.get('shown')), 'title': title, 'message': f'「{title}」を画面に出した。' if out.get('shown') else f'「{title}」を開けなかった。'}
        stage._apply(title[:60], frame=path)
    stage.opened = {'id': row['id'], 'version': stage.scene_version, 'row': row}
    stage.record('stage_opened', item=row['id'], ms=round((time.monotonic() - started) * 1000), version=stage.version)
    await follow(stage, user_id, row, dialogues)
    many = len(row.get('pictures') or [])
    return {'shown': True, 'title': title, 'message': f'画面に「{title}」を出した。' + (f'{many}枚ある。番号で1枚を大きくできる。' if many > 1 else '')}


async def follow(stage, user_id, row, dialogues=()):
    """The work he asks for from here on belongs to what he is looking at."""
    room, title = '', ''
    try:
        if row.get('content'):
            from app.services import editor_rooms
            info = await editor_rooms.ensure_room(user_id, row['room'], row['content'])
            room, title = str(info.get('room_id') or ''), row['title']
        elif row['kind'] == 'script':
            room, title = row['room'], row['title']
    except Exception as exc:  # noqa: BLE001 - the screen is up; the work then runs in the call's own room
        stage.record('stage_room_unknown', error_type=type(exc).__name__)
    for dialogue in (stage.dialogue, *dialogues):
        if room:
            await asyncio.to_thread(dialogue.set_focus, room, title)
            last = next((t for t in reversed(dialogue.history) if t['role'] == 'user'), None)
            if last is not None: last['room'] = room   # these words chose it
        else:
            leave(dialogue)
        dialogue.shown = note(row)


def leave(dialogue):
    """Back to the call's own room, for a request that is not about the work on the screen."""
    dialogue.focus_room, dialogue.focus_title, dialogue.editor, dialogue.shown = '', '', None, ''
    for turn in dialogue.history: turn.pop('room', None)


def note(row):
    """What the work is told about the owner's screen."""
    lines = [f"通話の画面に出ている物: {call_catalog.label(row)}"]
    if row.get('room'): lines.append(f"部屋 {row['room']}" + (f"、作品 {row['content']}" if row.get('content') else ''))
    if row.get('path'): lines.append('開いている所 ' + row['path'])
    for i, p in enumerate(row.get('pictures') or [], 1):
        lines.append(f"{i}番: {p['label']}（{p.get('id') or p.get('path')}）")
    return '\n'.join(lines)


def picked(view, words):
    """The row of a gallery the words name by number or by its label, or None."""
    text = call_direct.norm(words).rstrip('。?!、 ')
    text = re.sub(r'^(?:えっと|じゃあ|あの|で|、| )+', '', text)
    text = re.sub(r'[一二三四五六七八九](?=番|つ目|枚目|個目)', lambda m: str('〇一二三四五六七八九'.index(m[0])), text)
    if len(text) > 24: return None
    m = PICK.match(text)
    if m:
        rest = re.sub(r'^(?:の(?:サムネ|案|画像|絵|やつ)?|を|、|だけ)*', '', text[m.end():])
        if OPENING.fullmatch(rest) and 1 <= int(m[1]) <= len(view['rows']): return view['rows'][int(m[1]) - 1]
        return None
    named = [r for r in view['rows'] if r['label'] and call_direct.norm(r['label']) in text
             and re.search(r'出して$|見せて$|開いて$|大きくして$|拡大して$|選んで$', text)]
    return named[0] if len(named) == 1 else None


def open_picture(stage, choice):
    """One of the gallery, large. The gallery's row stays what the call is about."""
    item = getattr(stage, 'opened', None)
    view = stage.direct
    number = next((i for i, r in enumerate(view['rows'], 1) if r['id'] == choice['id']), 0)
    title = f"{view['title']}・{number}番 {choice['label']}".strip()
    stage._apply(title[:60], frame=choice['path'])
    if item: stage.opened = {**item, 'id': item['id'] + '#' + choice['id'], 'version': stage.scene_version}
    stage.dialogue.shown = (note(item['row']) if item else '') + f'\nいま大きく出しているのは{number}番「{choice["label"]}」'
    return title


FILLER = re.compile(r'^(?:えっと|えーと|じゃあ|あの|あ|うん|ごめん|ちょっと|ダン|やっぱり?|で|もう(?:一回|1回|一度)|、| )+')
ASK = r'(?:ください|くれる|くれない|もらえる|もらえますか|もらっていい|もらっていいですか|ほしい|欲しい|よ|ね|かな)*'
GO = r'(?:に|へ|を|まで)?(?:もう(?:一回|1回|一度))?(?:戻って|戻して|戻る|戻りたい|戻れる|出して|見せて|開いて)' + ASK
BEFORE = r'(?:(?:一つ|1つ|ひとつ)?前|さっき|直前|元)の'
SCREEN = re.compile(BEFORE + r'(?:画面|ページ|一覧|資料)' + GO + r'|(?:全部|一覧)(?:に|へ)?戻(?:って|して)' + ASK)
# Said over something he edits, these may mean an edit taken back.
LOOSE = re.compile(BEFORE + r'(?:やつ|もの|物|方)?' + GO + r'|(?:元に)?戻(?:って|して)' + ASK
                   + r'|(?:全部|一覧|(?:ほか|他)の?)(?:の?(?:案|サムネ|画像))?(?:も|に|を)?(?:見せて|出して|戻して|戻って)')
NAMED = re.compile(r'(?:さっき|さっき見て(?:い)?た|さっき出して(?:い)?た|前に(?:見て|出して)(?:い)?た)の?(動画|エディター|タイムライン|サムネ|画像|台本|一覧|表|下書き|文面)(?:の一覧|の画面)?' + GO)


def _is(scene, word):
    kind = scene['key'][0]
    row = ((scene['opened'] or {}).get('row') or {}).get('kind')
    if word in ('動画', 'エディター', 'タイムライン'): return kind == 'video'
    if word == 'サムネ': return row == 'thumbs'
    if word == '画像': return row in ('thumbs', 'pictures') or kind in ('image', 'media')
    if word == '台本': return row == 'script' or (scene['frame'] or '').startswith('/script-listen')
    if word == '一覧': return kind == 'choices'
    if word == '表': return kind == 'table'
    return kind in ('card', 'doc')


def back_words(stage, words):
    """How many screens back these words ask for; 0 when they ask for something else; -1 when there is none to go to."""
    text = FILLER.sub('', call_direct.norm(words).rstrip('。?!、 '))
    named = NAMED.fullmatch(text)
    if named:
        return next((n for n, scene in enumerate(reversed(stage.past), 1) if _is(scene, named[1])), 0)
    now = (stage.scene_key() or ('',))[0]
    if SCREEN.fullmatch(text): return 1 if stage.past or (stage.direct or {}).get('kind') == 'flow' else -1 if '戻' in text else 0
    if stage.past and now not in ('video', 'table', 'card', 'doc', 'media') and LOOSE.fullmatch(text): return 1
    return 0


async def go_back(stage, user_id, dialogues=(), steps=1):
    """The title of the earlier scene now on the screen again, or ''. What may have changed since is read anew."""
    from app.services import call_flow, voice_stage as vs
    if (stage.direct or {}).get('kind') == 'flow':   # the map lies over the scene: it only closes
        return stage.caption if call_flow.set_open(stage, False, stage.version) else ''
    if not 1 <= steps <= len(stage.past): return ''
    scene, version = stage.past[-steps], stage.scene_version
    view, card = scene['direct'], scene['card']
    try:
        if view and view['kind'] == 'video':
            content, seq = await asyncio.to_thread(tl.live_sequence, view['room'], view['id'])
            if not seq: return ''
            fresh = await asyncio.to_thread(call_direct.video, view['room'], content)
            chosen = view.get('selected', '')
            view = {**fresh, 'at': min(view.get('at', 0), fresh['duration']), 'selected': chosen if any(r['id'] == chosen for r in fresh['rows']) else ''}
        elif card:
            row = await asyncio.to_thread(vs._message_service().get, card['proposal_id'], user_id)
            if not row: return ''
    except Exception as exc:  # noqa: BLE001 - what is on the screen stays
        stage.record('stage_back_failed', error_type=type(exc).__name__)
        return ''
    if stage.scene_version != version: return ''
    del stage.past[-steps:]
    if view:
        # A change he had not yet saved is not carried over: he would say yes to something he no longer sees.
        view = {k: v for k, v in view.items() if k not in ('pending', 'notice', 'seen')}
        view.update(rev=uuid.uuid4().hex, visible=False, index=0, playing=False)
        stage._apply(scene['caption'], direct=view, returning=True)
        stage.offered = scene['offered']
    elif card: stage._put_card(row, caption=scene['caption'], returning=True)
    elif scene['doc']:
        doc = stage._put_doc(scene['doc'], caption=scene['caption'], returning=True)
        task = asyncio.ensure_future(stage._refresh_doc(doc['id'], doc['kind']))
        stage._tasks.add(task); task.add_done_callback(stage._tasks.discard)
    elif scene['media']: stage._put_media(scene['media'], caption=scene['caption'], returning=True)
    else:
        stage._apply(scene['caption'], returning=True, page_url=scene['page_url'],
                     **{k: scene[k] or None for k in ('program', 'html', 'image', 'frame')})
        if scene['image']: stage._external_source = scene['external']
    item = scene['opened']
    if item:
        stage.opened = {**item, 'version': stage.scene_version}
        await follow(stage, user_id, item['row'], dialogues)
    for dialogue in (stage.dialogue, *dialogues):
        if item: dialogue.shown = scene['shown'] or dialogue.shown
        else: leave(dialogue)
    stage.record('stage_returned', steps=steps, version=stage.version)
    return scene['caption'] or '前の画面'


async def press(stage, user_id, rev, choice_id):
    """A press on the list or on one of its pictures: the same as naming its number. No id goes back one screen."""
    opener = getattr(stage.dialogue, 'opener', None)
    async with opener.stage_requests if opener else asyncio.Lock():
        if not choice_id:
            if rev and rev != str(stage.scene_version): return False   # a second press while the first was on its way
            return bool(await go_back(stage, user_id))
        view = stage.direct or {}
        if view.get('rev') != rev: return False
        choice = next((r for r in view.get('rows') or [] if r['id'] == choice_id), None)
        if not choice: return False
        if view.get('gallery'):
            open_picture(stage, choice); return True
        row = (getattr(stage, 'offered', None) or {}).get(choice_id) if view.get('offer') else None
        return bool(row and (await open_row(stage, user_id, stage.session_id, row))['shown'])
