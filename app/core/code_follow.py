"""Keep the long-lived processes on the code that was shipped.

Releases (scripts/core_release.py) start a new Core and Sandbox for every ship, but three processes are not part of a
release and kept the code they were started with:
- the gateway (this process; every request of the owner's goes through it). On 2026-12-21 it still ran the code of
  11/23, so the fixes of 11/28 for retiring old releases never ran and a release of 12/2 was still up;
- the service Core on 9000 and its Sandbox on 8000 (Dan's tools, the browser, the pollers, the chat feed). It was
  restarted only when a ship asked for an idle restart, and ran the code of 12/17 for four days.
Dan tested its fixes against the current code while the owner was served by these. This loop, run in the gateway,
finds when either runs older code than the folder it was started from and brings it up to date at a quiet moment.

Which commit a process runs is read from the folder's git reflog: the last HEAD move before the process started.
"""
import asyncio
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import psutil

ROOT = Path(__file__).resolve().parents[2]
CHECK = 120                     # seconds between looks
HANDOVER_AGAIN = 30 * 60        # an idle restart of the service Core handed over is not handed over again for this long
SERVICE_CODE = ('app', 'requirements.txt', 'scripts/mac/run_core.sh')
# What the gateway imports from the folder, as seen from another process (the gateway itself reads its own modules).
GATEWAY_CODE = ('app/core/gateway.py', 'app/core/generations.py', 'app/core/generation_retirement.py',
                'app/core/generation_supervisor.py', 'app/core/code_follow.py', 'app/core/job_dispatcher.py',
                'app/services/job_process.py', 'scripts/run_gateway.py')
# The dashboard's production build (3000). Artifact pages come from the development server (3001), always current.
SCREEN_CODE = ('frontend', ':!frontend/src/app/artifacts', ':!frontend/public/artifacts')
log = logging.getLogger(__name__)


def git(*args):
    return subprocess.run(['git', *args], cwd=str(ROOT), capture_output=True, text=True, timeout=30)


def head():
    return git('rev-parse', 'HEAD').stdout.strip()


def commit_at(started):
    """The commit the folder was on when a process started at `started` (unix time), or None when unknown."""
    out = git('reflog', '--date=unix', '--format=%H %gd', 'HEAD').stdout.split('\n')
    for line in out:   # newest first
        parts = line.split()
        if len(parts) < 2 or '{' not in parts[1]:
            continue
        try:
            moved = int(parts[1].split('{', 1)[1].rstrip('}'))
        except ValueError:
            continue
        if moved <= started:
            return parts[0]
    return None


def changed_since(commit, paths):
    """Files under paths that differ between commit and the folder's HEAD ([] when none; None when unknown)."""
    if not commit:
        return None
    p = git('diff', '--name-only', commit, 'HEAD', '--', *paths)
    if p.returncode:
        return None
    return [line for line in p.stdout.splitlines() if line]


def own_files():
    """The files of the folder this process has imported."""
    found = set()
    for module in list(sys.modules.values()):
        path = getattr(module, '__file__', None)
        if not path:
            continue
        try:
            relative = Path(path).resolve().relative_to(ROOT)
        except ValueError:
            continue
        if relative.parts and relative.parts[0] not in ('.venv', 'node_modules'):
            found.add(relative.as_posix())
    return sorted(found)


def started(pid):
    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return None


def service_core():
    """(pid, started) of the process listening on 9000, or None."""
    for p in psutil.process_iter(['cmdline']):
        cmd = p.info.get('cmdline') or []
        if 'app.core.main:app' in cmd and '--port' in cmd and cmd[cmd.index('--port') + 1:][:1] == ['9000']:
            try:
                return p.pid, p.create_time()
            except psutil.Error:
                return None
    return None


def status():
    """What each long-lived process runs, against the folder's HEAD. Used by the loop and by scripts/drift.py."""
    now = head()
    rows = {}
    me = started(os.getpid())
    commit = commit_at(me) if me else None
    rows['gateway'] = {'pid': os.getpid(), 'commit': commit, 'stale': changed_since(commit, own_files())}
    core = service_core()
    if core:
        commit = commit_at(core[1])
        rows['service_core'] = {'pid': core[0], 'commit': commit, 'stale': changed_since(commit, SERVICE_CODE)}
    built = screen_built()
    if built:
        commit = commit_at(built)
        rows['screens'] = {'commit': commit, 'stale': changed_since(commit, SCREEN_CODE)}
    return now, rows


def screen_built():
    """When the running dashboard build was made (unix time), from frontend_prod.py's state, or None."""
    import json
    try:
        state = json.loads((ROOT / '.tmp' / 'frontend_prod.json').read_text())
    except (OSError, ValueError):
        return None
    dist = str(state.get('dist') or '')
    try:
        return int(dist.rsplit('-', 1)[1])
    except (IndexError, ValueError):
        return None


def rebuild_screens():
    """Build the dashboard from the folder and switch 3000 to it (the running one keeps serving until then)."""
    from app.core.generations import without_turn
    with (ROOT / 'logs' / 'code_follow_frontend.log').open('ab') as out:
        subprocess.Popen([sys.executable, str(ROOT / 'scripts' / 'frontend_prod.py'), 'restart'], cwd=str(ROOT),
                         stdin=subprocess.DEVNULL, stdout=out, stderr=out, close_fds=True, start_new_session=True,
                         env=without_turn(os.environ))


def screens_building():
    for p in psutil.process_iter(['cmdline']):
        cmd = p.info.get('cmdline') or []
        if any(a.endswith('frontend_prod.py') for a in cmd) and ('restart' in cmd or 'build' in cmd):
            return True
    return False


def gateway_process():
    for p in psutil.process_iter(['cmdline']):
        if any(a.endswith('run_gateway.py') for a in (p.info.get('cmdline') or [])):
            try:
                return p.pid, p.create_time()
            except psutil.Error:
                return None
    return None


def gateway_behind():
    """From another process: the gateway's files that changed since it started ([] when current, None unknown)."""
    g = gateway_process()
    return changed_since(commit_at(g[1]), GATEWAY_CODE) if g else None


def restart_gateway_now():
    """From another process, at a moment nothing runs (restart_dan_core.py's idle restart): launchd starts it again."""
    import urllib.request
    subprocess.run(['launchctl', 'kickstart', '-k', f'gui/{os.getuid()}/com.dan.gateway'], capture_output=True)
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            with urllib.request.urlopen('http://127.0.0.1:9100/_gateway/health', timeout=3) as r:
                if r.status == 200: return True
        except Exception:
            pass
        time.sleep(1)
    return False


def restart_pending():
    for p in psutil.process_iter(['cmdline']):
        cmd = p.info.get('cmdline') or []
        if '--outside' in cmd and any(a.endswith('restart_dan_core.py') for a in cmd):
            return True
    return False


def hand_over_service_restart():
    """Restart 9000/8000 the moment nothing runs (restart_dan_core.py waits for calls, turns and parallel work)."""
    from app.api.prompts_screen import DEV_LEAD_ROOM
    cmd = [sys.executable, str(ROOT / 'scripts' / 'restart_dan_core.py'), '--when-idle', '--outside', '--quiet',
           '--room', DEV_LEAD_ROOM, '--then', '', '--asked', str(time.time())]
    from app.core.generations import without_turn
    subprocess.Popen(cmd, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, start_new_session=True, env=without_turn(os.environ))


def quiet():
    """Nothing but tabs' feeds goes through the gateway, and no call is going."""
    from app.core import generation_retirement as retirement
    from app.core import generations as G
    if any(retirement.working(port) > 0 for port in list(retirement.connections)):
        return False
    for path in G.ROOT.glob('call-*.json'):
        if not path.name.startswith('call-work-') and G.current(G.read(path.stem), path.stem):
            return False
    return True


def restart_gateway():
    """Close the tabs' feeds (they reconnect in a few seconds) and stop; launchd (KeepAlive) starts the gateway again
    on the folder's code."""
    from app.core import generation_retirement as retirement
    for closers in list(retirement.feeds.values()):
        for close in list(closers):
            close()
    log.warning('gateway runs older code than the folder; restarting it')
    os.kill(os.getpid(), signal.SIGTERM)


async def loop():
    handed = rebuilt = 0.0
    while True:
        await asyncio.sleep(CHECK)
        try:
            now, rows = await asyncio.to_thread(status)
            core = rows.get('service_core') or {}
            if core.get('stale') and not await asyncio.to_thread(restart_pending) and time.time() - handed > HANDOVER_AGAIN:
                log.warning('service core %s runs %s, folder is on %s; idle restart handed over',
                            core.get('pid'), (core.get('commit') or '?')[:12], now[:12])
                await asyncio.to_thread(hand_over_service_restart)
                handed = time.time()
            screens = rows.get('screens') or {}
            if screens.get('stale') and time.time() - rebuilt > HANDOVER_AGAIN and not await asyncio.to_thread(screens_building):
                log.warning('dashboard build is from %s, folder is on %s; rebuilding', (screens.get('commit') or '?')[:12], now[:12])
                await asyncio.to_thread(rebuild_screens)
                rebuilt = time.time()
            if rows['gateway'].get('stale') and quiet():
                restart_gateway()
                return
        except Exception:
            log.exception('code follow check failed')


def start():
    if os.environ.get('DAN_CODE_FOLLOW', '1') == '0':
        return lambda: None
    task = asyncio.get_running_loop().create_task(loop())
    return task.cancel
