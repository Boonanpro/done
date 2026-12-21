"""Does what serves the owner run the code Dan shipped and tested?

Dan tests its fixes against the current release (a test call in a test room, its own browser) while the owner can be
served by something older: a room still pinned to an old release, an old release kept up by a tab's feed, the gateway,
the service Core on 9000 or the dashboard build. On 2026-12-21 the owner's calls had run the 12/18 release for three
days while Dan reported the 12/21 fixes as working. Run this after a ship before saying it works, and first when the
owner reports something Dan believed fixed.

  python scripts/drift.py            # what runs what; exit 1 when something serving the owner is behind
  python scripts/drift.py --room ID  # also: which release this room's chat and calls go to now

The gateway brings the gateway, 9000 and the dashboard up to date by itself at a quiet moment
(app/core/code_follow.py), and pins lapse when their call or turn ends (app/core/generations.py), so a NG here that
does not clear within a few minutes is a bug to fix, not to wait out.
"""
import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core import code_follow as F
from app.core import generations as G



def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--room')
    args = parser.parse_args()
    head = F.head()
    behind = []
    print(f'folder (GitHub main): {head[:12]}')

    def line(name, commit, stale, note=''):
        state = 'NG' if stale else ('?' if stale is None else 'OK')
        if stale: behind.append(name)
        files = f'  {len(stale)} files behind: ' + ', '.join(stale[:4]) + (' …' if len(stale) > 4 else '') if stale else ''
        print(f'[{state}] {name}: {(commit or "unknown")[:12]}{note}{files}')

    g = F.gateway_process()
    if g:
        commit = F.commit_at(g[1])
        line('gateway', commit, F.changed_since(commit, F.GATEWAY_CODE), f' (since {time.strftime("%m-%d %H:%M", time.localtime(g[1]))})')
    core = F.service_core()
    if core:
        commit = F.commit_at(core[1])
        line('service core 9000/8000', commit, F.changed_since(commit, F.SERVICE_CODE),
             f' (since {time.strftime("%m-%d %H:%M", time.localtime(core[1]))})')
    built = F.screen_built()
    if built:
        commit = F.commit_at(built)
        line('dashboard 3000', commit, F.changed_since(commit, F.SCREEN_CODE))
    active = G.read('active') or {}
    line('active release', active.get('commit'), F.changed_since(active.get('commit'), F.SERVICE_CODE),
         f' ({active.get("id")}, core {active.get("core")})')

    # Other releases still up, and what keeps each one.
    for path in sorted(G.ROOT.glob('release-*.json')):
        release = G.read(path.stem)
        if not release or release.get('retired') or release['id'] == active.get('id') or not G.living(release.get('owner')):
            continue
        held = list(G.refs(release['id']))
        rooms = [(G.read(Path(h).stem) or {}).get('room_id') or (G.read(Path(h).stem) or {}).get('run_id') for h in held]
        why = ('pins: ' + ', '.join(f'{h.split("-")[0]} {str(r)[:8]}' for h, r in zip(held, rooms))) if held else 'no pin (open streams or not yet retired)'
        print(f'[--] older release still up: {release["id"]} core {release.get("core")}: {why}')
        if held:
            behind.append(release['id'])

    if args.room:
        for kind in ('voice-room', 'room'):
            name = G.key(kind, args.room)
            saved = G.read(name)
            if saved:
                print(f'room {args.room[:8]} {kind}: {saved.get("generation")} '
                      f'{"counts" if G.current(saved, name) else "lapsed"}')
        port = G.target('core', args.room)
        print(f'room {args.room[:8]}: chat and a new call go to core {port}'
              + (' (active)' if port == active.get('core') else ' (NOT the active release)'))
        if port != active.get('core'):
            behind.append('room ' + args.room[:8])
    print('RESULT: ' + ('NG ' + ', '.join(behind) if behind else 'OK'))
    return 1 if behind else 0


if __name__ == '__main__':
    sys.exit(main())
