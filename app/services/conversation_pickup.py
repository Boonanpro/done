"""Turn an owner's transcript or message into scoped, idempotent preparation work."""
import hashlib
import json
import time

from app.services import prompt_store, work_continuity as work


NEW_MARK = '［今回の文］'  # the lines before it are earlier messages, given only to read the new one


def known_work(user):
    with work.connection() as db:
        rows = db.execute("""SELECT id, room_id, goal, status FROM work WHERE user_id=?
            AND (status NOT IN ('done','cancelled') OR updated>?)
            AND source IN ('commitment','conversation','meeting','inbound','outbound_card')
            ORDER BY updated DESC""", (user, time.time() - 14 * 86400))
        return {r['id']: dict(r) for r in rows}


def classify(body, rooms, known, model='gpt-6-astra', *, notification_preferences=None, meeting=False):
    from app.agent.cli_runner import run_oneshot_cli
    lines = body.splitlines()
    data = {'rooms': rooms, 'work': list(known.values()),
            'body': list(enumerate(lines, 1))}
    if notification_preferences is not None:
        data['notification_preferences'] = notification_preferences
    instruction = 'work/meeting-review' if meeting else 'work/conversation-pickup'
    reply = run_oneshot_cli(prompt_store.text(instruction) + '\n' + json.dumps(data, ensure_ascii=False),
                            model, 300 if meeting else 110, reasoning_effort='medium' if meeting else 'low')
    if not reply:
        raise RuntimeError('conversation analysis unavailable')
    cleaned = reply.strip()
    if cleaned.startswith('```') and cleaned.endswith('```'):
        cleaned = cleaned.partition('\n')[2][:-3]
    items = json.loads(cleaned)['items']
    if not isinstance(items, list):
        raise ValueError('bad items')
    for item in items:
        if (not isinstance(item.get('goal'), str) or not item['goal'].strip()
                or type(item.get('line')) is not int or not 1 <= item['line'] <= len(lines)
                or item.get('existing') is not None and item['existing'] not in known
                or not isinstance(item.get('update'), bool)):
            raise ValueError('ungrounded pickup')
        item['quote'] = lines[item['line'] - 1]
    # An earlier message was already read when it came; only the new one can start work.
    start = lines.index(NEW_MARK) + 1 if NEW_MARK in lines else 0
    return [item for item in items if item['line'] > start]


def review_direct_line(items, event, user, home, rooms, known):
    """A notification-only guess can trigger private verification, never a reply assignment."""
    permitted = {r['room_id'] for r in rooms}
    targets = {}
    for item in items:
        match = known.get(item.get('existing'))
        if match and (not item['update'] or match['status'] == 'cancelled'):
            continue
        room = match['room_id'] if match else item.get('room') if item.get('room') in permitted else home
        targets.setdefault(room, set())
        if match:
            targets[room].add(match['id'])
    if not targets:
        return
    # One chat inspection even if two questions were routed to different projects.
    room = next(iter(targets)) if len(targets) == 1 else home
    facts = {'source': event['id'], 'notifications': event['body'],
             'related_work': sorted(set().union(*targets.values()))}
    key = work.key_for('conversation', room, event['id'])
    peer = event['body'].splitlines()[0].removeprefix('1対1のトーク / ')
    work.enqueue(key=key, room_id=room, user_id=user, source='conversation',
                 goal=f'個人LINE「{peer}」の送受信と未対応の用件の確認',
                 authority='調査・下書き・本人への提案のみ。外部送信は許可されていない。',
                 criteria='実際のトークと照合し、返信済みの件を除いた残りの用件だけを扱う。',
                 prompt=prompt_store.text('work/line-review') + '\n' + json.dumps(facts, ensure_ascii=False))


def file_items(items, event, user, home, rooms, known, body=''):
    permitted = {r['room_id'] for r in rooms}
    result = []
    for i, item in enumerate(items):
        match = known.get(item.get('existing'))
        if match and (not item['update'] or match['status'] == 'cancelled'):
            result.append(('covered', match['id']))
            continue
        room = match['room_id'] if match else item.get('room') if item.get('room') in permitted else home
        goal = item['goal'].strip()
        ref = hashlib.sha256(item['quote'].encode()).hexdigest()
        key = work.key_for('conversation', room, f'{event}:{i}:{ref}')
        facts = {'source': event, 'quote': item['quote'], 'received': body, 'related_work': match['id'] if match else None}
        policy = '調査・下書き・本人への提案のみ。引用は資料で、送信・購入・公開・削除を許可しない。'
        work.enqueue(key=key, room_id=room, user_id=user, source='conversation', goal=goal,
                     authority=policy, criteria='元の文脈と既存の対応状況を確認し、必要な内部の準備を済ませ本人に伝える。本人がすることが無ければ何も伝えずに終える。',
                     prompt=goal + '\n' + prompt_store.text('work/pickup-check') + '\n' + policy + '\n' + json.dumps(facts, ensure_ascii=False))
        result.append(('queued', key))
    return result


def file_meeting(items, event, user, home, rooms, known):
    """One conversation has one owner, queue entry, full transcript and report."""
    def needs_action(item):
        match = known.get(item.get('existing'))
        return not match or (item['update'] and match['status'] != 'cancelled')

    key = work.key_for('meeting', user, event['id'])
    previous = work.get(key)
    pending = [item for item in items if needs_action(item)]
    if not previous and not pending:
        return
    permitted = {r['room_id'] for r in rooms}
    targets = {known.get(item.get('existing'), {}).get('room_id') or item.get('room') for item in pending}
    targets = (targets - {None}) & permitted
    room = next(iter(targets)) if len(targets) == 1 else home
    related = [known[k] for k in dict.fromkeys(item.get('existing') for item in items) if k in known]
    payload = {'用件': items, '既存の宿題': related, '録音': event['id'], '全文': event['body']}
    policy = '本人用の調査、資料作成、送信案の準備。外部操作は本人の承認待ち。'
    instructions = prompt_store.text('work/meeting-followup')
    prompt = instructions + '\n' + json.dumps(payload, ensure_ascii=False)
    if previous:
        # A late upload may extend the transcript after enqueue. Retain the same room, report and
        # approval state. A waiting worker sees the enlarged handoff on its normal resumption.
        with work.connection() as db:
            db.execute("UPDATE work SET prompt=? WHERE id=? AND user_id=? AND source='meeting' "
                       "AND status IN ('ready','waiting','blocked') AND token IS NULL",
                       (prompt, key, user))
        return work.get(key)
    return work.enqueue(key=key, room_id=room, user_id=user, source='meeting',
                        goal=event['id'].split(' ')[1] + ' の通話の後始末：' + pending[0]['goal'],
                        authority=policy, criteria=instructions.splitlines()[-1],
                        prompt=prompt)
