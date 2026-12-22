"""All pushes are captured in process. No external delivery or call."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from app.services import owner_summon as notice


@pytest.fixture
def sink(tmp_path, monkeypatch):
    from app.services import push_service
    sent = []

    async def capture(**payload):
        sent.append(payload)
        return {'sent': 1}

    monkeypatch.setattr(push_service, 'get_push_service', lambda: SimpleNamespace(notify_room=capture))
    monkeypatch.setattr(notice, 'ROOT', tmp_path/'summons')
    monkeypatch.setattr(notice, '_project_of', lambda room: ('project-' + room, room))
    return sent


@pytest.mark.asyncio
async def test_one_chat_push_for_same_transfer(sink):
    from app.api.summon_routes import active, answer
    first = 'テスト社への振込14,520円の承認をお願いします。承認番号は111111です。'
    next_room = 'テスト社への振込の承認番号が新しくなりました。振込金額14520と承認番号222222を入れてください。'
    owner = SimpleNamespace(user_id='owner')
    assert (await notice.tool({'reason': first}, 'owner', 'a'))['success']
    assert (await active(owner)) == {'summons': []}
    row, = notice.live('owner')
    assert row['state'] == 'notified'
    assert '111111' not in json.dumps(row)
    assert not (await answer(row['id'], SimpleNamespace(user_id='other')))['success']
    assert (await answer(row['id'], owner))['success']
    assert not notice.live('owner')
    assert (await notice.tool({'reason': next_room}, 'owner', 'b'))['duplicate']
    assert (await notice.tool({'reason': first}, 'owner', 'a'))['duplicate']
    push, = sink
    assert not push.get('sound') and not push.get('channel_id')
    assert not push.get('data', {}).get('call')
    assert push['url'] == '/chat/project-a'
    assert '111111' not in str(push) and '222222' not in str(push)


@pytest.mark.asyncio
async def test_login_race_status_and_expiry(sink):
    reason = 'ログインをアプリで確認してください。'
    results = await asyncio.gather(*(notice.tool({'reason': reason}, 'u', room) for room in 'abcdef'))
    assert len(sink) == 1 and sum(r.get('duplicate', False) for r in results) == 5
    status = await notice.tool({'action': 'status'}, 'u', 'elsewhere')
    row, = json.loads(status['output'])
    assert row['room_id'] in 'abcdef'
    assert '0件' in (await notice.tool({'action': 'resolve', 'id': row['id']}, 'other', 'x'))['output']
    notice._change(row['id'], lambda s: s.update(deadline=time.time() - 1))
    assert not notice.live('u') and notice.read(row['id'])['state'] == 'expired'
    await notice.tool({'reason': reason}, 'u', 'y')
    assert len(sink) == 2
    assert '1件' in (await notice.tool({'action': 'resolve'}, 'u', 'y'))['output']
    assert not notice.live('u')
    assert not (await notice.tool({}, 'u', 'x'))['success']


@pytest.mark.asyncio
async def test_push_failure_never_rings_or_retries(sink, monkeypatch):
    async def fail(row, reason):
        sink.append(row['id'])
        raise TimeoutError
    monkeypatch.setattr(notice, '_push', fail)
    assert not (await notice.tool({'reason': '画面を確認'}, 'u', 'a'))['success']
    assert (await notice.tool({'reason': '画面を確認'}, 'u', 'b'))['duplicate']
    assert len(sink) == 1
