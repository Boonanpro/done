"""チャット統合音声モード（V1）のバックエンド。

  POST /api/v1/voicelog/live/session — 通話(Live 1 + Responses 委譲)の開始。委譲はサーバーの sideband が答える
  POST /api/v1/voicelog/{room_id}    — 音声会話の文字起こしを部屋の履歴に保存

音声そのものはブラウザ ↔ OpenAI の WebRTC 直結。ここはトークン発行と
「会話をチャットログに残す」だけを担う。文字起こしを chat_messages に保存する
ことで、ダン（CLI）が後のターンで音声会話を文脈として読める＝部屋が共有記憶になる。

サンドボックス側に置く理由: 反映が sandbox restart だけで済む（コアは不変の原則）。
next.config の rewrites では /api/v1/voicelog/* は既定でサンドボックス(8000)に届く。
"""
from __future__ import annotations

import logging
from typing import Optional, Literal
from datetime import datetime

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.config import settings
from app.services.auth_service import TokenData, decode_access_token
from app.services.chat_service import ChatService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/voicelog", tags=["voice-mode"])

CLIENT_SECRETS_ENDPOINT = "https://api.openai.com/v1/realtime/client_secrets"
REALTIME_MODEL = "gpt-realtime-2.1"
ACCESS_TOKEN_COOKIE = "done_access_token"


def _get_user(request: Request) -> TokenData:
    token = request.cookies.get(ACCESS_TOKEN_COOKIE)
    if not token:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
    td = decode_access_token(token) if token else None
    if not td:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return td


class DraftVoiceSession(BaseModel):
    provider: Literal['live', 'gemini']
    sdp: str | None = Field(default=None, max_length=65536)


@router.post('/draft-voice/session')
async def draft_voice_session(request: Request, body: DraftVoiceSession):
    from fastapi.responses import JSONResponse
    import asyncio
    from app.services.voice_draft_session import create
    from app.services.owner import resolve_owner_user_id
    user = _get_user(request)
    if user.user_id != await asyncio.to_thread(resolve_owner_user_id):
        raise HTTPException(403, '本人のアカウントで開いてください')
    return JSONResponse(await create(body.provider, body.sdp), headers={'Cache-Control': 'no-store'})


from uuid import UUID
from app.services import draft_voice_work


async def _draft_worker_owner(request):
    import asyncio
    from app.services.owner import resolve_owner_user_id
    user = _get_user(request).user_id
    if user != await asyncio.to_thread(resolve_owner_user_id):
        raise HTTPException(403, '本人のアカウントで開いてください')
    return user


class TranscriptEntry(BaseModel):
    room: UUID | None = None
    at: float | None = Field(default=None, ge=0, le=253402300799)
    session: UUID
    event: UUID
    provider: Literal['live', 'gemini']
    proposal: UUID | None = None
    role: Literal['user', 'assistant', 'edit']
    text: str = Field(min_length=1, max_length=16000)
    version: int = Field(ge=1)
    before: str | None = Field(default=None, max_length=32000)
    after: str | None = Field(default=None, max_length=32000)


@router.post('/draft-voice/history')
async def save_draft_transcript(request: Request, body: TranscriptEntry):
    import asyncio
    from app.services import draft_voice_history
    user = await _draft_worker_owner(request)
    await asyncio.to_thread(draft_voice_history.save, user, body.proposal, body.provider, body.session,
                            body.event, body.role, body.model_dump(mode='json', include={'room','text','before','after'}, exclude_none=True), body.version, at=body.at)
    return {'saved': True}


@router.get('/draft-voice/history')
async def read_draft_history(request: Request, proposal: UUID | None = None, provider: Literal['live','gemini'] | None = None, room: UUID | None = None):
    import asyncio
    from fastapi.responses import JSONResponse
    from app.services import draft_voice_history
    rows = await asyncio.to_thread(draft_voice_history.recent, await _draft_worker_owner(request), proposal, provider, room)
    return JSONResponse(rows, headers={'Cache-Control': 'no-store'})


@router.post('/draft-voice/work', status_code=202)
async def start_draft_work(request: Request, body: draft_voice_work.Request):
    return await draft_voice_work.start(body, await _draft_worker_owner(request))


@router.get('/draft-voice/work/{job}')
async def read_draft_work(request: Request, job: UUID):
    from fastapi.responses import JSONResponse
    import asyncio
    return JSONResponse(await asyncio.to_thread(draft_voice_work.poll, job, await _draft_worker_owner(request)), headers={'Cache-Control': 'no-store'})


@router.post('/speech/endpoint')
async def speech_endpoint(request: Request):
    import asyncio
    from app.services.owner import resolve_owner_user_id
    from app.services.voice_endpoint import SAMPLE_LIMIT, finished_probability
    user = _get_user(request)
    if user.user_id != await asyncio.to_thread(resolve_owner_user_id):
        raise HTTPException(403, '本人のアカウントで開いてください')
    if request.headers.get('content-type') != 'application/octet-stream':
        raise HTTPException(415, '16 kHz の音声が必要です')
    pcm = bytearray()
    async for chunk in request.stream():
        if len(pcm) + len(chunk) > 2 * SAMPLE_LIMIT:
            raise HTTPException(413, '音声が長すぎます')
        pcm.extend(chunk)
    if len(pcm) < 640 or len(pcm) % 2:
        raise HTTPException(422, '音声が短いか、形式が正しくありません')
    return {'probability': await asyncio.to_thread(finished_probability, bytes(pcm))}


@router.get('/stage/{room_id}')
async def call_stage(room_id: str, request: Request, after: int = 0, wait: float = 25):
    """What the owner's screen shows during a call (voice_stage): the caption and the current scene. Long poll: answers
    when the stage's version passes `after`, when the call ends, or after `wait` seconds with the state as it is. The
    stage is a file written by the sideband, so any process can serve this."""
    import asyncio
    from app.services import voice_stage
    user = _get_user(request)
    if not await ChatService().get_room(room_id, user.user_id):
        raise HTTPException(status_code=403, detail='No access to this room')
    deadline = asyncio.get_running_loop().time() + max(0.0, min(float(wait), 30.0))
    while True:
        state = voice_stage.read_state(room_id)
        if not state: state = {'room_id': room_id, 'version': 0, 'caption': '', 'program': '', 'at': None, 'active': False, 'scenes': 0}
        if int(state.get('version') or 0) > after or not state.get('active') or asyncio.get_running_loop().time() >= deadline:
            result = {k: state.get(k) for k in ('room_id', 'session_id', 'version', 'caption', 'program', 'html', 'image', 'page_url', 'frame', 'card', 'doc', 'media', 'cue', 'view_id', 'command', 'at', 'active', 'scenes')}
            if state.get('active') and state.get('owner_id') == user.user_id and state.get('direct'):
                result['direct'] = state['direct']
            return result
        await asyncio.sleep(.15)


@router.get('/stage/{room_id}/image/{filename}')
async def call_screen_image(room_id: str, filename: str, request: Request):
    import re
    from fastapi.responses import FileResponse
    from app.services.voice_screen_media import directory
    user = _get_user(request)
    if not await ChatService().get_room(room_id,user.user_id): raise HTTPException(status_code=403,detail='No access to this room')
    if re.fullmatch(r'[a-f0-9]{32}\.mjpeg', filename):
        from fastapi.responses import StreamingResponse
        from app.services.voice_screen_stream import frames, frame_path
        key = filename.split('.')[0]
        if not frame_path(room_id,key).is_file(): raise HTTPException(status_code=404)
        return StreamingResponse(frames(room_id,key,request.is_disconnected),
            media_type='multipart/x-mixed-replace; boundary=frame',
            headers={'Cache-Control':'private, no-store','X-Accel-Buffering':'no'})
    if not re.fullmatch(r'[a-f0-9]{32}\.(png|jpg|webp)',filename): raise HTTPException(status_code=404)
    path = directory(room_id)/filename
    if not path.is_file(): raise HTTPException(status_code=404)
    return FileResponse(path,headers={'Cache-Control':'private, no-store'})


class CallFocus(BaseModel):
    flow_turn: Optional[int] = Field(default=None, ge=0)
    prompt: str = Field(default='', max_length=150)
    content_id: str = Field(default='', max_length=150)
    editor_rev: str = Field(default='', max_length=64)
    session_id: str = Field(max_length=100)
    rev: str = Field(max_length=40)
    index: int = Field(ge=1)
    selected: str = Field(default='', max_length=150)
    at: float = Field(ge=0)
    playing: bool
    visible: bool


@router.post('/live/backend/stage/{room_id}/focus')
@router.post('/stage/{room_id}/focus')
async def call_focus(room_id: str, request: Request, body: CallFocus):
    from app.services import voice_stage, call_direct
    user = _get_user(request)
    stage = voice_stage.for_room(room_id)
    if not stage or stage.user_id != user.user_id or not getattr(stage, 'direct_allowed', False):
        raise HTTPException(403, 'この通話は終了しています。')
    return call_direct.focus(stage, body.model_dump())


class CallMapView(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)
    version: int = Field(ge=0)
    opened: bool


@router.post('/live/backend/stage/{room_id}/flow')
async def call_map_view(room_id: str, request: Request, body: CallMapView):
    from app.services import voice_stage, call_flow
    user = _get_user(request)
    stage = voice_stage.for_room(room_id)
    if not call_flow.active(stage, user.user_id, body.session_id):
        raise HTTPException(403, 'この通話を確認できません。')
    return {'accepted': call_flow.set_open(stage, body.opened, body.version)}


class CallOpen(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)
    rev: str = Field(default='', max_length=100)
    id: str = Field(default='', max_length=400)


@router.post('/live/backend/stage/{room_id}/open')
@router.post('/stage/{room_id}/open')
async def call_open_pressed(room_id: str, request: Request, body: CallOpen):
    from app.services import voice_stage, call_open
    user = _get_user(request)
    stage = voice_stage.for_room(room_id)
    if not call_open.allowed(stage, user.user_id, body.session_id):
        raise HTTPException(403, 'この通話を確認できません。')
    return {'accepted': await call_open.press(stage, user.user_id, body.rev, body.id)}


class StageViewport(BaseModel):
    presented: str | None = Field(default=None, max_length=2000)
    session_id: str = Field(max_length=100)
    client_id: str = Field(min_length=1, max_length=100)
    width: int = Field(ge=240, le=2560)
    height: int = Field(ge=240, le=2560)


@router.post('/stage/{room_id}/viewport')
async def call_viewport(room_id: str, request: Request, viewport: StageViewport):
    from app.services import voice_stage, voice_viewport
    user = _get_user(request)
    if not await ChatService().get_room(room_id, user.user_id):
        raise HTTPException(status_code=403, detail='No access to this room')
    return {'accepted': voice_viewport.accept(room_id, voice_stage.read_state(room_id), viewport.model_dump())}


class ScreenControl(BaseModel):
    id: str = Field(max_length=80)
    name: str = Field(max_length=160)
    role: str = Field(max_length=80)
    action: str | None = Field(default=None, max_length=160)
    risk: Literal['confirm', 'navigate', 'edit']
    fingerprint: str = Field(max_length=2000)
    value: str | None = Field(default=None, max_length=1000)
    options: list[str] | None = Field(default=None, max_length=80)

class ScreenObservation(BaseModel):
    page_id: str = Field(max_length=80)
    url: str = Field(max_length=2000)
    title: str = Field(max_length=300)
    controls: list[ScreenControl] = Field(max_length=300)
    text: str = Field(max_length=8000)

class ScreenFeedback(BaseModel):
    view_id: str = Field(max_length=100)
    session_id: str = Field(max_length=100)
    client_id: str = Field(max_length=100)
    screen: ScreenObservation
    receipt: dict | None = None

@router.post('/stage/{room_id}/screen')
async def call_screen(room_id: str, request: Request, feedback: ScreenFeedback):
    from app.services import voice_stage, voice_screen
    user = _get_user(request)
    if not await ChatService().get_room(room_id, user.user_id):
        raise HTTPException(status_code=403, detail='No access to this room')
    body = feedback.model_dump()
    import json
    if len(json.dumps(body)) > 180000:
        raise HTTPException(status_code=413, detail='Screen too large')
    return {'accepted': voice_screen.accept(room_id, voice_stage.read_state(room_id), body)}


class StageTouch(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    value: str = Field(min_length=1, max_length=200)


@router.post('/stage/{room_id}/touch')
async def call_touch(room_id: str, request: Request, touch: StageTouch):
    """The owner pressed something on the call's screen (a pin of a Map, an Item, a frame of Frames; 2026-11-12): it
    reaches the Dan on the call as the owner pointing at it, the way a chat message during the call does (voice_calls)."""
    from app.services import voice_calls
    user = _get_user(request)
    if not await ChatService().get_room(room_id, user.user_id):
        raise HTTPException(status_code=403, detail='No access to this room')
    if not voice_calls.active(room_id):
        return {'delivered': False, 'reason': 'no call'}
    voice_calls.deliver(room_id, f'{touch.title} → {touch.value}', kind='touch')
    return {'delivered': True}


class StageTyped(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


@router.post('/stage/{room_id}/typed')
async def call_typed(room_id: str, request: Request, typed: StageTyped):
    """The owner typed words into the call instead of saying them (the call's text field, 2026-12-17). They go in as his
    own words, as they were written. Before, they were turned into speech and heard again by the speech model, and the
    work got what it heard: 「美容院とマイベ」 for what he wrote (the owner, 12/17: 送信したメッセージと内容が違いました)."""
    from app.services import voice_calls
    user = _get_user(request)
    if not await ChatService().get_room(room_id, user.user_id):
        raise HTTPException(status_code=403, detail='No access to this room')
    if not voice_calls.active(room_id):
        return {'delivered': False, 'reason': 'no call'}
    voice_calls.deliver(room_id, typed.text.strip(), kind='typed')
    return {'delivered': True}


_EDITOR_TOOLS = [   # the editor assistant's shared definitions (the phone/web voice tools retired 2026-09-23)
    {
        "type": "function",
        "name": "timeline_edit",
        "description": (
            "動画エディタのタイムラインに小さな編集を1つ即時反映する（数秒で画面が変わる）。"
            "op と args を渡す。op: move_clip{clip_id,new_start} / trim_clip{clip_id,edge:left|right,new_time} / "
            "remove_clip{clip_id} / split_clip{clip_id,at} / set_clip{clip_id,text?,style?}(字幕の文言) / "
            "set_clip_props{clip_id,props:{position|fit|crop|opacity|volume|muted|speed|transform_keys|asset_id|source_start|grade}} / "
            "gradeは{ev,contrast,sat,temp,tint}の全置換。明るさはev(露出段数、0=無補正)、contrast/satは倍率(1=無補正)、temp/tintは0=無補正。既存の他の補正を保つなら現在値も含める。 / "
            "add_region{timeline_start,timeline_end,x,y,width,height,style:gaussian|mosaic|frame|marker|spotlight,color?,strength?,keys?}"
            "（ぼかし/黄色枠。座標は画面比0-1、左上原点） / set_region{clip_id,x?,y?,width?,height?,style?,color?,strength?,keys?,clear_keys?} / "
            "add_caption{text,timeline_start,timeline_end} / add_clip{asset_id,timeline_start,duration,source_start?,position?,speed?} / "
            "add_audio{asset_id,duration,at,source_start?,volume?,role?}。"
            "複数の編集は1つずつ順に呼ぶ。素材の生成・複雑な構成変更は delegate_to_dan。"
        ),
        "parameters": {"type": "object", "properties": {
            "op": {"type": "string"},
            "args": {"type": "object", "description": "opの引数"},
            "content_id": {"type": "string", "description": "省略時はエディタで開いているコンテンツ"}},
            "required": ["op", "args"]},
    },
    {
        "type": "function",
        "name": "timeline_frame",
        "description": "動画の指定秒の合成後の画面（字幕・ぼかし・枠・重ね全部込み）を画像で見る。編集の前後確認に使う。約10秒。",
        "parameters": {"type": "object", "properties": {
            "t": {"type": "number", "description": "タイムライン秒。省略時は再生位置"},
            "content_id": {"type": "string"}}, "required": []},
    },
    {
        "type": "function",
        "name": "read_skill",
        "description": (
            "制作の作法が定義されたスキル文書を読む。name省略で一覧、指定で本文。"
            "まとまった制作・編集（LP作成、デザイン変更など）を自分でやる前に、該当スキルがあれば読んで作法に従う。"
        ),
        "parameters": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "例: build"}},
            "required": [],
        },
    },
]


class LiveSessionRequest(BaseModel):
    standalone_call: bool = False
    microphone: Literal['laptop', 'pinebuds', 'default'] = 'default'
    preview_only: bool = False
    server_delegation: bool = True   # kept for older apps; the server's sideband always answers (Responses delegation)
    sdp: str = Field(default='', max_length=65536)
    room_id: str
    device: bool = False   # kept for older apps (the Atom speaker, retired 2026-10-25)
    provider: Literal['openai'] = 'openai'
    timezone: str = Field(default='Asia/Tokyo', max_length=128)


@router.post('/live/preview-session')
async def create_preview_session(request: Request, body: LiveSessionRequest):
    body.preview_only = True
    return await create_live_session(request, body)


@router.post('/live/session')
async def create_live_session(request: Request, body: LiveSessionRequest):
    from app.services.voice_live import session_config, register, bind_session, close
    from uuid import uuid4
    user = _get_user(request)
    chat = ChatService()
    if not await chat.get_room(body.room_id, user.user_id):
        raise HTTPException(403, '部屋へのアクセス権がありません')
    if not body.sdp:
        raise HTTPException(422, 'SDP is required for Live 1')
    if not settings.OPENAI_API_KEY:
        raise HTTPException(503, 'OPENAI_API_KEY が未設定です')
    from app.services.voice_history import room_history
    # Load once, with the same room membership check as ordinary chat history.
    # A failed read must not silently turn an existing room into an empty call.
    messages = await chat.get_messages(body.room_id, user.user_id, limit=96)
    history = room_history(messages)
    from app.services import room_files
    try:
        files = await room_files.listing(body.room_id, user.user_id, limit=15)
    except Exception:
        files = []
    # Dan's one core brief for this room (the same as chat Dan's), built off the loop before the session config needs it
    from app.services import voice_plain
    if not voice_plain.enabled():   # plain calls do not give the backend this brief (voice_plain)
        from app.services.dan_core import shared
        await asyncio.to_thread(shared, body.room_id, user.user_id)
    from app.services import voice_editor   # whether the room is a work's room in the editor, read off the loop (cached)
    await asyncio.to_thread(voice_editor.call_editor, body.room_id)
    from app.services import prompt_store
    with prompt_store.observed_reads() as reads:
        config = session_config(history, timezone=body.timezone, files=files, room_id=body.room_id,
                                user_id=user.user_id, standalone_call=body.standalone_call and not body.preview_only)
    if body.standalone_call:
        from app.services.voice_live import speech_wake
        config.update(speech_wake(body.microphone))
    backend = config.pop('_backend', None)   # the Responses spec the server itself runs when Jev routes the delegations (voice_router)
    if body.preview_only:
        from app.services.owner import resolve_owner_user_id
        from app.services.voice_router import session_delegation
        if user.user_id != resolve_owner_user_id():
            raise HTTPException(403, '本人の画面から試してください。')
        # A client-only delegation has no server, tools, job registry or after-call handler.
        config['delegation'] = session_delegation()
    pending_id = 'pending-' + uuid4().hex
    if not body.preview_only:
        register(pending_id, user.user_id, room_id=body.room_id)
    bound = False
    try:
        async with httpx.AsyncClient(timeout=40) as client:
            response = await client.post('https://api.openai.com/v1/live/sessions',
                headers={'Authorization': 'Bearer ' + settings.OPENAI_API_KEY},
                json={'session': config,
                    'transport': {'type': 'webrtc', 'sdp': body.sdp}})
        data = response.json()
        if response.status_code not in (200, 201) or not data.get('session', {}).get('id') or not data.get('transport', {}).get('sdp'):
            logger.error('Live session rejected: status=%s request_id=%s detail=%s', response.status_code, response.headers.get('x-request-id'), str((data.get('error') or {}).get('message') or data)[:200])
            raise HTTPException(502, 'Live 1への接続に失敗しました')
        if body.preview_only:
            return {'session': {'id': data['session']['id']}, 'transport': data['transport'], 'preview_only': True, 'prompts': list(reads)}
        bind_session(pending_id, data['session']['id'])
        bound = True
        if body.standalone_call:
            from app.services.voice_live import get_session
            get_session(data['session']['id'], user.user_id)['standalone_call'] = True
        # The backend model's function calls arrive only on the server's own connection to the call: it always answers them.
        from app.services import voice_sideband
        voice_sideband.note(data['session']['id'], body.room_id, 'voice_configured', prompts=list(reads))
        owned = voice_sideband.attach(data['session']['id'], user.user_id, body.room_id, settings.OPENAI_API_KEY, own=True, backend=backend)
        # Dan's tools for this call start loading now (a few seconds), not when the backend first needs one
        from app.services import voice_tools
        voice_tools.warm(user.user_id, body.room_id)
        return {'session': {'id': data['session']['id']}, 'transport': data['transport'], 'model': config['model'], 'server_delegation': owned}
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, 'Live 1への接続に失敗しました') from exc
    finally:
        if not bound and not body.preview_only:
            close(pending_id, user.user_id)


class PlaybackEntry(BaseModel):
    at: int = Field(ge=0)
    event: Literal['track', 'start', 'resume', 'pause', 'release', 'output', 'state', 'context',
                   'processor', 'graph-error', 'silent-graph', 'playing', 'blocked', 'sample', 'end']
    context: Literal['running', 'suspended', 'closed', 'interrupted']
    path: Literal['graph', 'element']
    muted: bool
    paused: bool
    held: bool
    sounding: bool


class PlaybackReport(BaseModel):
    session_id: str = Field(min_length=1, max_length=200)
    entries: list[PlaybackEntry] = Field(min_length=1, max_length=24)


@router.post('/live/backend/playback')
async def record_playback(body: PlaybackReport, request: Request):
    from app.services import voice_live, voice_sideband
    state = voice_live.get_session(body.session_id, _get_user(request).user_id)
    if not state:
        raise HTTPException(403, 'この音声接続を確認できません')
    voice_sideband.note(body.session_id, state['room_id'], 'browser_playback',
                        entries=[entry.model_dump() for entry in body.entries])
    return {'accepted': True}


class SketchFrame(BaseModel):
    session_id: str = Field(min_length=1, max_length=200)
    number: int = Field(ge=0)
    jpeg: str = Field(min_length=4, max_length=1000000)


@router.post('/live/backend/sketch/{room_id}')
async def receive_sketch(room_id: str, body: SketchFrame, request: Request):
    from app.services import voice_live, voice_router
    state = voice_live.get_session(body.session_id, _get_user(request).user_id)
    if not state or state.get('room_id') != room_id:
        raise HTTPException(403, 'この部屋の音声接続を確認できません')
    board = state.get('sketch')
    if board is None or not voice_router.enabled():
        raise HTTPException(409, '絵を受け取る準備ができていません')
    try:
        return {'accepted': await board.receive(body.number, body.jpeg)}
    except (ValueError, OSError) as exc:
        raise HTTPException(422, '絵を読み込めませんでした') from exc


class ScreenPicture(BaseModel):
    ago_ms: int = Field(ge=0, le=600000)
    jpeg: str = Field(min_length=4, max_length=1500000)
    surface: str = Field(default='', max_length=20)


class ScreenPictures(BaseModel):
    session_id: str = Field(min_length=1, max_length=200)
    want_id: str = Field(min_length=1, max_length=40)
    frames: list[ScreenPicture] = Field(default_factory=list, max_length=8)


class ScreenSession(BaseModel):
    session_id: str = Field(min_length=1, max_length=200)
    surface: str = Field(default='', max_length=20)


def _owner_screen(room_id, session_id, request):
    from app.services import voice_live, voice_router
    state = voice_live.get_session(session_id, _get_user(request).user_id)
    if not state or state.get('room_id') != room_id:
        raise HTTPException(403, 'この部屋の音声接続を確認できません')
    screen = state.get('owner_screen')
    if screen is None or not voice_router.enabled():
        raise HTTPException(409, '画面を受け取る準備ができていません')
    return screen


@router.post('/live/backend/screen/{room_id}/start')
async def start_owner_screen(room_id: str, body: ScreenSession, request: Request):
    """The owner began to show his screen in the call (components/voice/call-owner-screen.tsx). The page keeps the
    pictures; nothing is said to the speech model (app/services/voice_owner_screen.py)."""
    _owner_screen(room_id, body.session_id, request).start(body.surface)
    return {'started': True}


@router.post('/live/backend/screen/{room_id}/stop')
async def stop_owner_screen(room_id: str, body: ScreenSession, request: Request):
    return {'stopped': _owner_screen(room_id, body.session_id, request).stop()}


@router.post('/live/backend/screen/{room_id}/wait')
async def wait_owner_screen(room_id: str, body: ScreenSession, request: Request):
    """The page's long poll: answered when a request in the call needs the screen (Jev's choice, voice_router)."""
    screen = _owner_screen(room_id, body.session_id, request)
    return {'want': await screen.next_want() if screen.sharing() else None, 'sharing': screen.sharing()}


@router.post('/live/backend/screen/{room_id}')
async def receive_owner_screen(room_id: str, body: ScreenPictures, request: Request):
    screen = _owner_screen(room_id, body.session_id, request)
    try:
        return {'accepted': screen.receive(body.want_id, [f.model_dump() for f in body.frames])}
    except (ValueError, OSError) as exc:
        raise HTTPException(422, '画面の絵を読み込めませんでした') from exc


@router.get('/live/backend/routing')
async def live_routing(session_id: str, request: Request, after: str = ""):
    """Read the same session-local decisions used by the call map."""
    from app.services import voice_live
    from app.services.call_flow import snapshot
    state = voice_live.get_session(session_id, _get_user(request).user_id)
    if not state:
        raise HTTPException(404, 'この通話は終了しました。')
    dialogue = state.get('dialogue')
    if dialogue is None:
        return {'turns': []}
    # Wait only while the transcript and the last observed decision are unchanged.
    import asyncio
    def revision():
        last = dialogue.routing_events[-1] if dialogue.routing_events else None
        return f"{len(dialogue.history)}-{dialogue.history_chars}-{len(dialogue.routing_events)}-{hash(str(last))}"
    for _ in range(80):
        if revision() != after:
            return {**snapshot(dialogue), "revision": revision()}
        await asyncio.sleep(.075)
    return {"revision": after}


class LiveFocus(BaseModel):
    session_id: str = Field(min_length=1, max_length=200)
    room_id: str = Field(min_length=1, max_length=80)


@router.post('/live/backend/focus')
async def receive_focus(body: LiveFocus, request: Request):
    """The room on the owner's screen during a call (components/voice/call-provider.tsx). One call moves between timelines
    and chats; the work he asks for goes to the room he looks at (voice_sideband.Dialogue.set_focus, voice_router.work_room)."""
    from app.services import voice_live
    from app.services.voice_sideband import note
    user = _get_user(request)
    state = voice_live.get_session(body.session_id, user.user_id)
    if not state:
        raise HTTPException(404, 'この音声接続は見つかりません')
    room = await ChatService().get_room(body.room_id, user.user_id)
    if not room:
        raise HTTPException(403, 'この部屋へのアクセス権がありません')
    dialogue = state.get('dialogue')
    if dialogue is None:
        return {'accepted': False}
    if getattr(dialogue, 'shown', '') and body.room_id == state.get('room_id'):
        # The call screen tells its own room again whenever the window comes back; what he had opened there still holds.
        return {'accepted': True, 'changed': False}
    title = ''
    try:
        from app.services.project_service import ProjectService
        project = await ProjectService().get_project_by_room_id(body.room_id)
        title = str((project or {}).get('title') or '').removeprefix('ダン開発室: ')
    except Exception:
        pass
    changed = await asyncio.to_thread(dialogue.set_focus, body.room_id, title)
    if changed:
        note(body.session_id, state.get('room_id'), 'focus_changed', focus_room=body.room_id,
             editor=bool(getattr(dialogue, 'editor', None)), same_room=body.room_id == state.get('room_id'))
    return {'accepted': True, 'changed': changed}


class LiveCloseRequest(BaseModel):
    session_id: str

@router.post('/live/backend/close')
async def close_live_backend(request: Request, body: LiveCloseRequest):
    from app.services.voice_live import close
    user=_get_user(request)
    try: close(body.session_id,user.user_id)
    except ValueError as exc: raise HTTPException(409,str(exc)) from exc
    return {'closed':True}


class CommandCenterRequest(BaseModel):
    room_id: str
    args: dict


@router.post("/command-center")
async def command_center(request: Request, body: CommandCenterRequest):
    from app.services.command_center import execute
    user = _get_user(request)
    try:
        return await execute(body.args, body.room_id, user.user_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ------------------------------------------------------- artifact editing
#
# V2: 成果物編集ツール群（scratch実験で実証済みの一式の本番移植）。
# チャットのプレビューiframeはクロスオリジン(postMessage方式)のため、
# 編集・撮影・検査はすべてサーバー側で実行し、フロントは編集後に
# プレビューの contentVersion を bump して再読込で見せる。

import asyncio
import base64
import re as _re
import subprocess


# ------------------------------------------------------------- transcript

_BACKCHANNEL = _re.compile(r'(?:(?:はい|ええ|うん|ん|え|ああ|あー|あ|うんうん|はいはい|なるほど|そうですね|ほう)[。、．,.!！?？…ー〜\s]*)+')


def voice_text(content):
    """One transcribed segment as it should read: the recognizer starts a continuation with the punctuation that ended
    the previous segment (「、スマホで…」「。で、」)."""
    return (content or '').strip().lstrip('、。，．,.？?！! 　').strip()


def is_backchannel(text):
    return bool(_BACKCHANNEL.fullmatch(text))


class TranscriptRequest(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(min_length=1, max_length=8000)
    created_at: Optional[datetime] = None
    session_id: Optional[str] = Field(default=None, max_length=200)
    audio_endpoint: Optional[str] = Field(default=None, pattern="^(pin|phone)$")


@router.post("/{room_id}")
async def add_voice_transcript(room_id: str, request: Request, body: TranscriptRequest):
    """音声会話の1発話を部屋の履歴に保存する（🎙マーク付き）。

    sender_type は human/ai を使い分けるので、チャットUIでは通常の
    ユーザー/ダンの吹き出しとして時系列に並ぶ。ダン（CLI）は後のターンで
    この履歴を読めるため、音声↔テキストの記憶が部屋単位で繋がる。
    """
    user = _get_user(request)
    sender_type = "human" if body.role == "user" else "ai"
    text = voice_text(body.content)
    # Dan's bare backchannels (「はい。」「ん。」) are not kept: 97 of 151 of Dan's lines in one call were those, each its own
    # bubble between the owner's words (2026-09-27). They are sound, not content.
    if not text or (sender_type == "ai" and is_backchannel(text)):
        return {"ok": True, "id": None, "skipped": True}
    content = f"🎙 {text}"
    svc = ChatService()
    try:
        message = await svc.send_message(room_id, user.user_id, content, sender_type=sender_type,
            created_at=body.created_at.isoformat() if body.created_at else None,
            ai_context={"voice_session_id": body.session_id, "audio_endpoint": body.audio_endpoint} if body.session_id else None)
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))
    if body.session_id and message.get('id'):
        import asyncio
        from app.services import draft_voice_history
        await asyncio.to_thread(draft_voice_history.save, user.user_id, None, 'live', body.session_id,
                                message['id'], body.role, {'text': text, 'room': room_id},
                                at=body.created_at.timestamp() if body.created_at else None)
    return {"ok": True, "id": message.get("id")}
