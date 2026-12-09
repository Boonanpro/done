"""Prepare one bounded change to an open outbound draft. No delivery tools."""
import asyncio
import json
import re
import tempfile
import time
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field

from app.services import prompt_store
from app.services.email_attachments import FILE_URL, upload_path
from app.services.outbound_message_service import OutboundMessageService


class Request(BaseModel):
    id: UUID
    proposal: UUID | None = None
    instruction: str = Field(min_length=1, max_length=3000)
    operation: Literal['document', 'attach', 'update', 'research', 'combined'] = 'combined'
    sources: list[Literal['files', 'calendar', 'mail']] = Field(default_factory=list, max_length=3)
    keyword: str = Field(default='', max_length=160)
    start_date: str | None = Field(default=None, pattern=r'^\d{4}-\d{2}-\d{2}$')
    body: str = Field(max_length=32000)
    stored_body: str | None = Field(default=None, max_length=32000)
    subject: str = Field(default='', max_length=500)
    to: str = Field(default='', max_length=500)


class Change(BaseModel):
    error: str = ''
    before: str = Field(default='', max_length=32000)
    after: str = Field(default='', max_length=32000)
    subject: str | None = Field(default=None, max_length=500)
    to: str | None = Field(default=None, max_length=320)
    document_title: str = Field(default='', max_length=110)
    document_text: str = Field(default='', max_length=30000)
    file_index: int | None = Field(default=None, ge=0)


def edited_body(body, change):
    if not change.before:
        return body + ('\n' if body and change.after else '') + change.after
    if body.count(change.before) != 1:
        raise ValueError('同じ箇所が手で直されたので、今の本文でもう一度頼んでください')
    return body.replace(change.before, change.after, 1)


def normalize_body(body, change):
    # A writer can give back the entire edited paragraph sequence in the append field.
    # Reduce it to the changed span so a simultaneous edit elsewhere survives.
    if not body or not change.after or change.before and change.before != body:
        return
    first, last = body.splitlines()[0], body.splitlines()[-1]
    if change.before != body and not (first and change.after.startswith(first) or last and change.after.endswith(last)):
        return
    from os.path import commonprefix
    after = change.after
    prefix = len(commonprefix((body, after)))
    suffix = len(commonprefix((body[prefix:][::-1], after[prefix:][::-1])))
    stop = len(body) - suffix
    new_stop = len(after) - suffix
    if prefix == stop and prefix == len(body):
        change.before, change.after = '', after[prefix:].lstrip('\n')
        return
    while prefix and (not body[prefix:stop] or body.count(body[prefix:stop]) != 1):
        prefix -= 1
    while stop < len(body) and (not body[prefix:stop] or body.count(body[prefix:stop]) != 1):
        stop += 1
        new_stop += 1
    change.before, change.after = body[prefix:stop], after[prefix:new_stop]


async def evidence(request, user, row):
    from app.services import room_files
    from app.services.calendar_service import CalendarService
    from app.services.chat_artifact_service import ChatArtifactService
    from app.services import contact_read
    files, facts = [], {}
    sources = set(request.sources)
    if request.operation == 'attach':
        sources.add('files')
    for source in sources:
        if source == 'files':
            if row:
                for f in await room_files.listing(row['source_room_id'], user, limit=80):
                    files.append({'name': f['label'] or f['name'], 'url': FILE_URL + f['name']})
                artifacts = ChatArtifactService()
                same_room = await artifacts.list(user, room_id=row['source_room_id'])
                room_ids = {a['id'] for a in same_room}
                other = await artifacts.list(user, limit=100)
                for art in [*same_room, *(a for a in other if a['id'] not in room_ids)]:
                    label = art.get('label') or art['slug']
                    original = art.get('preview_url') or ''
                    if original.startswith(FILE_URL):
                        files.append({'name': label, 'url': original})
                    elif art.get('delivery_url'):
                        files.append({'name': label + '（リンク）', 'link': art['delivery_url']})
                previous = await asyncio.to_thread(lambda: OutboundMessageService().sb.table('dan_proposals')
                    .select('action_data').eq('type', 'outbound').eq('user_id', user)
                    .order('updated_at', desc=True).limit(100).execute())
                seen = {f['url'] for f in files if 'url' in f}
                for draft in previous.data or []:
                    for attachment in (draft.get('action_data') or {}).get('attachments') or []:
                        url = attachment.get('url') or ''
                        if url.startswith(FILE_URL) and url not in seen:
                            files.append({'name': attachment.get('name') or url.split('/')[-1], 'url': url})
                            seen.add(url)
            else:
                files = [{'name': '撮影手順書.txt', 'text': '撮影手順書\n水平を確認し、音声を10秒確認してから収録する。'},
                         {'name': '会場案内.txt', 'text': '会場案内\n青葉スタジオの入口は東側です。'}]
            facts['files'] = [{'file_index': i, 'title': f['name']} for i, f in enumerate(files)]
        elif source == 'calendar':
            if row:
                found = await asyncio.to_thread(CalendarService().get_events_with_source, user, 14, 45,
                                                start_date=request.start_date)
                if not found['source'] or found['source'].get('failed'):
                    raise ValueError('予定をすべて確認できませんでした')
                facts[source] = found['events']
            else:
                facts[source] = ['練習用の撮影打ち合わせは12月15日14時、青葉スタジオ。編集会議は12月16日11時。']
        elif source == 'mail':
            if row:
                found = await contact_read.mail(request.keyword)
                facts[source] = contact_read.mail_digest(found)[:9000]
            else:
                facts[source] = ['練習用受信メール。中村さん「納品形式はMP4、締切は12月18日です。控室はさくらです。」']
    return files, facts


async def decide(request, facts):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from openai import AsyncOpenAI
    from app.config import settings
    data = {'request': request.instruction, 'body': request.body, 'to': request.to, 'subject': request.subject,
            'operation': request.operation, 'evidence': facts, 'today': datetime.now(ZoneInfo('Asia/Tokyo')).date().isoformat()}
    mode = request.operation if request.operation in ('document', 'research') else 'edit'
    format = {'type': 'json_object'}
    if mode in ('document', 'research'):
        fields = ('document_title', 'document_text', 'error') if mode == 'document' else ('before', 'after', 'quote', 'error')
        format = {'type': 'json_schema', 'json_schema': {'name': mode, 'strict': True,
                  'schema': {'type': 'object', 'properties': {k: {'type': 'string'} for k in fields},
                             'required': list(fields), 'additionalProperties': False}}}
    async with AsyncOpenAI(api_key=settings.OPENAI_API_KEY, timeout=40, max_retries=0) as client:
        response = await client.chat.completions.create(model='gpt-5.4-mini', reasoning_effort='none',
            response_format=format, max_completion_tokens=4500,
            messages=[{'role': 'system', 'content': prompt_store.sections('call/draft-work')[mode]},
                      {'role': 'user', 'content': json.dumps(data, ensure_ascii=False)}])
    value = json.loads(response.choices[0].message.content or '{}')
    if mode == 'research' and not value.get('error'):
        if not facts or not value.get('quote', '').strip():
            raise ValueError('本文に使える予定やメールを確認できませんでした')
    return Change.model_validate(value)


def stage(change, files, ad, folder):
    from app.api.file_routes import UPLOAD_DIR
    from app.services.email_attachments import stage_files
    sources, names = [], []
    if change.document_text:
        from docx import Document
        name = re.sub(r'[^\w、（） -]', '', change.document_title).strip()[:80] or '資料'
        doc = Document()
        doc.add_heading(change.document_title or '資料', 0)
        paragraphs = change.document_text.strip().splitlines()
        if paragraphs and paragraphs[0].strip(' #') == change.document_title:
            paragraphs.pop(0)
        for paragraph in paragraphs:
            doc.add_paragraph(paragraph)
        path = folder / (name + '.docx')
        doc.save(path)
        sources.append(str(path))
        names.append(path.name)
    if change.file_index is not None:
        if change.file_index >= len(files):
            raise ValueError('指定された資料が見つかりません')
        f = files[change.file_index]
        if 'url' in f:
            path = upload_path(f['url'], UPLOAD_DIR)
            name = f['name']
            if not name.endswith(path.suffix):
                name += path.suffix
        else:
            name = (re.sub(r'[^\w、（） .-]', '', f['name'])[:90] or '成果物') + ('.txt' if 'link' in f else '')
            path = folder / name
            path.write_text(f.get('link') or f['text'], encoding='utf-8')
        sources.append(str(path))
        names.append(name)
    if not sources:
        return []
    if ad.get('channel', 'email') == 'email':
        result = stage_files(sources)
    elif ad.get('channel') == 'collab':
        room = (ad.get('reply_to') or {}).get('collab_room_id') or (ad.get('target') or {}).get('collab_room_id')
        result = OutboundMessageService()._stage_collab_attachments(room, sources)
    else:
        raise ValueError('この送信手段ではファイルを添付できません')
    for item, name in zip(result, names):
        item['name'] = name
    return result


def apply(service, user, original, request, change, added):
    row = service.get(str(request.proposal), user)
    if not row or row['status'] != 'pending':
        raise ValueError('この送信案の編集は終了しました')
    ad = dict(row['action_data'])
    body = row['content']
    if body == original['content']:
        body = request.body

    body = edited_body(body, change)
    if not body.strip() or len(body) > 32000:
        raise ValueError('本文の長さを確認してください')
    for field in ('to', 'subject'):
        value = getattr(change, field)
        if value is not None:
            if ad.get('channel') != 'email':
                raise ValueError('宛先・件名を変更できるのはメールの送信案です')
            if (ad.get(field) or '') != (original['action_data'].get(field) or '') and ad.get(field) != value:
                raise ValueError('宛先か件名が別の画面で変更されました')
            if field == 'to' and value != ad.get('to'):
                ad.update(to_name=None, reply_to=None, in_reply_to=None, target=None)
            ad[field] = value
    previous = ad.get('attachments') or []
    if sum(int(f.get('size') or 0) for f in previous + added) > 20 * 1024 * 1024:
        raise ValueError('添付の合計は20MB以内にしてください')
    ad.update(attachments=previous + added, revision=int(ad.get('revision') or 1) + 1, user_edited=True,
              ack_status='pending', pending_update=None)
    from app.services.outbound_message_service import _now, channel_label
    title = f"{channel_label(ad.get('channel'))}: {ad.get('to_name') or ad.get('to')}"
    if ad.get('subject'):
        title += ' / ' + ad['subject']
    updated = service.sb.table('dan_proposals').update(dict(content=body, action_data=ad, title=title[:255], updated_at=_now())
        ).eq('id', row['id']).eq('user_id', user).eq('status', 'pending').eq('updated_at', row['updated_at']).execute()
    if not updated.data:
        raise ValueError('別の編集と重なりました。本文を確認して頼み直してください')
    return updated.data[0]


async def prepare(request, user):
    service, row = None, None
    if request.proposal:
        service = OutboundMessageService()
        row = await asyncio.to_thread(service.get, str(request.proposal), user)
        if not row or row.get('status') != 'pending':
            raise ValueError('この送信案は編集できません')
        if request.stored_body is None or row['content'] not in (request.stored_body, request.body):
            raise ValueError('別の画面で本文が変わりました。最新の本文で頼み直してください')
    files, facts = await evidence(request, user, row)
    matches = [i for i, f in enumerate(files) if Path(f['name']).stem.casefold() in request.instruction.casefold()]
    if request.operation == 'attach' and len(matches) == 1:
        index = matches[0]
        change = Change(file_index=index, after=f"「{files[index]['name']}」を添付しました。")
    else:
        change = await decide(request, facts)
    if change.error:
        raise ValueError(change.error[:250])
    if change.to == request.to:
        change.to = None
    if change.subject == request.subject:
        change.subject = None
    if change.to is not None and change.to.casefold() not in request.instruction.casefold():
        raise ValueError('変更先のメールアドレスを確認してください')
    if (change.subject is not None or change.to is not None) and request.operation not in ('combined', 'update'):
        raise ValueError('宛先か件名が変わるため、送信案を確認してください')
    if change.to is not None and not re.fullmatch(r'[^\s@<>;,]+@[^\s@<>;,]+\.[^\s@<>;,]+', change.to):
        raise ValueError('宛先のメールアドレスを教えてください')
    if change.subject is not None and any(c in change.subject for c in '\r\n'):
        raise ValueError('件名は一行で指定してください')
    if not any((change.after, change.before, change.to, change.subject, change.document_text, change.file_index is not None)):
        raise ValueError('変更箇所を特定できませんでした')
    if request.operation == 'document' and not change.document_text:
        raise ValueError('文書の原稿を準備できませんでした')
    if request.operation == 'attach' and change.file_index is None:
        raise ValueError('一致する資料を特定できませんでした')
    if change.document_text and not change.before and (not change.after or change.after.strip() in change.document_text):
        change.after = f"「{change.document_title or '資料'}」を添付しました。"
    normalize_body(request.body, change)
    edited_body(request.body, change)
    with tempfile.TemporaryDirectory() as folder:
        added = await asyncio.to_thread(stage, change, files, row['action_data'] if row else {}, Path(folder))
    try:
        saved = await asyncio.to_thread(apply, service, user, row, request, change, added) if row else None
    except ValueError:
        # A confirmed conflict left the newly staged copies unreferenced. On an unknown
        # network outcome keep them, since the database may already reference them.
        from app.api.file_routes import UPLOAD_DIR
        for file in added:
            if file['url'].startswith(FILE_URL):
                upload_path(file['url'], UPLOAD_DIR).unlink(missing_ok=True)
        raise
    return {'state': 'done', 'before': change.before, 'after': change.after, 'subject': change.subject,
            'to': change.to, 'attachments': added, 'saved': saved}


# Requests have an owner and a client-generated ID. Re-polling and reconnecting never repeat a mutation.
jobs = {}


async def run(request, user):
    try:
        return await asyncio.wait_for(prepare(request, user), 100)
    except ValueError as exc:
        return {'state': 'error', 'message': str(exc)[:250]}
    except Exception:
        import logging
        logging.getLogger(__name__).exception('Draft preparation failed')
        return {'state': 'error', 'message': '資料の準備が途中で止まりました。送信案を確認してください'}


def start(request, user):
    key = (user, request.id)
    for k, (t, task) in list(jobs.items()):
        if task.done() and t < time.monotonic() - 1200:
            del jobs[k]
    if key not in jobs:
        if sum(not task.done() for _, task in jobs.values()) >= 12:
            raise HTTPException(429, '作業が混み合っています')
        jobs[key] = (time.monotonic(), asyncio.create_task(run(request, user)))
    return {'id': str(request.id)}


def poll(key, user):
    record = jobs.get((user, key))
    if record is None:
        raise HTTPException(404, '作業の結果を取得できません。送信案を確認してください')
    return record[1].result() if record[1].done() else {'state': 'working'}
