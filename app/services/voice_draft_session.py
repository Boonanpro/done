"""Short-lived connections for the two speech editors. Neither has a delivery tool."""
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import HTTPException
from google import genai

from app.config import settings
from app.services import prompt_store
from app.services.editor_live import parse_session_response
from app.services.voice_settings import snapshot

TOOLS = [
    dict(name="prepare_draft", description="資料作成・ファイル添付・宛先や件名の変更・調べて本文を直す頼みを、会話を続けながらダンに渡す。",
         parameters={"type": "object", "properties": {
             "instruction": {"type": "string", "description": "本人の頼みと必要な直前の文脈"},
             "operation": {"type": "string", "enum": ["document", "attach", "update", "research", "combined"],
                           "description": "新規作成して添付は document。既にある資料だけを探して添付は attach。宛先・件名は update。予定・メールを読んで本文を直す時は research。独立した複数の依頼は combined。"},
             "sources": {"type": "array", "items": {"type": "string", "enum": ["files", "calendar", "mail"]}},
             "keyword": {"type": "string", "description": "過去のメールの差出人"},
             "start_date": {"type": "string", "description": "予定を読む初日 YYYY-MM-DD、省略時は今日"}},
             "required": ["instruction", "operation"]}),
    dict(name="read_draft", description="画面にある現在の本文を読む。",
         parameters={"type": "object", "properties": {}}),
    dict(name="replace_text", description="画面の本文で一か所だけ一致する原文を置き換える。",
         parameters={"type": "object", "properties": {
             "before": {"type": "string", "description": "置き換える範囲の原文"},
             "after": {"type": "string", "description": "差し替える文章"}},
             "required": ["before", "after"]}),
]
# The speaker selects the concrete file operation; creating and attaching one document is one request.
for name, description in [
        ('prepare_document', '新しい文書・リスト・資料を作って下書きに添付する。文書作成とその添付をまとめて頼まれた時。'),
        ('attach_file', 'すでにある資料や成果物を探して送信案に添付する。')]:
    common = TOOLS[0]['parameters']['properties']
    TOOLS.append(dict(name=name, description=description, parameters={
        'type': 'object', 'properties': {k: v for k, v in common.items() if k != 'operation'},
        'required': ['instruction']}))



async def create(provider, sdp):
    instructions = prompt_store.text('call/draft-editor')
    sections = prompt_store.parse_sections(instructions)
    if 'common' in sections and provider in sections:
        instructions = sections['common'] + '\n' + sections[provider]
    if provider == 'gemini':
        if not settings.GOOGLE_GEMINI_API_KEY:
            raise HTTPException(503, 'Gemini の接続設定がありません')
        model = 'gemini-4-live'
        now = datetime.now(timezone.utc)
        client = genai.Client(api_key=settings.GOOGLE_GEMINI_API_KEY, http_options={'api_version': 'v1alpha'})
        try:
            token = await client.aio.auth_tokens.create(config={
                'uses': 1, 'new_session_expire_time': now + timedelta(minutes=1),
                'expire_time': now + timedelta(minutes=20),
                'live_connect_constraints': {'model': model, 'config': {
                    'response_modalities': ['AUDIO'], 'system_instruction': instructions,
                    'realtime_input_config': {'automatic_activity_detection': {'disabled': True}},
                    'tools': [{'function_declarations': TOOLS}]}}})
            return {'model': model, 'token': token.name}
        except Exception:
            raise HTTPException(502, 'Gemini に接続できませんでした') from None
        finally:
            await client.aio.aclose()
            client.close()
    if not sdp:
        raise HTTPException(422, 'マイクの接続情報が必要です')
    if not settings.OPENAI_API_KEY:
        raise HTTPException(503, 'Live の接続設定がありません')
    speech = snapshot()
    config = {'model': 'gpt-live-1.1', 'instructions': instructions,
              'audio': {'output': {'voice': speech['voice']}},
              'delegation': {'type': 'responses', 'responses': {
                  'model': speech['backend_model'], 'reasoning': {'effort': speech['reasoning']},
                  'instructions': instructions, 'tools': [dict(type='function', **tool) for tool in TOOLS],
                  'parallel_tool_calls': False}}}
    async with httpx.AsyncClient(timeout=35) as client:
        try:
            response = await client.post('https://api.openai.com/v1/live/sessions',
                headers={'Authorization': f'Bearer {settings.OPENAI_API_KEY}'},
                json={'session': config, 'transport': {'type': 'webrtc', 'sdp': sdp}})
        except httpx.RequestError:
            raise HTTPException(502, 'Live に接続できませんでした') from None
    return {'model': config['model'], 'sdp': parse_session_response(response)['transport']['sdp']}
