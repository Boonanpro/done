"""Read-only call workspace. Never grant approval, infer delivery from a report or show tool logs."""
import re
from datetime import datetime, timezone, timedelta
from functools import lru_cache
from time import monotonic

from app.services import command_job_state as jobs
from app.services.voice_worker_screen import result_links


def wants_send(words):
    # This is a destination hint, never evidence of authorization. Use the last
    # answer, not a quoted question or a transcript appended to the handoff.
    text = re.sub(r'\s+', '', words.split('本人の答え:')[-1])
    if re.search(r'送(?:信)?(?:らない|しない|るな|しなくて|らず)|送るの[はを]?(?:待|やめ)|保留|取り消|送って(?:ない|ほしくない|いい[？?])', text):
        return False
    return bool(re.search(r'送(?:って|っといて|れ(?:や|よ|って|[。！!]|$)|信し(?:て|ろ|といて)|信お願い)|返信して|送付して', text))


def words_for(row):
    text = (row.get('draft_context') or {}).get('instruction') or row.get('task') or ''
    if text.startswith('通話で残った依頼の候補'):
        text = text.partition('\n')[2].split('まず本人')[0]
    return text.split('\n\n通話のここまで')[0].split('参考の直前会話')[0].strip()


def send_jobs(rows, session):
    return [j for j in rows if j.get('from_call') and j.get('state') not in jobs.TERMINAL
            and (j.get('draft_context') or {}).get('session') == session
            and (j.get('call_send') or wants_send(words_for(j)))]


def board_request(stage, key, words, **fields):
    if not getattr(getattr(stage, 'dialogue', None), 'work_board', False):
        return
    entry = stage.requests.setdefault(key, dict(id=key, words=words, created=jobs.now(), status='作業中'))
    entry.update(updated=jobs.now(), **fields)
    stage.write()


def _item(key, words, title, status, created, updated, note='', result='', cards=None):
    media = [url for _, url in result_links(result)
             if re.fullmatch(r'/api/v1/files/[a-zA-Z0-9._-]+\.(?:webp|jpg|jpeg|png|mp4|webm|mov)', url, re.I)]
    return dict(id=key, words=words, title=title, status=status, created=created, updated=updated,
                note=note[:320], result=result, cards=cards or [], media=list(dict.fromkeys(media)))


def _job(row):
    status = {'queued':'作業中','running':'作業中','awaiting_confirmation':'確認待ち',
              'waiting':'確認待ち','completed':'完了'}.get(row['state'], '止まった')
    result = row.get('result') or ''
    note = next((e['text'] for e in reversed(row.get('events', []))
                 if e.get('kind') in ('waiting','progress') and e.get('text')), '')
    if status == '完了':
        note = result
        if re.search(r'未送信です|まだ送れていません|送信できませんでした', result):
            status = '止まった'
    elif status == '止まった':
        note = row.get('error') or note
    elif status == '確認待ち':
        note = (row.get('confirmation') or {}).get('summary') or note
    words = words_for(row)
    title = row.get('title')
    if not title or title == '作業':
        title = row.get('call_project') or re.sub(r'\s+', '', words)[:24]
    return _item(row['id'], words, title, status, row['created_at'], row.get('updated_at'), note, result)


def assemble(user, room, stage, rows, cards):
    session = stage.get('session_id')
    rows = [j for j in rows if j.get('user_id') == user and j.get('origin_room_id') == room
            and not (j.get('quiet') or j.get('internal_check'))
            and (j.get('from_call') or j.get('call_remainder') or (j.get('task') or '').startswith('通話で残った依頼の候補'))]
    current = [j for j in rows if session and (j.get('draft_context') or {}).get('session') == session]
    began = stage.get('began') or min((j['created_at'] for j in current), default=jobs.now())
    rows = [j for j in rows if j in current or j['state'] not in jobs.TERMINAL or j['created_at'] >= began]
    results = {row['id']:_job(row) for row in rows}
    for req in stage.get('requests', []):
        if req.get('job') in results or req.get('hidden'):
            continue
        if req.get('job'):
            continue
        if req['status'] == '作業中' and not stage.get('active'):
            req = dict(req, status='止まった', note='通話終了時に作業の受付を確認できませんでした')
        results[req['id']] = _item(req['id'], req['words'], req.get('title') or '依頼を確認中',
                                  req['status'], req['created'], req['updated'], req.get('note',''), req.get('result',''))
    # Only cards belonging to this room and user. A card's saved state outranks
    # the worker report. A new draft never inherits another draft's approval.
    piles = {}
    for row in cards:
        if row.get('user_id') != user or row.get('source_room_id') != room or row['created_at'] < began:
            continue
        ad = row.get('action_data') or {}
        if row['type'] == 'action' and ad.get('kind') == 'confirm':
            status = {'pending':'確認待ち','approved':'作業中'}.get(row['status'],'止まった')
            if row['status'] == 'approved':
                continue
            results[row['id']] = _item(row['id'], row.get('title',''), '内容の確認', status, row['created_at'],
                row.get('updated_at'), row.get('content') or '', cards=[{'id':row['id'], 'confirm':True}])
        if row['type'] != 'outbound':
            continue
        channel = ad.get('channel') or '連絡'
        piles.setdefault(channel, []).append(dict(id=row['id'], name=ad.get('to_name') or ad.get('to'),
            status=row['status'], sent=ad.get('sent_at'), created=row['created_at'], updated=row.get('updated_at'),
            intent=ad.get('intent'), subject=ad.get('subject')))
    for channel, group in piles.items():
        group.sort(key=lambda c:c['created'])
        refs = {c['id'] for c in group}
        matches = [j for j in rows if (j.get('draft_context') or {}).get('proposal') in refs
                   or (j.get('proposal_preview') or {}).get('row',{}).get('id') in refs]
        if not matches and len(piles)==1:
            matches = [j for j in current if wants_send(words_for(j))]
            if len(matches) != 1:
                matches = []
        ref = max(matches, key=lambda j:j['created_at'], default=None)
        key = ref['id'] if ref else 'cards-'+group[0]['id']
        first = group[0]
        sent = sum(c['status']=='sent' for c in group)
        status = ('完了' if sent == len(group) else '送信待ち' if any(c['status']=='pending' for c in group)
                  else '作業中' if any(c['status'] in ('sending','approved') for c in group) else '止まった')
        title = (first.get('intent') or first.get('subject') or (first['name'] if len(group)==1 else 'メッセージ')) or '連絡'
        note = f'{len(group)}件中{sent}件を送信済み'
        if status == '送信待ち':
            note += ' ・ 本文と宛先を確認'
        results[key] = _item(key, words_for(ref) if ref else title, channel.upper()+' · '+title, status, first['created'],
            max(c['sent'] or c['updated'] or c['created'] for c in group), note, cards=group)
    return sorted(results.values(), key=lambda i:i['created'], reverse=True)


@lru_cache(maxsize=12)
def _cards(user, room, since, tick):
    from app.services.outbound_message_service import OutboundMessageService
    return (OutboundMessageService().sb.table('dan_proposals')
            .select('id,user_id,source_room_id,title,status,type,action_data,created_at,updated_at')
            .eq('user_id',user).eq('source_room_id',room).in_('type',['outbound','action'])
            .gte('created_at',since).order('created_at',desc=True).limit(200).execute().data or [])


def snapshot(user, room):
    from app.services.voice_stage import read_state
    stage = read_state(room)
    if not stage.get('session_id'):
        return {'items':[]}
    since = (datetime.now(timezone.utc)-timedelta(hours=24)).isoformat()
    rows = jobs.list_owned(user,room,stage.get('began') or since)
    start = stage.get('began') or min((j['created_at'] for j in rows
        if (j.get('draft_context') or {}).get('session')==stage['session_id']),default=stage.get('at') or since)
    try:
        cards = _cards(user,room,start,int(monotonic()/3))
    except Exception:
        return {'items':assemble(user, room, stage, rows, []), 'cards_unavailable':True}
    return {'items':assemble(user, room, stage, rows, cards), 'session':stage['session_id']}
