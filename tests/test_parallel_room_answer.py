"""The room owns the answer even if a worker tries to post its own paraphrase."""
import asyncio

import pytest

from app.services import room_log, work_progress


@pytest.mark.parametrize('worker_first', [False, True])
def test_parallel_progress_never_adds_a_second_room_answer(monkeypatch, worker_first):
    messages = []

    def append(room, body):
        messages.append((room, body))
        return {'id': str(len(messages))}

    monkeypatch.setattr(room_log, 'append', append)
    answer = '提出した人は57人です。' if not worker_first else '会場の受付は午後3時です。'
    summary = '提出は57人でした。' if not worker_first else '受付は15時です。'

    def reply_in_room():
        monkeypatch.delenv('DAN_PARALLEL_JOB', raising=False)
        assert asyncio.run(work_progress.tool({'reply': answer}, 'room'))['success']

    if not worker_first:
        reply_in_room()
    with monkeypatch.context() as job:
        job.setenv('DAN_COMMAND_JOB_ID', 'worker')
        job.setenv('DAN_PARALLEL_JOB', '1')
        attempt = asyncio.run(work_progress.tool({'reply': summary}, 'room'))
        assert asyncio.run(work_progress.tool({'doing': '表示を直しています。'}, 'room'))['success']
    if worker_first:
        reply_in_room()
    assert messages == [('room', answer)]
    assert not attempt['success']


def test_room_and_parallel_job_advertise_their_own_progress_fields(monkeypatch):
    from app.mcp_server import list_tools

    def fields():
        tool = next(tool for tool in asyncio.run(list_tools()) if tool.name == 'progress')
        return set(tool.inputSchema['properties'])

    monkeypatch.delenv('DAN_PARALLEL_JOB', raising=False)
    assert fields() == {'reply', 'done', 'doing'}
    monkeypatch.setenv('DAN_COMMAND_JOB_ID', 'worker')
    monkeypatch.setenv('DAN_PARALLEL_JOB', '1')
    assert fields() == {'done', 'doing'}
    monkeypatch.delenv('DAN_PARALLEL_JOB')
    assert fields() == {'reply', 'done', 'doing'}
