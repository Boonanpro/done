"""Pass an open proposal and a spoken request to the same Dan that works in chat."""
import asyncio
from uuid import UUID
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field

from app.services import command_job_state, draft_voice_history, prompt_store
from app.services.outbound_message_service import OutboundMessageService


class Request(BaseModel):
    id: UUID
    room: UUID | None = None
    proposal: UUID | None = None
    session: UUID | None = None
    provider: Literal['live', 'gemini'] | None = None
    instruction: str = Field(min_length=1, max_length=3000)
    body: str = Field(max_length=32000)
    stored_body: str | None = Field(default=None, max_length=32000)


def room_context(user, room, proposal, session):
    service = OutboundMessageService()
    if proposal:
        row = service.get(str(proposal), user)
        if not row or row['status'] != 'pending' or str(row['source_room_id']) != str(room):
            raise ValueError('この部屋の送信案を確認できませんでした')
    else:
        rows = [r for r in service.list_for_room(room, 'pending') if str(r['user_id']) == str(user)]
        row = rows[0] if len(rows) == 1 else None
    return {'proposal': row['id'] if row else None, 'session': session, 'provider':'live',
            'room': str(room)}


def context_note(context):
    return prompt_store.fill('work/open-draft', card=context.get('proposal') or '対象は部屋の履歴と本人の発言から確認')


async def submit(request, user):
    if not request.proposal:
        from app.services.chat_service import ChatService
        if not request.room or not await ChatService().is_room_member(str(request.room), user):
            raise ValueError('この部屋で通話を始められません')
        room = str(request.room)
        context = await asyncio.to_thread(room_context, user, room, None, str(request.session or request.id))
        context.update(provider=request.provider or 'live', mode='room', room=room)
        return await handoff(user, room, context, request.instruction)
    svc = OutboundMessageService()
    pid = str(request.proposal)
    row = await asyncio.to_thread(svc.get, pid, user)
    if not row or row['status'] != 'pending':
        raise ValueError('この送信案は編集できません')
    if request.body != row['content']:
        if request.stored_body != row['content']:
            raise ValueError('別の画面で本文が変わりました。最新の本文で頼み直してください')
        row = await asyncio.to_thread(svc.update_draft, pid, user, body=request.body, expected_body=request.stored_body)
    identity = dict(proposal=pid, session=str(request.session or request.id), provider=request.provider or 'live')
    return await handoff(user, row['source_room_id'], identity, request.instruction)


async def handoff(user, room, identity, instruction):
    from app.services.voice_router import start_chat_dan
    rows = await asyncio.to_thread(draft_voice_history.search, user, '', identity['session'], 100)
    rows.reverse()
    turns = [{'role':r['kind'], 'text':r['text']} for r in rows if r['session']==identity['session'] and r['kind'] in ('user','assistant')]
    reply = await start_chat_dan(user, room, turns, instruction, draft_context=identity)
    if not reply.get('accepted'):
        raise ValueError(reply.get('error') or '部屋のダンが作業を受け付けられませんでした')
    return reply['receipt']['id']


async def start(request, user):
    # The request id is generated once by the client. Concurrent submissions share the receipt.
    key = (user, request.id)
    task = pending.get(key)
    if task is None:
        task = pending[key] = asyncio.create_task(submit(request, user))
        asyncio.get_running_loop().call_later(1200, pending.pop, key, None)
    try:
        job_id = await asyncio.shield(task)
    except ValueError as err:
        raise HTTPException(409, str(err)) from err
    return {'id': job_id}


pending = {}


def poll(key, user):
    job = command_job_state.read(str(key))
    if not job or job.get('user_id') != user or not job.get('draft_context'):
        raise HTTPException(404, '作業を確認できませんでした')
    saved_change = job.get('proposal_change')
    if saved_change and job['state'] == 'completed':
        saved = OutboundMessageService().get(saved_change['proposal'], user)
        if saved:
            return {**saved_change, 'state':'done','saved':saved}
    if job['state'] == 'completed' and job['draft_context'].get('mode') == 'room':
        return {'state': 'done', 'message': job.get('result') or '', 'attachments': [],
                'to': None, 'subject': None, 'before': '', 'after': ''}
    if job['state'] in command_job_state.TERMINAL or job['state'] == 'awaiting_confirmation':
        return {'state':'error', 'message':str(job.get('result') or job.get('error') or '送信案の変更を確認できませんでした')[:500]}
    return {'state':'working'}

def note_change(job, original, row):
    if original == row:
        return
    initial = job.get('draft_original') or original
    old = initial['content']
    new = row['content']
    urls = {f['url'] for f in initial['action_data'].get('attachments') or []}
    attachments = [f for f in row['action_data'].get('attachments') or [] if f['url'] not in urls]
    append = new.startswith(old)
    change = dict(proposal=row['id'], before='' if append else old, after=new[len(old):].lstrip('\n') if append else new,
                  to=row['action_data'].get('to') if row['action_data'].get('to') != initial['action_data'].get('to') else None,
                  subject=row['action_data'].get('subject') if row['action_data'].get('subject') != initial['action_data'].get('subject') else None,
                  attachments=attachments)
    def changed(current):
        current.setdefault('draft_original', {'content': old, 'action_data': initial['action_data']})
        current['proposal_change'] = change
    command_job_state.change(job['id'], changed)
    ctx = job['draft_context']
    draft_voice_history.save(job['user_id'], row['id'], ctx['provider'], ctx['session'], row['updated_at'],
                             'edit', dict(before=original['content'], after=new, attachments=attachments))
