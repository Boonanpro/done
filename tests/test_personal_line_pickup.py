"""A delayed LINE sync must not announce old questions or order a reply.
One private check of the actual conversation must retain later requests.
"""
import asyncio
import json
from unittest.mock import AsyncMock

from app.services import pickup_sources as sources, work_continuity as work
from scripts import conversation_pickup as worker


def test_direct_sync_requires_one_silent_review(tmp_path, monkeypatch):
    monkeypatch.setenv('DAN_PROMPTS_DIR', str(tmp_path/'prompts'))
    monkeypatch.setattr(work, 'DB', tmp_path/'work')
    monkeypatch.setattr(sources.line_notices, 'ROOT', tmp_path)
    clock = [1800000000.0]
    monkeypatch.setattr(sources.time, 'time', lambda: clock[0])
    q = sources.Queue(tmp_path/'events')
    cache = {'until': float('inf'), 'rooms': [{'room_id': 'home'}]}
    announce = AsyncMock()
    monkeypatch.setattr(worker, 'announce', announce)
    monkeypatch.setattr(worker.user_prefs, 'items', lambda *args: [])
    def over_eager(body, *args, **kwargs):
        return [dict(goal='返信を下書きする', quote=line)
                for line in body.splitlines() if '？' in line]
    monkeypatch.setattr(worker.pickup, 'classify', over_eager)
    journal = tmp_path/'2026-12.jsonl'
    def receive(i, msg, name='A', group=False):
        with journal.open('a') as out:
            out.write(json.dumps(dict(id=i, talk='仕事' if group else name, group=group,
                                      sender=name, at=q.value('start')+1, text=msg))+'\n')
        sources.personal(q)
    receive(1, '特典にしますか？')
    asyncio.run(worker.process(q, 'owner', 'home', cache))
    assert not work.room_work('home')
    clock[0] += 1
    receive(2, '別の人の質問ですか？', 'B')
    receive(3, 'インタビューで撮りますか？')
    receive(4, 'スクールの構成ができました。確認できますか？')
    receive(5, 'グループの用件ですか？', group=True)
    clock[0] += 6
    for _ in range(6):
        asyncio.run(worker.process(q, 'owner', 'home', cache))
    rows = work.room_work('home')
    assert announce.await_count == 1  # group only
    group = work.get(announce.await_args.args[1])
    assert 'グループの用件' in group['prompt']
    assert len(rows) == 3
    a, = [r for r in rows if '特典' in r['prompt']]
    assert 'インタビュー' in a['prompt'] and 'スクールの構成' in a['prompt']
    assert '別の人' not in a['prompt'] and 'グループの用件' not in a['prompt']
    assert '返信を下書きする' not in a['goal'] + a['prompt']
    assert '返信済み' in a['prompt'] and 'WATCH_NO_CHANGE' in a['prompt']
    assert not q.db.execute('select 1 from event where done=0').fetchall()
    # After a restart, replaying the same journal is harmless. A fresh
    # request from the same person still gets checked.
    with q.db:
        q.put('line:' + journal.name, 0)
    sources.personal(q)
    receive(6, '明日の会場を確認できますか？')
    clock[0] += 6
    asyncio.run(worker.process(q, 'owner', 'home', cache))
    assert len(work.room_work('home')) == 4
    assert announce.await_count == 1
