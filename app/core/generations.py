"""Durable routing for overlapping Core/Sandbox generations.

The public gateway and browser/event services stay put. Each new release owns
its code directory and ports; a room with a live turn and a call with an open
session keep their owner. Health checks precede the atomic active pointer swap.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time

import psutil

ROOT = Path(os.environ.get('DAN_GENERATIONS_ROOT') or Path.home() / '.dan' / 'generations')
TOKEN_FILE = Path.home() / '.dan' / 'claude_oauth_token'


# What only one room's turn or one parallel job carries. A Core started from inside such a turn (a release, a restart)
# copied them, and so did every chat turn that Core ran: on 2026-11-08 the 9215 conversation Core was started at 18:35
# by the finished whisper job 6224154e, so every later chat turn in that room was taken for the stopped job and each Dan
# tool answered 作業は停止済みです. Other Cores carried the room id of whichever room had started them.
TURN_KEYS = ('DAN_COMMAND_JOB_ID', 'DAN_PARALLEL_JOB', 'DAN_JOB_HARNESS', 'DAN_WORK_DIR', 'DAN_BROWSER_ROOM',
             'DAN_BROWSER_HEADLESS', 'DAN_BROWSER_OBSERVATION', 'DAN_TOOL_HOST', 'DAN_SESSION_ID', 'DAN_ROOM_ID',
             'DAN_PROJECT_ID', 'DAN_LOCK_OWNER', 'DAN_USER_ID', 'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_PID',
             'CLAUDE_CODE_MESSAGING_SOCKET', 'CLAUDE_CODE_MESSAGING_TOKEN', 'CLAUDE_CODE_CHILD_SESSION',
             'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_CODE_SESSION_ATTENDED', 'CLAUDE_CODE_EXECPATH', 'CLAUDE_EFFORT', 'AI_AGENT')


def without_turn(env):
    """env without the keys of the turn or job it was copied from (a Core and its children serve every room)."""
    return {k: v for k, v in env.items() if k not in TURN_KEYS}


def core_env(**extra):
    """The environment a new Core starts with. A release is often started from a room's own work, whose environment
    lacks Claude's one-year key (run_core.sh gives it to the launchd Core only). Without it every Claude session that
    generation starts used the Mac login copy, and on 2026-10-27 that copy had expired: parallel work failed at once."""
    env = without_turn(os.environ)
    if not env.get('CLAUDE_CODE_OAUTH_TOKEN'):
        try:
            token = ''.join(TOKEN_FILE.read_text(encoding='utf-8').split())
        except OSError:
            token = ''
        if token:
            env['CLAUDE_CODE_OAUTH_TOKEN'] = token
    # The caller's PATH can lack Dan's Python (a Codex turn's PATH); every `python` the new Core starts (Claude's tool
    # host, hooks) then fails. 2026-10-31〜11-06 chat Dan had no tools, so no parallel work, browser or progress.
    head = [str(Path(sys.executable).parent), '/opt/homebrew/bin']
    env['PATH'] = os.pathsep.join(head + [d for d in env.get('PATH', '').split(os.pathsep) if d and d not in head])
    env.update(extra)
    return env


def read(name):
    try:
        return json.loads((ROOT / (name + '.json')).read_text())
    except FileNotFoundError:
        return None


def write(name, value):
    ROOT.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.routing-', dir=ROOT)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(value, f); f.flush(); os.fsync(f.fileno())
        os.replace(temporary, ROOT / (name + '.json'))
    finally:
        Path(temporary).unlink(missing_ok=True)


def identity():
    p = psutil.Process()
    return {'pid': p.pid, 'created': p.create_time()}


def living(owner):
    try:
        p = psutil.Process(owner['pid'])
        return p.create_time() == owner['created'] and p.status() != psutil.STATUS_ZOMBIE
    except (TypeError, KeyError, psutil.Error):
        return False


def key(kind, value):
    import hashlib
    return kind + '-' + hashlib.sha256(str(value).encode()).hexdigest()


# A pin (room-, call-, voice-room-, call-work-, after-call-) routes requests to one release and keeps that release
# from retiring. It used to count for as long as the process that wrote it lived, so a pin whose call or turn had ended
# without its release (a call closed by the phone, not by the app) held both: the release stayed up because of the pin
# and the pin stayed valid because the release was up. On 2026-12-21 the owner's room was still pinned to the 12/18
# release by its call of 12/18 12:28, and three days of fixes and GPT-Live 1.2 never reached the owner's calls while
# Dan's test calls (another room) used the current release. A pin now counts only while its holder renews it: every
# RENEW seconds the writing process asks the pin's alive() and rewrites `renewed`; a pin not renewed for LEASE seconds
# is gone, whoever forgot to release it.
LEASE = 90.0
RENEW = 20.0
OLD_PIN_LIMIT = 3 * 3600   # pins written before leases (no `renewed`) count from their file time for at most this long
_held = {}                 # pin file name -> alive() or None (held until released)
_renewer = None
_lock = threading.Lock()


def track(kind, value, active=True, alive=None, **extra):
    """Pin `value` of `kind` to this process's release while active. alive(): whether what the pin stands for (the call,
    the turn) is still going; asked every RENEW seconds, and the pin is dropped the first time it says no."""
    generation = os.environ.get('DAN_GENERATION')
    if not generation or not value:
        return
    name = key(kind, value)
    if active:
        write(name, dict(generation=generation, owner=identity(), renewed=time.time(), **extra))
        with _lock:
            _held[name] = alive
        _start_renewer()
    else:
        with _lock:
            _held.pop(name, None)
        saved = read(name)
        if saved and saved.get('generation') == generation:
            (ROOT / (name + '.json')).unlink(missing_ok=True)


def current(saved, name=None):
    """Whether a pin still counts: its writer lives and renewed it within LEASE."""
    if not saved or not living(saved.get('owner')):
        return False
    renewed = saved.get('renewed')
    if renewed is None:
        try:
            renewed = (ROOT / (name + '.json')).stat().st_mtime - LEASE + OLD_PIN_LIMIT if name else None
        except OSError:
            return False
        if renewed is None:
            return False
    return time.time() - float(renewed) < LEASE


def renew_once():
    """Renew this process's pins that are still alive; drop the ones whose call or turn has ended."""
    me = identity()
    with _lock:
        held = list(_held.items())
    for name, alive in held:
        saved = read(name)
        if not saved or saved.get('owner') != me:
            with _lock:   # another release took the room over, or the pin was released
                if _held.get(name) is alive: _held.pop(name, None)
            continue
        try:
            going = True if alive is None else bool(alive())
        except Exception:
            going = True   # a failed check must not drop a live call's or turn's routing
        with _lock:
            if _held.get(name) is not alive:
                continue   # re-tracked meanwhile
            if not going:
                _held.pop(name, None)
        if going:
            saved['renewed'] = time.time()
            write(name, saved)
        else:
            (ROOT / (name + '.json')).unlink(missing_ok=True)


def _start_renewer():
    global _renewer
    with _lock:
        if _renewer is not None and _renewer.is_alive():
            return
        def loop():
            while True:
                time.sleep(RENEW)
                try:
                    renew_once()
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception('generation pins not renewed')
        # A thread, not an asyncio task: /internal/generation/activity counts tasks as work.
        _renewer = threading.Thread(target=loop, name='upkeep:generation-pins', daemon=True)
        _renewer.start()


def owner(kind, value):
    name = key(kind, value) if value else None
    saved = read(name) if name else None
    if current(saved, name):
        return read('release-' + saved['generation'])
    return None


def run_changed(row):
    if (row.get('metadata') or {}).get('started_by') == 'command_center':
        return
    # Only the process that created a turn may acquire its room. Other writers
    # may publish its result; they must not take ownership of that room.
    process = (row.get('metadata') or {}).get('process_owner')
    if process != identity():
        return
    from app.services.run_service import ACTIVE_RUN_STATES
    if row.get('state') not in ACTIVE_RUN_STATES:
        saved = read(key('room', row.get('room_id')))
        if not saved or saved.get('run_id') != row.get('id'):
            return
    run_id = row.get('id')
    track('room', row.get('room_id'), row.get('state') in ACTIVE_RUN_STATES, alive=lambda: run_active(run_id), run_id=run_id)


def run_active(run_id):
    """Whether the turn a room pin stands for is still running (a turn that died without its last state change used to
    keep its room on its release)."""
    from app.services.supabase_client import get_supabase_client
    from app.services.run_service import ACTIVE_RUN_STATES
    rows = get_supabase_client().client.table('agent_runs').select('state').eq('id', run_id).limit(1).execute().data
    return bool(rows) and rows[0].get('state') in ACTIVE_RUN_STATES


def target(kind, room_id=None, session_id=None):
    chosen = owner('call', session_id) or owner('voice-room', room_id) or owner('room', room_id) or read('active')
    return (chosen or {'core': 9000, 'sandbox': 8000})[kind]


def reserve_room(room_id):
    """Serialize pointer selection with an in-flight message before a run exists."""
    if not room_id:
        return None
    from app.services.job_process import lease
    import time
    name = key('room', room_id)
    deadline = time.monotonic() + 5
    while True:
        with lease(ROOT / (name + '.lock')) as locked:
            if locked:
                chosen = owner('room', room_id) or read('active')
                if not chosen: return None
                if not owner('room', room_id):
                    import uuid
                    token = uuid.uuid4().hex
                    write(name, {'generation': chosen['id'], 'owner': chosen['owner'], 'reservation': token, 'renewed': time.time()})
                    return chosen, token
                return chosen, None
        if time.monotonic() >= deadline: raise TimeoutError('Room routing is busy')
        time.sleep(.01)


def release_room(room_id, token):
    if not token: return
    from app.services.job_process import lease
    name = key('room', room_id)
    with lease(ROOT / (name + '.lock')) as locked:
        if not locked: return
        saved = read(name)
        if saved and saved.get('reservation') == token:
            (ROOT / (name + '.json')).unlink(missing_ok=True)


def legacy_room_alive(room_id):
    saved = read(key('legacy', room_id)) if room_id else None
    if not saved: return False
    from app.services.supabase_client import get_supabase_client
    from app.services.run_service import ACTIVE_RUN_STATES
    try:
        rows = get_supabase_client().client.table('agent_runs').select('state').in_('id', saved['runs']).execute().data
        active = any(row['state'] in ACTIVE_RUN_STATES for row in rows or [])
    except Exception:
        return True  # A failed lookup cannot transfer a potentially live turn.
    if not active: (ROOT / (key('legacy', room_id) + '.json')).unlink(missing_ok=True)
    return active


def refs(generation):
    for prefix in ('room-', 'call-', 'voice-room-', 'call-work-', 'after-call-'):
        for path in ROOT.glob(prefix + '*.json'):
            saved = read(path.stem)
            if saved and saved.get('generation') == generation and current(saved, path.stem):
                yield path.name


def sweep():
    """Delete pins that no longer count (their writer died, or it stopped renewing them)."""
    gone = []
    for prefix in ('room-', 'call-', 'voice-room-', 'call-work-', 'after-call-'):
        for path in ROOT.glob(prefix + '*.json'):
            saved = read(path.stem)
            if saved is not None and not current(saved, path.stem):
                path.unlink(missing_ok=True)
                gone.append(path.name)
    return gone
