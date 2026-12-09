import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services import draft_voice_work as work


def test_merge_a_full_returned_body_with_new_typing():
    base = '中村さん\n打合せは木曜です。\nよろしくお願いします。'
    result = work.Change(after=base.replace('木曜', '金曜'))
    work.normalize_body(base, result)
    assert work.edited_body(base + '\n本人の追記', result) == base.replace('木曜', '金曜') + '\n本人の追記'
    with pytest.raises(ValueError):
        work.edited_body(base.replace('木曜', '水曜'), result)


def test_only_one_preparation_for_one_request(monkeypatch):
    async def check():
        invocations = []
        async def prepare(request, user):
            invocations.append(user)
            return {'state': 'done'}
        monkeypatch.setattr(work, 'prepare', prepare)
        request = work.Request(id=uuid4(), instruction='資料を準備', body='最新の本文')
        work.start(request, 'owner')
        work.start(request, 'owner')
        with pytest.raises(work.HTTPException):
            work.poll(request.id, 'other')
        await work.jobs[('owner', request.id)][1]
        assert work.poll(request.id, 'owner')['state'] == 'done' and invocations == ['owner']
    asyncio.run(check())


def test_stale_or_closed_draft_never_applies_files():
    for row in (None, {'status': 'sent'}, {'status': 'sending'}):
        service = SimpleNamespace(get=lambda *_: row)
        with pytest.raises(ValueError):
            work.apply(service, 'owner', {}, work.Request(id=uuid4(), instruction='添付', body='本文'),
                       work.Change(after='資料です。'), [{'name': '資料.docx'}])
