"""A job owns its runner, pipes and control loop outside Core's lifetime.

The per-job OS lock prevents duplicate execution even during simultaneous wakes.
A crashed runner is never replayed: the normal recovery path marks it interrupted.
"""
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import re

import psutil
from app.services import command_job_state as state
from app.services.file_lock import lock


def alive(saved):
    identity = (saved or {}).get('runner_process') or {}
    try:
        process = psutil.Process(identity['pid'])
        return process.create_time() == identity['created'] and process.status() != psutil.STATUS_ZOMBIE
    except (KeyError, TypeError, psutil.Error):
        return False


@contextmanager
def lease(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        if handle.tell() == 0:
            handle.write(b'0'); handle.flush()
        handle.seek(0)
        try:
            lock(handle.fileno(), True)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            handle.seek(0)
            lock(handle.fileno(), False)


async def _spawn(*args):
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, 'DAN_COMMAND_JOB_ROOT': str(state.ROOT), 'PYTHONUNBUFFERED': '1'}
    return await asyncio.create_subprocess_exec(
        sys.executable, '-m', 'app.services.job_process', *args,
        cwd=str(root), env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=os.name != 'nt',
        creationflags=(getattr(subprocess, 'CREATE_NO_WINDOW', 0) |
                       getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)) if os.name == 'nt' else 0)


# -- spare runners (2026-12-17) ----------------------------------------------------------------------------------------
# While a call is on, one runner for the room's next job waits with Codex started, logged in and the room's record read
# (command_job_runner.warm). A request then waits about 1.5 s less for its first words. The owner: 「1.5秒だとしても縮むなら
# 入れるのはあり」. The call (voice_router) and the jobs' Core may be different processes, so a spare is found and named
# through files: spares/<room>.json (written by the spare itself), spares/<room>.call (the call is on), and
# spare-<pid>.job (the job named to it). A spare that gets no job ends itself after SPARE_TTL_S.
SPARE_TTL_S = 900
SPARE_MARGIN_S = 60     # a spare this close to its end is not given a job (it may be ending)


def _spares_dir():
    return state.ROOT / 'spares'


def _room_key(room_id):
    return re.sub(r'[^0-9A-Za-z_-]', '', str(room_id))[:80]


def _claim_path(pid):
    return state.ROOT / f'spare-{pid}.job'


def _read_spare(room_id):
    try:
        identity = json.loads((_spares_dir() / f'{_room_key(room_id)}.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not alive({'runner_process': identity}) or time.time() - identity.get('born', 0) >= SPARE_TTL_S - SPARE_MARGIN_S:
        return None
    return identity


async def keep_spare(room_id):
    """Have one spare runner waiting for the room's next job while its call is on."""
    if not room_id or os.environ.get('PYTEST_CURRENT_TEST'):   # a test's router starts no runner
        return
    _spares_dir().mkdir(parents=True, exist_ok=True)
    (_spares_dir() / f'{_room_key(room_id)}.call').write_text(str(time.time()), encoding='utf-8')
    if _read_spare(room_id) or _starting.get(room_id, 0) > time.monotonic():
        return
    _starting[room_id] = time.monotonic() + 30   # it writes its file once started
    await _spawn('--spare', str(room_id))


_starting = {}


def drop_spare(room_id):
    """The call ended: its spare runner is stopped (it has no job)."""
    folder, key = _spares_dir(), _room_key(room_id)
    (folder / f'{key}.call').unlink(missing_ok=True)
    _starting.pop(room_id, None)
    identity = _read_spare(room_id)
    (folder / f'{key}.json').unlink(missing_ok=True)
    if identity:
        try:
            psutil.Process(identity['pid']).terminate()
        except psutil.Error:
            pass


def _take_spare(room_id, job_id):
    """Name the job to the room's waiting spare runner. Returns its identity, or None when there is none."""
    path = _spares_dir() / f'{_room_key(room_id)}.json'
    identity = _read_spare(room_id)
    if not identity:
        return None
    taken = path.with_name(f'{path.stem}.taken-{identity["pid"]}')
    try:
        os.replace(path, taken)   # one job per spare, also when two Cores name one at once
    except OSError:
        return None
    taken.unlink(missing_ok=True)
    claim = _claim_path(identity['pid'])
    temp = claim.with_suffix('.tmp')
    temp.write_text(job_id, encoding='utf-8')
    os.replace(temp, claim)
    return identity


async def spare(room_id):
    """A runner started before its job: Codex is made ready (command_job_runner.warm), then it waits for Core to name
    the job (_take_spare) and runs it as any runner does (own)."""
    from app.services import command_job_runner
    _spares_dir().mkdir(parents=True, exist_ok=True)
    me = _spares_dir() / f'{_room_key(room_id)}.json'
    warming = asyncio.ensure_future(command_job_runner.warm(room_id))
    claim, job_id = _claim_path(os.getpid()), None
    deadline = time.monotonic() + SPARE_TTL_S
    try:
        while time.monotonic() < deadline:
            if claim.exists():
                job_id = claim.read_text(encoding='utf-8').strip()
                claim.unlink(missing_ok=True)
                break
            if warming.done() and warming.exception() is not None:
                break   # Codex could not start or log in: the job's launch starts a runner of its own
            if not me.exists() and command_job_runner.ready(room_id):
                temp = me.with_suffix('.tmp')   # offered only once Codex is ready
                temp.write_text(json.dumps({'pid': os.getpid(), 'created': psutil.Process().create_time(), 'born': time.time()}), encoding='utf-8')
                os.replace(temp, me)
            await asyncio.sleep(.05)
    finally:
        try:
            if json.loads(me.read_text(encoding='utf-8')).get('pid') == os.getpid():
                me.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
        if not job_id and claim.exists():   # named at the very end: still runs it
            job_id = claim.read_text(encoding='utf-8').strip()
            claim.unlink(missing_ok=True)
    if not warming.done():
        warming.cancel()
    if job_id:
        await own(job_id)
    left = command_job_runner.take_warm(room_id)
    if left is not None:
        left.close()


async def _wait_gone(identity):
    while alive({'runner_process': identity}):
        await asyncio.sleep(.5)


async def launch(row):
    job_id = row['id']
    saved = state.read(job_id)
    if alive(saved):
        return
    # Persist before spawn. There is no stdin pipe for Core to close on exit.
    state.change(job_id, lambda s: s.update(runner_request=row, accepted_at=s.get('accepted_at') or state.now()))
    room_id = row.get('room_id')
    identity = _take_spare(room_id, job_id) if room_id else None
    code = 0
    if identity is not None:
        if (_spares_dir() / f'{_room_key(room_id)}.call').exists():   # the call's next request finds a spare again
            asyncio.ensure_future(keep_spare(room_id))
        await _wait_gone(identity)
        saved = state.read(job_id)
        if saved and not saved.get('runner_started') and saved['state'] not in state.TERMINAL and not alive(saved):
            identity = None   # the spare ended without taking it (Codex did not start): a runner of its own
    if identity is None:
        process = await _spawn(job_id)
        # Waiting does not own the child: cancelling this monitor never kills work.
        code = await process.wait()
    saved = state.read(job_id)
    if code and saved and saved['state'] not in state.TERMINAL and not alive(saved):
        state.publish(job_id, 'error', '作業の実行接続が切れました。実行済み操作の確認が必要です。',
                      state='failed', error='Job runner exited')


async def own(job_id, run=None):
    with lease(state.path(job_id).with_suffix('.runner.lock')) as acquired:
        if not acquired:
            return
        saved = state.read(job_id)
        if saved is None or (saved['state'] in state.TERMINAL and not saved.get('delivery_pending')):
            return
        if saved.get('runner_started') and saved['state'] not in state.TERMINAL:
            # A previous runner disappeared. An external operation might have
            # committed; preserve evidence and require reconciliation.
            state.publish(job_id, 'error', '作業の実行接続が切れました。実行済み操作の確認が必要です。',
                          state='failed', error='Job runner exited')
            return
        state.change(job_id, lambda s: s.update(runner_process={
            'pid': os.getpid(), 'created': psutil.Process().create_time()}))
        if run is None:
            from app.services.command_job_runner import run
        # The former in-Core semaphore did not bound two overlapping Cores.
        # OS slot locks bound all runner generations on this machine.
        while True:
            current = state.read(job_id)
            if current['state'] in state.TERMINAL and not current.get('delivery_pending'):
                return
            for index in range(4):
                with lease(state.ROOT / ('slot-' + str(index) + '.lock')) as slot:
                    if not slot:
                        continue
                    state.change(job_id, lambda s: s.update(runner_started=state.now()))
                    try:
                        await run(saved['runner_request'])
                    except Exception as exc:
                        state.publish(job_id, 'error', '作業の実行接続が終了しました。実行済み操作の確認が必要です。',
                                      state='failed', error=type(exc).__name__)
                        raise
                    finally:
                        state.change(job_id, lambda s: s.update(runner_process=None))
                    return
            await asyncio.sleep(.5)


if __name__ == '__main__':
    if sys.argv[1] == '--spare':
        asyncio.run(spare(sys.argv[2]))
    else:
        asyncio.run(own(sys.argv[1]))
