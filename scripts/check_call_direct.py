"""Simulated voice peer. Read-only access to the source sheet and media. Compare the visible result at the same deadline.
Run from worktree: python scripts/check_call_direct.py BASE before|after --room ID
Only read owner data in memory. Edits target isolated copies in a temporary directory.
"""

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

from check_call_plain import INIT, PEER
from playwright.sync_api import TimeoutError as Timeout
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from datetime import timezone

from dotenv import load_dotenv

from app.services import timeline_draft as td
from app.services import voice_router, voice_stage

load_dotenv(Path.home() / "done/.env")
out = Path(".tmp/direct")
out.mkdir(exist_ok=True, parents=True)

FRAME = """() => {
          const c=document.querySelector('section[aria-label=通話の資料] canvas');
          const d=c?.getContext('2d')?.getImageData(0,0,c.width,c.height).data;
          return d && d.some((v,i)=>i%400===0 && v>50)
        }"""


def run(args, tmp):
    from uuid import UUID

    room = str(UUID(args.room))
    project = {"id": "local", "room_id": room, "title": "Done", "metadata": {"role": "command_center"}}
    from datetime import datetime, timedelta

    now = (datetime.now(timezone.utc) - timedelta(seconds=18)).isoformat()
    job = {
        "id": "video",
        "title": "スヤさんの動画",
        "words": "２台のカメラを切り替えて、冒頭にダイジェストを入れて",
        "status": "作業中",
        "created": now,
        "updated": now,
        "note": "３本目を書き出しています",
        "media": [],
        "result": "",
        "cards": [],
    }
    tasks = [
        dict(
            job,
            id="sheet",
            title="面談日時の一覧",
            words="まだ送ってないのは誰？",
            note="面談日時が決まった人を確認しています",
            created=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        ),
        job,
    ]
    voice_stage.ROOT = tmp
    dialogue = SimpleNamespace(work_board=True, routing_until=0, history=[], turns=[], began_iso=now)
    stage = voice_stage.Stage(room, "local", dialogue, lambda *a, **kw: None, user_id="local")
    router = voice_router.Router(
        "local",
        "local",
        room,
        dialogue,
        None,
        lambda *a, **kw: print(a, kw) if a and a[0] in ("route_failed", "direct_error") else None,
        {},
        stage=stage,
        observe_only=True,
    )
    dialogue.history.extend(
        [
            {"role": "user", "text": "スヤさんの3本目を編集して"},
            {"role": "user", "text": "中村さんの面談の話"},
        ]
    )
    router.mark = (1, len(dialogue.history[-1]["text"]))
    router.reply = AsyncMock()
    router._settle = AsyncMock()
    router.route = AsyncMock(return_value=("status", "", "", 1, 0))
    router.judge = True
    router.status_text = lambda: "確認しています"
    if args.tag != "before":
        from app.services import call_direct

        configure(tmp, room, stage, router)

    def route(r):
        req = r.request
        url = urlsplit(req.url)
        path = url.path
        if path == "/api/v1/production-assets/media" and url.netloc == urlsplit(args.base).netloc:
            return r.continue_()
        if path.startswith("/api/") or req.method != "GET":
            data = {
                "accepted": True,
                "jobs": [],
                "user": {"id": "local"},
                "messages": [],
                "events": [],
                "models": [],
                "options": [],
                "artifacts": [],
            }
            if path.rstrip("/").endswith("/projects"):
                data = {"projects": [project]}
            elif path.endswith("/projects/local"):
                data = project
            elif path.endswith("/live/session"):
                data = {"session": {"id": "local"}, "transport": {"sdp": "local"}}
            elif "/voicelog/work/" in path:
                data = {"items": tasks, "session": "local"}
            elif "/voicelog/stage/" in path:
                if path.endswith("/focus") and args.tag != "before":
                    data = call_direct.focus(stage, req.post_data_json)
                else:
                    time.sleep(0.075)
                    data = stage.state()
            r.fulfill(json=data)
        elif url.netloc == urlsplit(args.base).netloc:
            r.continue_()
        else:
            r.abort()

    with sync_playwright() as pw:
        b = pw.chromium.launch(channel="chrome", args=["--mute-audio"])
        page = b.new_page(viewport={"width": 1366, "height": 768}, service_workers="block")
        page.route("**/*", route)
        page.route_web_socket("**/*", lambda ws: ws.connect_to_server() if "/_next/" in ws.url else None)
        page.on("pageerror", lambda e: print("page error", str(e)[:160]))
        page.add_init_script(INIT + PEER)
        page.goto(args.base + "/call", wait_until="domcontentloaded")
        page.get_by_role("button", name="ダンに電話する").click()
        page.locator("[data-work-id=sheet]").wait_for()
        page.wait_for_timeout(350)
        errors = []

        def ask(words, css, tag=""):
            dialogue.history.append({"role": "user", "text": words})
            stamp = time.monotonic()

            async def answer():
                await router.answer("check-" + str(len(dialogue.history)), stamp)

            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                pool.submit(asyncio.run, answer()).result()
            try:
                page.locator(css).first.wait_for(
                    timeout=max(1, 3000 - int((time.monotonic() - stamp) * 1000))
                )
                if tag == "video":
                    page.wait_for_function(
                        FRAME, timeout=max(1, 3000 - int((time.monotonic() - stamp) * 1000))
                    )
                print(words, round(time.monotonic() - stamp, 3))
            except Timeout:
                print(words, "missing at 3s", router.reply.await_args)
                errors.append(words)
                if args.tag != "before":
                    raise
            if tag:
                page.mouse.move(1, 1)
                page.evaluate("document.activeElement.blur()")
                page.screenshot(path=str(out / (args.tag + "-" + tag + ".png")))

        ask("まだ送ってないのは誰？", 'tbody tr:has-text("参加者D")', "table")
        page.wait_for_timeout(350)
        if args.tag == "before":
            page.locator("[data-work-id=video]").click()
        if args.tag != "before":
            assert page.locator("tbody tr").count() == 4
        ask("動画の様子は？", "section[aria-label=通話の資料] canvas", "video")
        assert not errors, errors
        exercise(page, ask, tmp, room, stage)
        assert not errors, errors
        b.close()


def configure(tmp, room, stage, router):
    import csv

    from app.api import production_asset_routes as assets
    from app.services import call_tables as tables

    stage.direct_allowed = True
    td.UPLOAD_ROOT = assets.ASSET_ROOT = tmp
    base = Path.home() / "done/uploads/production-assets" / room
    (tmp / room).mkdir()
    for file in ("contents.json", "assets.json"):
        shutil.copyfile(base / file, tmp / room / file)
    sources = tables.sources()
    meeting, buy = sources
    # Use the four send records, before delivery. Keep no names, links or live credentials.
    rows = tables.read(meeting)
    names = ["参加者A", "参加者B", "参加者C", "参加者D"]
    sample = [rows[0]]
    for r in rows[1:]:
        if len(r) > 10 and r[10].startswith(("12/12 11:34", "12/12 11:35")):
            sample.append(
                [r[0], names.pop(0), r[2], "", "", "", "", r[7], "リンクあり" if r[8] else "", "", "", ""]
            )
    assert len(sample) == 5
    sample.extend(
        [
            ["95", "連絡済み", "受付", "", "", "", "", "12/12 16:30", "", "", "12/12 01:08"],
            ["96", "未確定", "受付"],
        ]
    )
    with (tmp / "sample.csv").open("w") as f:
        csv.writer(f).writerows(sample)
    shutil.copyfile(tables.path(buy["csv"]), tmp / "buy.csv")
    buy["csv"] = "buy.csv"
    meeting.pop("sheet")
    meeting["csv"] = "sample.csv"
    tables.ROOT = tmp
    tables.CONFIG = tmp / "config.json"
    tables.CONFIG.write_text(json.dumps(sources))


def exercise(page, ask, tmp, room, stage):
    from app.services import call_tables as tables

    def has_frame():
        page.wait_for_function(FRAME, timeout=12000)

    has_frame()
    page.screenshot(path=str(out / "after-video.png"))

    def wait():
        page.wait_for_timeout(420)
        assert stage.direct.get("visible")

    wait()
    ask("2秒から再生して", '[aria-label="一時停止"]')
    page.wait_for_function("Number(document.querySelector('[aria-label=再生位置]').value)>2.2")
    ask("一時停止して", '[aria-label="再生"]')
    wait()
    ask("1番のクリップを選んで", "[data-direct=video] [aria-pressed=true]")
    wait()
    assert stage.direct["selected"] == stage.direct["rows"][0]["id"]
    before = len(stage.direct["rows"])
    ask("2秒で切って", "text=映像を分割して保存しました")
    wait()
    assert len(stage.direct["rows"]) == before + 1
    target = next((i, r) for i, r in enumerate(stage.direct["rows"], 1) if r["caption"])
    ask(str(target[0]) + "番を選んで", "[data-direct=video] [aria-pressed=true]")
    wait()
    ask("そこの字幕を「確認用の字幕」に直して", "text=字幕を保存しました")
    wait()

    def clips():
        seq = td._content_sequence(td._find_content(td._read_contents_raw(room), stage.direct["id"]))
        return [c for t in seq["tracks"] for c in t["clips"]]

    assert next(c for c in clips() if c["id"] == target[1]["id"])["text"] == "確認用の字幕"
    assert any(c["timeline_end"] == 2 for c in clips())
    ask("スヤさんの4本目を見せて", '[data-direct=video] h2:has-text("４本目")')
    wait()
    has_frame()
    ask("購入一覧を見せて", "[data-direct=table] tbody tr:nth-child(15)")
    wait()
    ask("金額が高い順に並べて", "text=金額高い順")
    wait()
    assert "5,200,000" in page.locator("tbody tr").first.inner_text()
    page.locator("tbody tr").nth(1).click()
    wait()
    key = stage.direct["selected"]
    assert key
    ask("そこの備考を「確認中」に変えて", "text=備考を保存しました")
    assert tables.read(tables.sources()[1])[int(key) - 1][-1] == "確認中"
    wait()
    ask("格闘技で絞って", "[data-direct=table] tbody tr:nth-child(2)")
    assert len(stage.direct["rows"]) == 2
    ask("面談で未送信の人を見せて", "[data-direct=table] tbody tr:nth-child(4)")
    wait()
    assert page.locator("tbody tr").count() == 4
    ask("1番の日時を12月21日11時に変えて", "text=この内容で保存して")
    wait()
    assert tables.read(tables.sources()[0])[1][7] != "12/21 11:00"
    ask("この内容で保存して", "text=確定日時を保存しました")
    assert tables.read(tables.sources()[0])[1][7] == "12/21 11:00"
    print(
        "PASS: frames, playback, choice, split, caption, second work, sort/filter, selected row, review, readback"
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("base")
    p.add_argument("tag")
    p.add_argument("--room", required=True)
    with tempfile.TemporaryDirectory() as d:
        run(p.parse_args(), Path(d))
