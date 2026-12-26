"""What the call would put on the screen for the owner's words, asked of the real Jev over the owner's real things.

    python scripts/voice_show_eval.py <owner user id> [--uploads <uploads folder>] [--repeat N]

Builds the same question the router asks (call_catalog + voice_router.questions) for tests/voice_routes/show_requests.json.
Opens nothing. Exit 1 when something wrong would be shown or a thing asked for would not; exit 2 when Jev could not be asked.
"""
import argparse, asyncio, json, sys, time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def main():
    ap = argparse.ArgumentParser(); ap.add_argument('user'); ap.add_argument('--uploads'); ap.add_argument('--cases', default=str(ROOT / 'tests/voice_routes/show_requests.json')); ap.add_argument('--repeat', type=int, default=1)
    a = ap.parse_args()
    from app.services import call_catalog as cat, timeline_draft as td, voice_router as vr
    from app.services.jev_decisions import Decisions
    if a.uploads: td.UPLOAD_ROOT = Path(a.uploads) / 'production-assets'
    found = await cat.rows(a.user)
    cases = json.loads(Path(a.cases).read_text(encoding='utf-8'))['cases']
    call = SimpleNamespace(standalone_call=True, flow_open=False, opener=True)
    wrong = blind = 0; times = []
    gate = asyncio.Semaphore(4)
    async with Decisions(a.user, timeout=4, max_calls=len(cases) * a.repeat + 5) as judge:
        await judge._credential()
        async def one(case):
            turns = [{'role': r, 'text': t} for r, t in case.get('context') or []]
            short = cat.shortlist(found, case['say'], ' '.join(t['text'] for t in turns) + case['say'])
            state = {'conversation': turns + [{'role': '本人', 'text': case['say']}], 'running_work': [], 'screen': ''}
            asked = vr.questions([], cat.options(short), call)
            vr.fit(state, asked)
            async with gate:
                began = time.monotonic(); got = await judge.choose(state, asked); ms = round((time.monotonic() - began) * 1000)
            return case, short, got, ms
        for case, short, got, ms in await asyncio.gather(*(one(c) for c in cases for _ in range(a.repeat))):
            if not got.get('available'):
                blind += 1; print('??', case['id'], got.get('reason')); continue
            times.append(ms)
            route, p = vr.decide(got['answers'], [])
            route, row, sure, many = vr.settle(got['answers'], short, case['say'], route)
            shows = route in ('show', 'editor')
            opened = row['id'] if shows and row and sure >= vr.CONFIDENT else 'offer' if shows and len(many) > 1 else 'none'
            early = shows and row and p >= .8 and sure >= .75
            ok = any(opened.startswith(w) for w in case['open'].split('|')) or (opened == 'offer' and case.get('offer'))
            wrong += not ok
            print('OK' if ok else 'NG', case['id'], f'{route}({p:.2f}) {opened[:20]}({sure:.2f})', (row or {}).get('title', '')[:30], '先に開く' if early else '', f'{ms}ms',
                  '' if ok else f"← {case['open']} 一覧に{'ある' if any(r['id'].startswith(w) for r in short.values() for w in case['open'].split('|')) else 'ない'}")
    print(f'{len(cases) * a.repeat - wrong - blind}/{len(cases) * a.repeat}  外れ{wrong} 聞けず{blind}  判断 中央値{sorted(times)[len(times) // 2] if times else 0}ms')
    sys.exit(2 if blind == len(cases) * a.repeat else 1 if wrong else 0)


if __name__ == '__main__':
    asyncio.run(main())
