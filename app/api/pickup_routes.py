"""Chatwork arrival signal. Only verified events can enter the owner's queue."""
import asyncio
import base64
import hashlib
import hmac
import json
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

router = APIRouter(prefix='/conversation-pickup')


@router.post('/chatwork')
async def chatwork_event(request: Request):
    from app.services import pickup_sources
    from app.services.credentials_service import get_credentials_service
    from app.services.owner import resolve_owner_user_id
    owner = await asyncio.to_thread(resolve_owner_user_id)
    if not owner:
        raise HTTPException(503)
    sig = request.headers.get('x-chatworkwebhooksignature', '')
    if len(sig) != 44:
        raise HTTPException(401)
    cred = await get_credentials_service().get_credential(owner, 'chatwork_pickup_webhook')
    if not cred or not cred.get('password'):
        raise HTTPException(503)
    body = bytearray()
    async for block in request.stream():
        body.extend(block)
        if len(body) > 256000:
            raise HTTPException(413)
    want = base64.b64encode(hmac.digest(base64.b64decode(cred['password'], validate=True), body, hashlib.sha256)).decode()
    if not hmac.compare_digest(sig, want):
        raise HTTPException(401)
    data = json.loads(body)
    if data.get('webhook_event_type') != 'message_created':
        return {'ok': True}
    event = data['webhook_event']
    rid, mid = str(event['room_id']), str(event['message_id'])
    if not rid.isdecimal() or not mid.isdecimal():
        raise HTTPException(400)
    path = Path.home()/'.dan'/'conversation-pickup'/'events.sqlite'
    if not path.exists():
        raise HTTPException(503)

    def save():
        q = pickup_sources.Queue(path)
        try:
            if event['send_time'] >= q.value('start'):
                with q.db:
                    # Use verified identifiers as hints. The worker reads the room and sender through its own API.
                    q.put('cw-signal:' + rid, mid)
        finally:
            q.db.close()
    await asyncio.to_thread(save)
    return {'ok': True}
