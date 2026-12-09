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
    dict(name='prepare_draft', description='本人が頼んだ仕事をこの部屋のダンに渡す。',
         parameters={'type':'object','properties':{'instruction':{'type':'string'}},'required':['instruction']}),
    dict(name='read_draft', description='今開いている送信案の内容を読む。',
         parameters={'type':'object','properties':{}}),
]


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
                    'response_modalities': ['AUDIO'], 'input_audio_transcription': {}, 'output_audio_transcription': {}, 'system_instruction': instructions,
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
