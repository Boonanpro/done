import asyncio
import os
import signal
import subprocess
import sys
import uuid
from pathlib import Path

import psutil
import pytest
from app.services import command_job_state as state, job_process


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(state, 'ROOT', tmp_path)
    job_id = str(uuid.uuid4())
    state.create(job_id, runner_request={'id': job_id})
    return job_id


@pytest.mark.asyncio
async def test_two_owners_execute_once_and_record_identity(job):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []
    async def run(row):
        calls.append(row)
        assert job_process.alive(state.read(job))
        started.set()
        await release.wait()
        state.change(job, lambda s: s.update(state='completed'))
    first = asyncio.create_task(job_process.own(job, run))
    await started.wait()
    await job_process.own(job, run)
    assert len(calls) == 1
    release.set()
    await first
    assert not job_process.alive(state.read(job))


@pytest.mark.asyncio
async def test_dead_runner_is_not_replayed(job):
    state.change(job, lambda s: s.update(runner_started='earlier', state='running'))
    async def run(row):
        pytest.fail('could repeat a payment')
    await job_process.own(job, run)
    assert state.read(job)['state'] == 'failed'


def test_reused_pid_is_not_a_live_owner():
    p = psutil.Process()
    assert not job_process.alive({'runner_process': {'pid': p.pid, 'created': p.create_time() - 1}})


@pytest.mark.asyncio
async def test_completed_result_can_be_delivered_without_rerunning_work(job):
    state.change(job, lambda s: s.update(state='completed', delivery_pending=True, runner_started='earlier'))
    seen = []
    async def deliver(row):
        seen.append(row)
        state.change(job, lambda s: s.update(delivery_pending=False))
    await job_process.own(job, deliver)
    assert len(seen) == 1


@pytest.mark.skipif(os.name == 'nt', reason='POSIX process-group lifecycle')
def test_detached_runner_survives_owning_core_process_group_exit(tmp_path):
    # Real processes, no production jobs, network or model. The parent uses the
    # production launch function; the substitute runner writes after parent exit.
    root = Path(__file__).resolve().parents[1]
    child = tmp_path / 'worker.py'
    child.write_text('import time, pathlib\ntime.sleep(.4)\npathlib.Path(__file__).with_suffix(".done").write_text("finished")\n')
    parent = tmp_path / 'parent.py'
    parent.write_text('''import asyncio, sys, os, uuid
from pathlib import Path
from app.services import job_process as j, command_job_state as s
s.ROOT = Path(sys.argv[1])
job = str(uuid.uuid4()); s.create(job)
original = asyncio.create_subprocess_exec
async def substitute(*args, **kwargs):
    p = await original(sys.executable, sys.argv[2], **kwargs)
    Path(sys.argv[1], 'ready').write_text(str(p.pid))
    return p
asyncio.create_subprocess_exec = substitute
asyncio.run(j.launch({'id': job}))
''')
    env = {**os.environ, 'PYTHONPATH': str(root)}
    p = subprocess.Popen([sys.executable, str(parent), str(tmp_path), str(child)], env=env, start_new_session=True)
    import time
    try:
        deadline = time.monotonic() + 5
        while not (tmp_path / 'ready').exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert (tmp_path / 'ready').exists()
        os.killpg(p.pid, signal.SIGTERM)
        p.wait(timeout=5)
        while not child.with_suffix('.done').exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert child.with_suffix('.done').read_text() == 'finished'
    finally:
        if p.poll() is None:
            p.terminate(); p.wait(timeout=5)


def test_a_spare_runner_takes_one_job_and_a_stale_one_none(tmp_path, monkeypatch):
    """12/17: while a call is on, a runner waits with Codex ready; the next job of its room is named to it once."""
    import json, os, time
    import psutil
    from app.services import job_process, command_job_state as state
    monkeypatch.setattr(state, 'ROOT', tmp_path)
    folder = tmp_path / 'spares'
    folder.mkdir()
    me = {'pid': os.getpid(), 'created': psutil.Process().create_time(), 'born': time.time()}
    (folder / 'room-1.json').write_text(json.dumps(me))
    assert job_process._take_spare('room-1', 'job-a')['pid'] == os.getpid()
    assert (tmp_path / f'spare-{os.getpid()}.job').read_text() == 'job-a'
    assert job_process._take_spare('room-1', 'job-b') is None          # taken once
    (folder / 'room-2.json').write_text(json.dumps({**me, 'born': time.time() - job_process.SPARE_TTL_S + 10}))
    assert job_process._take_spare('room-2', 'job-c') is None          # about to end on its own
    (folder / 'room-3.json').write_text(json.dumps({**me, 'created': me['created'] - 5}))
    assert job_process._take_spare('room-3', 'job-d') is None          # not that process any more


def test_the_draft_rules_go_only_with_a_request_about_a_draft():
    from app.services.make_job_runner import about_draft
    assert not about_draft({'proposal': None}, '美容院、いつも通りで今日か明日空いてる所探して')
    assert about_draft({'proposal': None}, '中村さんに返信の文面を作って')
    assert about_draft({'proposal': 'p-1'}, 'もう少し短くして')
