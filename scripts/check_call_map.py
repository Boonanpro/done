"""Drive /call with a local peer only. No microphone, calls, jobs or real saves."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

from check_call_plain import INIT, PEER
from playwright.sync_api import sync_playwright
from dotenv import load_dotenv

load_dotenv(Path.home() / "done/.env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import voice_router, voice_sideband, voice_stage, call_direct, prompt_store


def run(base, tag, tmp, width=1260):
    room = str(uuid4())
    project = {"id": "local", "room_id": room, "title": "Done", "metadata": {"role": "command_center"}}
    dialogue = voice_sideband.Dialogue()
    dialogue.standalone_call = True
    dialogue.session_id = "local"
    voice_stage.ROOT = tmp
    stage = voice_stage.Stage(room, "local", dialogue, lambda *a, **k: None, user_id="local")
    stage.direct_allowed = True
    router = voice_router.Router(
        "local", "local", room, dialogue, None, stage.record, {}, stage=stage, observe_only=True
    )
    router.reply = AsyncMock()
    router._settle = AsyncMock()
    router.judge = True
    router.route = AsyncMock(return_value=("status", "", "", 1, 0))
    router.status_text = lambda: "状態"
    router.to_chat_dan = AsyncMock()
    out = Path(".tmp/flow")
    out.mkdir(parents=True, exist_ok=True)

    def intercept(r):
        req = r.request
        u = urlsplit(req.url)
        path = u.path
        if not path.startswith("/api/") and req.method == "GET":
            return r.continue_() if u.netloc == urlsplit(base).netloc else r.abort()
        data = {
            "accepted": True,
            "user": {"id": "local"},
            "messages": [],
            "events": [],
            "models": [],
            "jobs": [],
            "options": [],
            "artifacts": [],
        }
        if path.rstrip("/").endswith("/projects"):
            data = {"projects": [project]}
        elif path.endswith("/projects/local"):
            data = project
        elif path.endswith("/live/session"):
            assert req.post_data_json["standalone_call"]
            data = {"session": {"id": "local"}, "transport": {"sdp": "local"}}
        elif "/voicelog/stage/" in path:
            if path.endswith("/focus"):
                data = call_direct.focus(stage, req.post_data_json)
            else:
                time.sleep(0.045)
                data = stage.state()
        elif path.endswith("/backend/routing"):
            from app.services.call_flow import snapshot

            data = snapshot(dialogue)
        elif path.endswith("/prompts"):
            data = {
                "places": [],
                "prompts": [
                    dict(p, chars=1) for p in prompt_store.catalog()["prompts"] if p["id"].startswith("call/")
                ],
            }
        elif path.endswith("/board-layout"):
            data = {"nodes": {}, "edges": {}, "frames": {}}
        elif path.endswith("/working"):
            data = {}
        r.fulfill(json=data)

    with sync_playwright() as pw, ThreadPoolExecutor(1) as pool:
        b = pw.chromium.launch(channel="chrome", args=["--mute-audio"])
        page = b.new_page(
            viewport={"width": width, "height": 720 if width > 700 else 492}, service_workers="block"
        )
        page.route("**/*", intercept)
        page.route_web_socket("**/*", lambda ws: ws.connect_to_server() if "/_next/" in ws.url else None)
        page.on("pageerror", lambda e: print("page error", str(e)[:140]))
        page.add_init_script("if(window === window.top){" + INIT + PEER + "}")
        page.set_default_timeout(12000)
        page.goto(base + "/call", wait_until="domcontentloaded")
        page.get_by_role("button", name="ダンに電話する").click()
        page.locator('section[aria-label="通話の資料"]').wait_for()

        def ask(words):
            dialogue.add("user", words)
            f = pool.submit(asyncio.run, router.answer("test", time.monotonic()))
            for _ in range(150):
                page.wait_for_timeout(60)
                if f.done():
                    break
            f.result(timeout=1)
            dialogue.add("assistant", str(router.reply.call_args.args[2] if router.reply.called else "はい"))

        ask("今の流れ見せて" if width > 700 else "指示文出して")
        page.wait_for_timeout(1300)
        page.screenshot(path=str(out / (tag + ".png")))
        assert page.locator("[data-freeboard]").is_visible(), page.locator("body").inner_text()[:150]
        assert stage.direct.get("visible")
        for node in ("shortcut", "promise", "heard", "prefetch"):
            assert page.locator('[data-arch-node="' + node + '"]').count() == 1
        from app.services.call_flow import replay_log

        rows = [
            json.loads(s) for s in (Path.home() / "done/.tmp/voice-sideband.jsonl").read_text().splitlines()
        ]
        sid = next(
            x["session_id"]
            for x in rows
            if x["phase"] == "sideband_attached" and x["at"].startswith("2026-12-13T02:54")
        )
        events = [x for x in rows if x.get("session_id") == sid]
        decision = next(x for x in events if x["phase"] == "route_chosen" and x["route"] == "site")
        from compare_call_routes import corpus

        turns = next(ts for _, ts, log in corpus() if log[0].get("session_id") == sid)
        i = 0
        for e in events:
            while i < len(turns) and turns[i][0] <= e["at"]:
                _, human, words = turns[i]
                dialogue.history.append(dict(role="user" if human else "assistant", text=words))
                i += 1
            replay_log(dialogue, e)
            if e["phase"] == "route_job_started" and e["at"] > decision["at"]:
                break
        page.wait_for_timeout(800)
        page.screenshot(path=str(out / (tag + "-replay.png")))
        assert page.get_by_text("サイト操作", exact=False).count()
        assert page.locator('[data-trace-edge="router/parallel"]').count()
        assert page.locator('[data-arch-node="heard"][data-trace-state]').count()
        assert "64%" in page.locator("article").first.inner_text()
        dialogue.add("assistant", "はい")
        router.mark = (len(dialogue.history) - 1, len(dialogue.history[-1]["text"]))
        page.locator('[data-arch-node="heard"]').click()
        page.wait_for_timeout(450)
        ask("そこどうなってんの")
        assert "頼みの拾い上げ" in router.reply.call_args.args[2], router.reply.call_args
        ask("そこの待ち時間を短く直して")
        assert router.to_chat_dan.await_count == 1 and "頼みの拾い上げ" in str(router.to_chat_dan.call_args)
        for e in events:
            if e["at"] <= decision["at"]:
                continue
            while i < len(turns) and turns[i][0] <= e["at"]:
                _, human, words = turns[i]
                dialogue.history.append(dict(role="user" if human else "assistant", text=words))
                i += 1
            replay_log(dialogue, e)
        assert i == len(turns)
        page.screenshot(path=str(out / (tag + "-detail.png")))
        print(page.locator("body").inner_text()[:260], stage.direct.get("kind"), flush=True)
        page.get_by_role("button", name="閉じる", exact=True).first.click()
        page.get_by_role("button", name="1本道と比べる").click()
        page.get_by_text("重複候補", exact=True).wait_for()
        page.screenshot(path=str(out / (tag + "-compare.png")))
        print(tag, "ok")
        b.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        run(sys.argv[1], sys.argv[2], Path(tmp), int(sys.argv[3]) if len(sys.argv) > 3 else 1260)
