"""Jev's options on the call, for the owner to see and change (2026-12-17, the owner: 「そのJevの選択肢を可視化しよう。必要なら
中身を自分で書き換えたり挙動の調整できるようにしたい。それが出来て意味がある。」).

What the screen (dev-lead 「会話の流れ」, the Jev box) shows and changes are the same files the router reads at each use:
call/router-routes (each option and its description, Jev reads them), call/router-ask (the question), call/router-threshold
(the bar below which Jev 「決めきれず」) and call/router-places (where each option is handled, voice_router.place_of).
A draft can be tried before it is saved: one sentence (/try) or the owner's real requests of tests/voice_routes (/check),
asked of Jev with the same questions the router builds during a call.
"""
import asyncio
import json
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.conversation_circuit import owner
from app.services import prompt_store, voice_router as vr

router = APIRouter(prefix='/jev')
ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / 'tests' / 'voice_routes' / 'real_requests.json'
IDS = {'routes': 'call/router-routes', 'ask': 'call/router-ask', 'threshold': 'call/router-threshold', 'places': 'call/router-places'}
PLACE_NAME = {'here': 'その場で（Mac mini）', 'seek': 'Flash（短い調べもの）', 'luna': 'Luna', 'astra': 'Astra（並行作業）'}
BUILTIN = tuple(prompt_store.entry('call/router-routes').get('keys') or ())


def _name(key):
    from app.services import call_flow
    name = call_flow.LABELS.get(key)
    return name if name and key in BUILTIN else key


def _instant(at):
    from datetime import datetime, timezone
    try: return datetime.fromisoformat(str(at)).astimezone(timezone.utc)
    except ValueError: return datetime.min.replace(tzinfo=timezone.utc)


def _usage():
    """How often each option was chosen on the owner's calls, and his last words for it, from the call records
    (voice_sideband.LOG, the same rows 「会話の流れ」 plays). Older route names that are one option now count for it."""
    from app.services import voice_sideband
    from app.services.conversation_circuit import LIVE_ROOT
    log = voice_sideband.LOG
    paths = dict.fromkeys(p.resolve() for base in (LIVE_ROOT / '.tmp' / log.name, log) for p in (base.with_suffix('.previous.jsonl'), base))
    rows, seen = [], set()
    for path in paths:
        try:
            with path.open(encoding='utf-8') as stream:
                for line in stream:
                    if '"route_chosen"' not in line:
                        continue
                    try: row = json.loads(line)
                    except ValueError: continue
                    mark = (row.get('session_id'), row.get('delegation_id'), row.get('at'))
                    if mark in seen: continue
                    seen.add(mark)
                    rows.append(row)
        except FileNotFoundError:
            continue
    rows.sort(key=lambda r: r.get('at') or '')
    keys = vr.route_keys()
    # the last time the options, their places, the bar or the question changed: what Jev chose since then is the effect of it
    changed_at = ''
    for pid in IDS.values():
        try: last = (prompt_store.history(pid) or [{}])[0]
        except (KeyError, OSError): continue
        if last.get('by') != 'seed': changed_at = max(changed_at, str(last.get('at') or ''))
    def after(at): return bool(changed_at) and _instant(at) >= _instant(changed_at)
    by, undecided, other = {}, [], []
    for row in rows:
        route = str(row.get('route') or '')
        key = route.split(':')[0]
        p = float(row.get('probability') or 0)
        example = {'text': str(row.get('text') or '').strip()[-160:], 'p': p, 'at': row.get('at') or ''}
        if key == 'other':
            undecided.append(example)
        elif key in keys:
            by.setdefault(key, []).append(example)
        elif key in vr.TO_PARALLEL and 'work' in keys:
            by.setdefault('work', []).append(example)
        else:
            other.append({**example, 'route': key})
    tail = lambda items: list(reversed([e for e in items if e['text']][-5:]))
    # the owner's words are in the records only from 12/16; his real requests of the check (tests/voice_routes) fill in
    samples = {}
    try: cases = json.loads(CASES.read_text(encoding='utf-8'))['cases']
    except (OSError, ValueError, KeyError): cases = []
    for case in cases:
        first = (case.get('expect') or [''])[0]
        key = first if first in keys else 'work' if first in vr.TO_PARALLEL and 'work' in keys else ''
        if key and not case.get('running'):
            samples.setdefault(key, []).append(case['say'][-160:])
    recent = lambda items: sum(1 for e in items if after(e['at']))
    return {'since': rows[0]['at'] if rows else '', 'total': len(rows), 'samples': {k: v[:4] for k, v in samples.items()},
            'changed_at': changed_at, 'total_recent': sum(1 for r in rows if after(r.get('at') or '')),
            'options': {k: {'count': len(v), 'recent': recent(v), 'examples': tail(v)} for k, v in by.items()},
            'undecided': {'count': len(undecided), 'recent': recent(undecided), 'examples': tail(undecided)},
            'other': {'count': len(other), 'examples': tail(other)}}


def _state():
    routes = prompt_store.text(IDS['routes'])
    places_text = prompt_store.text(IDS['places'])
    table = vr.parse_places(places_text)
    options = []
    for key, text in prompt_store.parse_sections(routes).items():
        options.append({'key': key, 'name': _name(key), 'text': text, 'builtin': key in BUILTIN,
                        'place': vr.place_of(key, table), 'default_place': vr.default_place(key) or 'astra',
                        'allowed': list(vr.allowed_places(key))})
    ask, threshold = prompt_store.text(IDS['ask']), prompt_store.text(IDS['threshold'])
    try: cases = len(json.loads(CASES.read_text(encoding='utf-8'))['cases'])
    except (OSError, ValueError, KeyError): cases = 0
    return {'options': options, 'ask': ask, 'threshold': float(threshold), 'place_names': PLACE_NAME,
            'sha': {'routes': prompt_store.sha(routes), 'ask': prompt_store.sha(ask), 'threshold': prompt_store.sha(threshold),
                    'places': prompt_store.sha(places_text)},
            'usage': _usage(), 'cases': cases}


class Draft(BaseModel):
    options: list[dict] | None = None   # [{key, text, place}] in order
    ask: str | None = None
    threshold: float | None = Field(default=None, ge=0, le=1)


def _draft(body: Draft):
    """(routes {key: text}, ask, threshold, places {key: place}) of the draft, the saved text where it says nothing."""
    if body.options is not None:
        routes = {str(o.get('key') or '').strip(): str(o.get('text') or '').strip() for o in body.options}
        table = {str(o.get('key') or '').strip(): str(o.get('place') or '') for o in body.options}
        text = prompt_store.format_sections(routes)
        problems = prompt_store.problems(IDS['routes'], text) + prompt_store.problems(IDS['places'], _places_text(table))
        if problems:
            raise HTTPException(422, ' '.join(problems))
    else:
        routes, table = vr._PROMPTS['ROUTES'](), vr.places()
    ask = prompt_store.text(IDS['ask']) if body.ask is None else body.ask.strip()
    if not ask:
        raise HTTPException(422, '問いかけは空にできません。')
    threshold = float(prompt_store.text(IDS['threshold'])) if body.threshold is None else body.threshold
    return routes, ask, threshold, table


def _places_text(table):
    return '\n'.join(f'{k}: {v}' for k, v in table.items() if k)


def _decision(answers, threshold, table):
    route, probability, _, answer = vr.route_choice(answers, [], threshold, table)
    raw = ((answers or {}).get('route') or {}).get('probabilities') or {}
    place = 'astra' if route == 'other' else vr.place_of(route, table) or route
    return {'route': route, 'answer': answer, 'probability': round(probability, 3), 'place': place,
            'undecided': route == 'other', 'probabilities': {k: round(float(v), 3) for k, v in sorted(raw.items(), key=lambda kv: -float(kv[1] or 0))}}


async def _ask(judge, words, context, routes, ask, model):
    turns = [{'role': who, 'text': text} for who, text in context] + [{'role': '本人', 'text': words}]
    state = {'conversation': turns, 'running_work': [], 'screen': ''}
    started = time.monotonic()
    got = await judge.choose(state, vr.questions([], {}, None, routes, ask), model=model)
    return got, round((time.monotonic() - started) * 1000)


class Try(Draft):
    words: str = Field(min_length=1, max_length=2000)


@router.get('')
async def jev_options(user=Depends(owner)):
    return await asyncio.to_thread(_state)


@router.post('/try')
async def jev_try(body: Try, user=Depends(owner)):
    """One sentence asked of Jev with the draft: what each option got, and where the request would go."""
    routes, ask, threshold, table = await asyncio.to_thread(_draft, body)
    from app.services.jev_decisions import Decisions
    model = prompt_store.text('call/router-model').strip()
    async with Decisions(user, timeout=4.0, max_calls=1) as judge:
        got, ms = await _ask(judge, body.words.strip(), [], routes, ask, model)
    if not got.get('available'):
        raise HTTPException(503, vr.unavailable_reason(got.get('reason')))
    return {**_decision(got['answers'], threshold, table), 'ms': ms}


@router.post('/check')
async def jev_check(body: Draft, user=Depends(owner)):
    """The owner's real requests (tests/voice_routes/real_requests.json, the ones scripts/voice_route_eval.py uses) asked of
    Jev with the draft. A request that went to an option he added, where it used to go to the parallel work, is shown as moved,
    not as wrong: that is what adding it was for."""
    routes, ask, threshold, table = await asyncio.to_thread(_draft, body)
    cases = [c for c in json.loads(CASES.read_text(encoding='utf-8'))['cases'] if not c.get('running')]
    from app.services.jev_decisions import Decisions
    model = prompt_store.text('call/router-model').strip()
    gate = asyncio.Semaphore(6)

    async def one(judge, case):
        async with gate:
            got, ms = await _ask(judge, case['say'], case.get('context') or [], routes, ask, model)
        expect = sorted({vr.destination(e, table) for e in case['expect']})
        if not got.get('available'):
            return {'id': case['id'], 'say': case['say'], 'expect': expect, 'result': 'blind', 'ms': ms}
        d = _decision(got['answers'], threshold, table)
        went = vr.destination(d['route'], table) if not d['undecided'] else 'parallel'
        added = d['route'].split(':')[0] not in BUILTIN and d['route'] in routes
        result = 'ok' if went in expect else 'moved' if added and 'parallel' in expect else 'wrong'
        return {'id': case['id'], 'say': case['say'], 'expect': expect, 'went': went, 'result': result, 'ms': ms, **d}

    async with Decisions(user, timeout=4.0, max_calls=len(cases) + 2) as judge:
        out = await asyncio.gather(*(one(judge, c) for c in cases))
    count = lambda r: sum(1 for c in out if c['result'] == r)
    times = sorted(c['ms'] for c in out if c['result'] != 'blind')
    return {'cases': out, 'total': len(out), 'ok': count('ok'), 'moved': count('moved'), 'wrong': count('wrong'),
            'blind': count('blind'), 'undecided': sum(1 for c in out if c.get('undecided')),
            'ms': times[len(times) // 2] if times else 0}


class Save(Draft):
    sha: dict[str, str] = {}
    note: str = ''


@router.post('/save')
async def jev_save(body: Save, user=Depends(owner)):
    """Save what changed of the draft, each file with the version the screen started from (a change made meanwhile refuses)."""
    routes, ask, threshold, table = await asyncio.to_thread(_draft, body)
    note = body.note or '会話の流れの「Jev の選択肢」から直した'
    texts = {'routes': prompt_store.format_sections(routes), 'ask': ask,
             'threshold': f'{threshold:g}', 'places': _places_text(table)}

    def save():
        saved = []
        for name, text in texts.items():
            if getattr(body, {'routes': 'options', 'places': 'options'}.get(name, name)) is None:
                continue
            pid = IDS[name]
            if prompt_store.text(pid) == text:
                continue
            prompt_store.save(pid, text, 'owner', note, body.sha.get(name) or None)
            saved.append(pid)
        return saved
    try:
        saved = await asyncio.to_thread(save)
    except ValueError as exc: raise HTTPException(422, str(exc))
    except RuntimeError as exc: raise HTTPException(409, str(exc))
    return {'saved': saved, **(await asyncio.to_thread(_state))}
