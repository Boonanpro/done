"""Offline route comparison. No executor, no live connection, no external actions.
Uses the owner's existing circuit reader and budgeted Jev. Private cache stays outside git.
"""

import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ROOT = Path.home() / "done"
load_dotenv(ROOT / ".env")
from app.services import voice_router as vr, jev_browser_budget, prompt_store
from app.services.jev_decisions import Decisions
from app.services.call_direct import editor_request, owner_context
from app.services.call_send import wants_send

CACHE = Path(".tmp/flow")
CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
LOG = ROOT / ".tmp/voice-sideband.jsonl"
# Manually segmented requests independent of predictions. One intent may span
# several utterances (including repeated demands for the same missing editor).
# Inclusive transcript row ranges. Unlabelled chatter is not a successful task.
CASES = {
    2: "9-10 13-17 18-28 29-35 38-46 49-52 56-63 70-73 75-80",
    3: "1-4 7-13 16-22 25-32 36-41 44-49 52:end",
    4: "0-3 6-13 14-15 16-19 21-28 29-32 35-38 39-43 45-51",
    5: "1-7 10-12 17-21 26:dev 28-29 30-35 36 51:status 53-55 66-71:status 81-84",
    6: "0-4 7-11 12-14 16 18-20",
    7: "1-9 10-13 21-22 24-26 29:status 31",
    8: "1-6 8-11 12-16 18-20 23-25 27-33 34:status 36-42 63:status 67-73 75-80",
    12: "1-7 10-14 22-26:show 31-33:show",
    17: "5-7:message 13-17 24-25:message 36-39:message 42 46-57:message 70:status 90-93:message",
    20: "2-9 12-40:editor 43-45:end",
}
ACCEPT = dict(
    work="make change document",
    dev="dan make change",
    message="message change app",
    show="show",
    editor="editor",
    status="status",
    end="end",
)


def corpus():
    rows = [json.loads(l) for l in LOG.read_text().splitlines()]
    calls = [
        s for s in rows if s["phase"] == "sideband_attached" and "2026-11-26" <= s["at"] <= "2026-12-13T03:43"
    ]
    assert len(calls) == 22
    for n, s in enumerate(calls):
        path = CACHE / f"{n}.json"
        if not path.exists():
            from app.services import conversation_circuit as c
            from app.services.supabase_client import get_supabase_client

            steps = c.snapshot(
                get_supabase_client().client,
                s["room_id"],
                jev_browser_budget.read()["user_id"],
                "voice/" + s["session_id"],
            )["steps"]
            path.write_text(
                json.dumps(
                    [
                        (x["at"], x["label"] == "聞き取った言葉", x["detail"])
                        for x in steps
                        if x["label"] in ("聞き取った言葉", "ダンが話した言葉")
                    ],
                    ensure_ascii=False,
                )
            )
        turns = sorted(json.loads(path.read_text()), key=lambda t: t[0])
        if not turns:
            for p in (ROOT / ".data/voice-followups").glob("*/*.json"):
                d = json.loads(p.read_text())
                if d["room_id"] == s["room_id"] and d["began"][:16] == s["at"][:16]:
                    turns = [(d["began"], t["role"] == "user", t["text"]) for t in d["turns"]]
                    break
        yield n, turns, [r for r in rows if r.get("session_id") == s["session_id"]]


async def classify(judge, n, turns, events):
    path = CACHE / f"choices-{n}.json"
    cache = json.loads(path.read_text()) if path.exists() else {}
    history = []
    dialogue = SimpleNamespace(standalone_call=n in (12, 17, 20))
    for k, (at, human, text) in enumerate(turns):
        history.append(dict(role="user" if human else "assistant", text=text))
        if not human or str(k) in cache:
            continue
        if "--classify" not in sys.argv:
            raise SystemExit("発話の判断記録が不足しています。再計測時のみ --classify を指定してください。")
        # Use the same prior work labels and conversation in both paths.
        jobs = [e for e in events if e["at"] <= at and e["phase"] == "route_job_started"]
        running = [dict(label="直前の" + e["route"], kind="job", id=e["job_id"]) for e in jobs[-2:]]
        state = dict(
            conversation=[
                dict(role="本人" if t["role"] == "user" else "ダン", text=t["text"][:600])
                for t in history[-10:]
            ],
            running_work=[w["label"] for w in running],
            screen="",
        )
        asked = vr.questions(running, {}, dialogue)
        vr.fit(state, asked)
        got = await judge.choose(state, asked, model=prompt_store.text("call/router-model").strip())
        if not got.get("available"):
            raise RuntimeError(got.get("reason"))
        route, p = vr.decide(got["answers"], running, float(prompt_store.text("call/router-threshold")))
        cache[str(k)] = [route.split(":")[0], p]
        path.write_text(json.dumps(cache))
    return cache


def replay(n, turns, events, cache):
    # Reuse the delegation and recovery triggers from the actual call. A trigger
    # consumes a window once. For the candidate, dispatch at each transcript end.
    triggers = set()
    for e in events:
        if e["phase"] != "route_chosen":
            continue
        k = max((k for k, (at, h, _) in enumerate(turns) if h and at <= e["at"]), default=-1)
        triggers.add(k)
    history = []
    current, single = {}, {}
    for k, (at, h, text) in enumerate(turns):
        if h:
            route, p = cache[str(k)]
            single[k] = route
            if n in (12, 17, 20) and editor_request(text, owner_context(history)):
                current[k] = "editor"
            elif k in triggers or (route == "editor" and p >= 0.85):
                current[k] = "message" if wants_send(text) else route
        history.append(dict(role="user" if h else "assistant", text=text))
    return current, single


def score(n, hits):
    counts = []
    for case in CASES.get(n, "").split():
        span, _, kind = case.partition(":")
        a, b = int(span.split("-")[0]), int(span.split("-")[-1])
        valid = ACCEPT[kind or "work"].split()
        counts.append(sum(route in valid for k, route in hits.items() if a <= k <= b))
    return [len(counts), counts.count(0), sum(max(0, x - 1) for x in counts)]


async def main():
    totals = [[0, 0, 0], [0, 0, 0]]
    results_by_call = []
    async with Decisions(jev_browser_budget.read()["user_id"], timeout=4, max_calls=600) as judge:
        for n, turns, events in corpus():
            if "--classify" not in sys.argv and turns and not (CACHE / f"choices-{n}.json").exists():
                raise SystemExit(
                    "判断記録がありません。承認済みの利用枠で再計測する時だけ --classify を指定してください。"
                )
            cache = await classify(judge, n, turns, events)
            results = [score(n, arm) for arm in replay(n, turns, events, cache)]
            results_by_call.append(
                dict(
                    utterances=len(cache),
                    requests=results[0][0],
                    current=results[0][1:],
                    single=results[1][1:],
                )
            )
            print(n, len(cache), results, flush=True)
            totals = [[a + b for a, b in zip(t, r)] for t, r in zip(totals, results)]
    print(totals)
    if "--report" in sys.argv:
        target = Path("frontend/src/components/prompts/call-comparison.json")
        target.write_text(
            json.dumps(
                dict(
                    calls=len(results_by_call),
                    spoken=sum(bool(r["utterances"]) for r in results_by_call),
                    utterances=sum(r["utterances"] for r in results_by_call),
                    requests=totals[0][0],
                    current=dict(missed=totals[0][1], repeated=totals[0][2]),
                    single=dict(missed=totals[1][1], repeated=totals[1][2]),
                ),
                indent=2,
            )
            + chr(10)
        )


if __name__ == "__main__":
    asyncio.run(main())
