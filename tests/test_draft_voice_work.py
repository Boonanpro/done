import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services import draft_voice_history as history
from app.services import draft_voice_work as work


@pytest.mark.asyncio
async def test_concurrent_retry_starts_one_job(monkeypatch):
    accepted = []
    async def submit(req, user):
        accepted.append(user)
        await asyncio.sleep(0)
        return 'receipt'
    monkeypatch.setattr(work, 'submit', submit)
    request = work.Request(id=uuid4(), instruction='撮影の持ち物を用意', body='')
    assert await asyncio.gather(work.start(request, 'owner'), work.start(request, 'owner')) == [{'id':'receipt'}]*2
    assert accepted == ['owner']


@pytest.mark.asyncio
@pytest.mark.parametrize('row', [None, {'status':'rejected'}, {'status':'sending'}])
async def test_closed_draft_cannot_start_work(monkeypatch, row):
    monkeypatch.setattr(work, 'OutboundMessageService', lambda: SimpleNamespace(get=lambda *args: row))
    with pytest.raises(ValueError, match='編集できません'):
        await work.submit(work.Request(id=uuid4(), proposal=uuid4(), instruction='添付', body='本文'), 'owner')


def test_actual_completed_changes_only(monkeypatch):
    row = {'id':'card', 'content':'商品名と値段'}
    job = {'user_id':'owner', 'state':'running', 'draft_context':{'mode':'card'}, 'proposal_change':{'proposal':'card'}}
    monkeypatch.setattr(work.command_job_state, 'read', lambda _: job)
    monkeypatch.setattr(work,'OutboundMessageService',lambda:SimpleNamespace(get=lambda *_: row))
    with pytest.raises(work.HTTPException) as denied:
        work.poll('receipt', 'someone-else')
    assert denied.value.status_code == 404
    assert work.poll('receipt','owner') == {'state':'working'}
    job['state'] = 'completed'
    assert work.poll('receipt','owner')['saved'] == row
    del job['proposal_change']
    assert work.poll('receipt','owner')['state'] == 'error'


def test_transcripts_keep_latest_revision_and_scope(monkeypatch, tmp_path):
    monkeypatch.setenv('DAN_DRAFT_HISTORY_DIR', str(tmp_path))
    def record(who, room, session, text, version):
        history.save(who, '', 'gemini',session,'turn','user',{'room':room,'text':text},version)
    record('owner','room','one','三脚とプロンプター',2)
    record('owner','room','one','三脚',1)
    record('owner','other-room','two','別件',1)
    record('other','room','one','他の人',1)
    assert [r['text'] for r in history.recent('owner',None,None,'room')] == ['三脚とプロンプター']
    assert [r['text'] for r in history.search('owner','三脚','',10)] == ['三脚とプロンプター']
