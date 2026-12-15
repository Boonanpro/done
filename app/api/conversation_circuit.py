"""Observed paths and isolated handoff previews for the instructions screen."""
import asyncio
import base64
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.chat_routes import get_current_user, _session_model_payload
from app.services import conversation_circuit as circuit, prompt_store
from app.services.chat_service import ChatService
from app.services.owner import resolve_owner_user_id
from app.services.supabase_client import get_supabase_client

router = APIRouter(prefix='/circuit')


async def owner(user=Depends(get_current_user)):
    if user.user_id != await asyncio.to_thread(resolve_owner_user_id):
        raise HTTPException(403, '本人の画面から開いてください。')
    return user.user_id


async def check_room(room, user):
    record = await ChatService().get_room(room, user)
    if not record or record.get('type') not in ('dan', 'project'):
        raise HTTPException(404, 'ダンと話す部屋を選んでください。')


@router.get('/rooms')
async def rooms(user=Depends(owner)):
    return await asyncio.to_thread(circuit.owner_rooms, get_supabase_client().client, user)


@router.get('/active')
async def active_requests(user=Depends(owner)):
    return await asyncio.to_thread(circuit.active_requests, get_supabase_client().client, user)


@router.get('/history')
async def history(room: str, selected: str = '', user=Depends(owner)):
    await check_room(room, user)
    return await asyncio.to_thread(circuit.snapshot, get_supabase_client().client, room, user, selected)


@router.get('/call-events')
async def call_events(room: str, session: str = '', user=Depends(owner)):
    """「会話の流れ」の④を通話中に光らせる。1つの通話の出来事（種類と判断の数字だけ）。"""
    await check_room(room, user)
    return await asyncio.to_thread(circuit.call_events, room, session)


VOICE_PROMPTS = ['call/persona', 'call/policies']        # voice_plain.instructions(): GPT-Live の指示文
SCREEN_PROMPTS = ['call/flow', 'call/show-editor']      # 通話画面（standalone_call）からの通話だけ、声の分を足す（voice_live.session_config）
CHAT_PROMPTS = ['workspace/user', 'workspace/soul', 'workspace/rules']   # bootstrap_context: 部屋のダンに毎回渡す帳面


@router.get('/given')
async def given(room: str, kind: Literal['voice', 'chat'], screen: bool = False, user=Depends(owner)):
    """「会話の流れ」の③: 部屋のダン・GPT-Live に渡している会話・ファイル・指示文の中身。
    指示文は /prompts/item でその場で直せる（12/15 本人「そこを変えたら回答がまさに変わるところってことでしょ？」）。
    通話は通話を作る時（voicelog_routes.create_live_session）と同じ読み方: 会話は新しい96件、ファイルは15件。
    チャットは部屋のダンが読む部屋の会話（新しい12件。room_state と同じ）。"""
    await check_room(room, user)
    chat = ChatService()
    if kind == 'voice':
        from app.services.voice_history import room_history
        from app.services import room_files
        messages = await chat.get_messages(room, user, limit=96)
        talk = []
        for row in room_history(messages):
            at, _, text = row['content'][0]['text'].partition('] ')   # room_history は頭に [時刻] を付ける
            talk.append({'who': 'user' if row['role'] == 'user' else 'dan', 'text': text, 'at': at.lstrip('[')})
        try:
            files = await room_files.listing(room, user, limit=15)
        except Exception:
            files = []
        files = [{'name': f.get('name', ''), 'kind': f.get('kind', ''), 'at': f.get('at', '')} for f in files]
        ids = VOICE_PROMPTS + (SCREEN_PROMPTS if screen else [])
    else:
        messages = await chat.get_messages(room, user, limit=12)
        rows = sorted(messages, key=lambda m: m.get('created_at') or '')
        talk = [{'who': 'user' if m.get('sender_type') in ('human', 'user') else 'dan', 'text': (m.get('content') or '').strip(),
                 'at': m.get('created_at') or ''} for m in rows if (m.get('content') or '').strip()]
        files = []
        ids = CHAT_PROMPTS

    def prompts():
        out = []
        for pid in ids:
            try:
                out.append({'id': pid, 'title': prompt_store.entry(pid).get('title') or pid, 'chars': len(prompt_store.text(pid))})
            except KeyError:
                continue
        return out
    return {'conversation': talk, 'files': files, 'prompts': await asyncio.to_thread(prompts)}


class Trial(BaseModel):
    room: str
    channel: Literal['voice', 'chat']
    words: str = Field(min_length=1, max_length=8000)


def now():
    return datetime.now(timezone.utc).isoformat()


@router.post('/preview')
async def preview(body: Trial, user=Depends(owner)):
    await check_room(body.room, user)
    events = [circuit.step(now(), 'owner', '振り分けに渡す言葉', body.words)]
    from app.services import voice_editor
    place = await asyncio.to_thread(voice_editor.call_editor, body.room)
    if body.channel == 'chat':
        from app.services import voice_calls
        if await asyncio.to_thread(voice_calls.active, body.room):
            events.append(circuit.step(now(), 'voice', '進行中の通話に渡す直前', body.words))
            return events
        result = await _session_model_payload(body.room, None)
        events.append(circuit.step(now(), 'editor' if place else 'chat',
                      'エディターのダンに渡す直前' if place else 'チャットのダンに渡す直前',
                      body.words, model=result['effective_model']))
        return events
    from app.services.voice_router import Router, TO_CHAT_DAN, prepare_chat_task
    from app.services.voice_sideband import Dialogue
    dialogue = Dialogue()
    if place:
        dialogue.editor = voice_editor.Moments(**place)
    dialogue.add('user', body.words)
    route = Router('', user, body.room, dialogue, None, None, {}, observe_only=True)
    try:
        with prompt_store.observed_reads() as reads:
            await route.targets_now()
            name, target, span, confidence, ms = await route.route()
            events.append(circuit.step(now(), 'router', '振り分け', circuit.ROUTES.get(name, name),
                                       ms=ms, prompts=list(reads)))
        if name in TO_CHAT_DAN:
            with prompt_store.observed_reads() as reads:
                task, _, _ = await prepare_chat_task(body.room, dialogue, route.request_words(), preview=True)
                events.append(circuit.step(now(), 'parallel', '作業担当に渡す直前', task, prompts=list(reads)))
        else:
            events.append(circuit.step(now(), 'lookup' if name == 'lookup' else 'backend',
                          '実行の直前で停止', ' · '.join(filter(None, [circuit.ROUTES.get(name, name), target, span]))))
        return events
    finally:
        await route.close()


class SpokenWords(BaseModel):
    words: str = Field(min_length=1, max_length=800)


def render_speech(words):
    # File output only. Feeding text through stdin also keeps it out of process arguments.
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'speech.wav'
        subprocess.run(['/usr/bin/say', '-v', 'Kyoko', '-o', str(path), '--file-format=WAVE',
                        '--data-format=LEI16@24000', '-f', '-'], input=words.encode(),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True)
        return {'audio': base64.b64encode(path.read_bytes()).decode('ascii')}


@router.post('/speech')
async def speech(body: SpokenWords, user=Depends(owner)):
    try:
        return await asyncio.to_thread(render_speech, body.words)
    except (OSError, subprocess.SubprocessError):
        raise HTTPException(503, '読み上げ音声を作れませんでした。音声ファイルも選べます。')

