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
    return bool(re.search(r'(?:送って(?:おいて)?|送っといて|送れ|送信して(?:おいて)?|送信しろ|送信しといて|送信お願い|返信して|送付して)'
                          r'(?:ください|下さい|くれ|します)?(?:よ|ね|や|って)?[。！!、,.]*$', text))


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
    if len(stage.requests) > 300:
        done = next((k for k, r in stage.requests.items() if r.get('job') or r.get('hidden') or r['status']!='作業中'),None)
        if done:
            stage.requests.pop(done)
    from app.services.voice_stage import for_room
    if for_room(stage.room_id) is stage:
        stage.write()


def finish_lookup(call, lookup, status, text):
    """An answer can arrive after hang-up. Do not reopen or overwrite a newer stage."""
    import json
    from app.services import voice_stage
    stage = voice_stage.for_room(call.room_id)
    if stage and stage.session_id == call.session_id:
        board_request(stage, lookup.id, lookup.task, title=lookup.label, status=status,
                      note=text, result=lookup.answer or text)
        return
    saved = voice_stage.read_state(call.room_id)
    if saved.get('session_id') != call.session_id or saved.get('owner_id') != call.user_id:
        return
    path = lookup_path(call.room_id, lookup.id)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(dict(session=call.session_id, status=status, updated=jobs.now(),
                                   note=text, result=lookup.answer or text), ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def lookup_path(room, key):
    from app.services.voice_stage import stage_file
    if not re.fullmatch('bg_[a-f0-9]{8}', key):
        raise ValueError('調べものの番号が正しくありません')
    return stage_file(room).with_suffix('.'+key+'.json')


def _item(key, words, title, status, created, updated, note='', result='', cards=None):
    media = [url.removeprefix('https://dan.paina.info') for _, url in result_links(result)
             if re.fullmatch(r'(?:https://dan\.paina\.info)?/api/v1/files/[a-zA-Z0-9_-][a-zA-Z0-9._-]*\.(?:webp|jpg|jpeg|png|mp4|webm|mov)', url, re.I)]
    return dict(id=key, words=words, title=title, status=status, created=created, updated=updated,
                note=note[:320], result=result, cards=cards or [], media=list(dict.fromkeys(media)))


def _job(row):
    status = {'queued':'作業中','running':'作業中','awaiting_confirmation':'確認待ち',
              'waiting':'確認待ち','completed':'完了'}.get(row['state'], '止まった')
    result = row.get('result') or ''
    note = next((e.get('activity') or e.get('text') for e in reversed(row.get('events', []))
                 if e.get('activity') or (e.get('kind') in ('waiting','progress') and e.get('text'))), '')
    note = note.removeprefix('【途中】')
    if status == '完了':
        note = result
        if wants_send(words_for(row)) and re.search(r'未送信です|まだ送れていません|送信できませんでした', result):
            status = '止まった'
    elif status == '止まった':
        note = row.get('error') or note
    elif status == '確認待ち':
        note = (row.get('confirmation') or {}).get('summary') or note
    words = words_for(row)
    title = row.get('title')
    if not title or title == '作業':
        compact = re.sub(r'\s+|(?:えっと|えーと|あの|うーん)、?', '', words)
        subject = re.search(r'([一-龥ァ-ヶーa-zA-Z]{1,12}さん)の(動画|記事|資料|台本|面談|原稿|撮影)', compact)
        topic = next((part for part in ('面談日時','面談フォーム','面談','動画編集','台本','請求書','見積書','資料','メール','LINE') if part in compact), '')
        title = (subject.group(0) if subject else topic or row.get('call_project') or compact[-28:]) or '通話の依頼'
    item = _item(row['id'], words, title, status, row['created_at'], row.get('updated_at'), note, result)
    proposal = row.get('confirmation') or {}
    if row['state']=='awaiting_confirmation' and proposal.get('summary') and proposal.get('id'):
        item['approval'] = {'id':proposal['id'], 'summary':proposal['summary']}
    return item


def assemble(user, room, stage, rows, cards):
    session = stage.get('session_id')
    rows = [j for j in rows if j.get('user_id') == user and j.get('origin_room_id') == room
            and not (j.get('quiet') or j.get('internal_check'))
            and (j.get('from_call') or j.get('call_remainder') or (j.get('task') or '').startswith('通話で残った依頼の候補'))]
    current = [j for j in rows if session and (j.get('draft_context') or {}).get('session') == session]
    began = stage.get('began') or min((j['created_at'] for j in current), default=jobs.now())
    current_ids = {j['id'] for j in current}
    rows = [j for j in rows if j['id'] in current_ids or j['state'] not in jobs.TERMINAL or j['created_at'] >= began]
    results = {row['id']:_job(row) for row in rows}
    for req in stage.get('requests', []):
        if req.get('hidden') or req.get('job'):
            continue
        if req['status'] == '作業中' and not stage.get('active'):
            if req.get('lookup'):
                import json
                try:
                    answer = json.loads(lookup_path(room, req['id']).read_text(encoding='utf-8'))
                    if answer.get('session')==session:
                        req = {**req, **answer}
                except (OSError, ValueError):
                    pass
            else:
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
        # Keep unrelated threads separate even on the same messaging service.
        body = (row.get('content') or '').splitlines()
        template = ''.join(body[1:3]).strip()
        group_key = (channel, ad.get('subject') or (template if len(template)>=30 else ad.get('intent')) or row['id'])
        piles.setdefault(group_key, []).append(dict(id=row['id'], name=ad.get('to_name') or ad.get('to'),
            status=row['status'], sent=ad.get('sent_at'), created=row['created_at'], updated=row.get('updated_at'),
            intent=ad.get('intent'), subject=ad.get('subject')))
    for (channel, _), group in piles.items():
        group.sort(key=lambda c:c['created'])
        refs = {c['id'] for c in group}
        matches = [j for j in rows if (j.get('draft_context') or {}).get('proposal') in refs
                   or (j.get('proposal_preview') or {}).get('row',{}).get('id') in refs]
        if not matches and len(piles)==1:
            candidates = [j for j in current if wants_send(words_for(j)) and not (j.get('draft_context') or {}).get('proposal')]
            if len(candidates)==1 and group[-1]['created'] <= candidates[0]['created_at']:
                matches = candidates
        sending = [j for j in matches if wants_send(words_for(j))]
        ref = max(sending, key=lambda j:j['created_at'], default=None)
        for previous in sending:
            if previous is not ref and previous['state'] in jobs.TERMINAL:
                results.pop(previous['id'],None)
        key = ref['id'] if ref else 'cards-'+group[0]['id']
        first = group[0]
        sent = sum(c['status']=='sent' for c in group)
        status = ('完了' if sent == len(group) else '送信待ち' if any(c['status']=='pending' for c in group)
                  else '作業中' if any(c['status'] in ('sending','approved') for c in group) else '止まった')
        title = (first.get('intent') or first.get('subject') or (first['name'] if len(group)==1 else 'メッセージ')) or '連絡'
        note = f'{len(group)}件中{sent}件を送信済み'
        if status == '送信待ち':
            note += ' ・ 本文と宛先を確認'
        results[key] = _item(key, words_for(ref) if ref else title, channel.upper()+' · '+title, status,
            ref['created_at'] if ref else first['created'],
            max(c['sent'] or c['updated'] or c['created'] for c in group), note, cards=group)
    return sorted(results.values(), key=lambda i:(i['status'] in ('確認待ち','送信待ち'),
                  i['status']=='作業中', bool(i['cards']), i['created']), reverse=True)


@lru_cache(maxsize=12)
def _cards(user, room, since, tick):
    from app.services.outbound_message_service import OutboundMessageService
    return (OutboundMessageService().sb.table('dan_proposals')
            .select('id,user_id,source_room_id,title,status,type,content,action_data,created_at,updated_at')
            .eq('user_id',user).eq('source_room_id',room).in_('type',['outbound','action'])
            .gte('created_at',since).order('created_at',desc=True).limit(200).execute().data or [])


def snapshot(user, room):
    from app.services.voice_stage import read_state
    stage = read_state(room)
    if not stage.get('session_id') or (stage.get('owner_id') and stage['owner_id']!=user):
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
