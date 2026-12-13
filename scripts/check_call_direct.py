"""The idle screen has one button. In a simulated call, operate the real editor and check saved copies.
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
          const c=document.querySelector('canvas');
          const d=c?.getContext('2d')?.getImageData(0,0,c.width,c.height).data;
          return d && d.some((v,i)=>i%400===0 && v>50)
        }"""


def run(args, tmp):
    from uuid import UUID

    room = str(UUID(args.room))
    project = {"id": "local", "room_id": room, "title": "Done", "metadata": {"role": "command_center"}}
    from datetime import datetime, timedelta

    now = (datetime.now(timezone.utc) - timedelta(seconds=18)).isoformat()
    old_requests = []
    voice_stage.ROOT = tmp
    dialogue = SimpleNamespace(standalone_call=True, routing_until=0, history=[], turns=[], began_iso=now)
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
    if not args.request:
        router._settle = AsyncMock()
    router.route = AsyncMock(return_value=("status", "", "", 1, 0))
    router.judge = True
    router.status_text = lambda: "確認しています"
    from app.services import call_direct, timeline_authors, timeline_revs
    from app.api import production_asset_routes as assets

    router.editor_only = bool(args.editor_case)
    configure(tmp, room, stage, router)
    timeline_authors.UPLOAD_ROOT = tmp

    def route(r):
        req = r.request
        url = urlsplit(req.url)
        path = url.path
        if (
            req.method == "GET"
            and path
            in (
                "/api/v1/video-review/media",
                "/api/v1/production-assets/media",
                "/api/v1/production-assets/filmstrip",
                "/api/v1/production-assets/peaks",
            )
            and url.netloc == urlsplit(args.base).netloc
        ):
            if url.port != 3000:
                return r.continue_(url="http://127.0.0.1:3000" + path + "?" + url.query)
            return r.continue_()
        if req.resource_type == "eventsource":
            return r.fulfill(status=204)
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
            if path == "/api/v1/production-assets":
                data = json.loads((tmp / room / "assets.json").read_text())
            elif path == "/api/v1/production-assets/contents":
                data = td._read_contents_raw(room)
                timeline_revs.stamp_contents(room, data)
            elif path.startswith("/api/v1/production-assets/contents/") and req.method == "PATCH":
                assert assets.ASSET_ROOT == tmp
                data = assets._update_content_locked(
                    path.split("/")[-1],
                    assets.SaveContentRequest(**req.post_data_json),
                    SimpleNamespace(headers=req.headers),
                    room,
                )
            elif path == "/api/v1/production-assets/jobs":
                data = []
            elif path.rstrip("/").endswith("/projects"):
                data = {"projects": [project]}
            elif path.endswith("/projects/local"):
                data = project
            elif path.endswith("/live/session"):
                assert req.post_data_json["standalone_call"]
                data = {"session": {"id": "local"}, "transport": {"sdp": "local"}}
            elif path.endswith("/prompts"):
                data = {"places": [], "prompts": []}
            elif path.endswith("/board-layout"):
                data = {"nodes": {}, "edges": {}, "frames": {}}
            elif path.endswith("/backend/routing"):
                data = {"turns": []}
            elif "/voicelog/work/" in path:
                old_requests.append(path)
            elif "/voicelog/stage/" in path or "/live/backend/stage/" in path:
                if path.endswith("/flow"):
                    from app.services import call_flow
                    body = req.post_data_json
                    data = {"accepted": call_flow.set_open(stage, body["opened"], body["version"])}
                elif path.endswith("/focus"):
                    data = call_direct.focus(stage, req.post_data_json)
                else:
                    time.sleep(0.075)
                    data = stage.state()
                    if not stage.direct and data.get("caption") == "前回の通話":
                        data["session_id"] = "previous"
            r.fulfill(json=data)
        elif url.netloc == urlsplit(args.base).netloc:
            r.continue_()
        else:
            r.abort()

    with sync_playwright() as pw:
        b = pw.chromium.launch(channel="chrome", args=["--mute-audio"])
        viewport = {"width": 1366, "height": 768}
        if args.editor_case:
            viewport = {"width": 1163, "height": 727} if args.editor_case == "resume" else {"width": 1164, "height": 552}
        page = b.new_page(viewport=viewport, service_workers="block")
        page.route("**/*", route)
        page.route_web_socket("**/*", lambda ws: ws.connect_to_server() if "/_next/" in ws.url else None)
        page.on("pageerror", lambda e: print("page error", str(e)[:160]))

        page.add_init_script("if(window === window.top){" + INIT + PEER + "}")
        page.goto(args.base + "/call", wait_until="domcontentloaded")

        def empty():
            page.get_by_role("button", name="ダンに電話する").wait_for()
            page.wait_for_timeout(450)
            assert page.locator("main").inner_text().strip() == "ダンに電話する"
            assert not old_requests

        empty()
        page.reload(wait_until="domcontentloaded")
        empty()
        page.screenshot(path=str(out / (args.tag + "-empty.png")))
        stage._apply("前回の通話", program='root = Text("過去の仕事")')
        page.get_by_role("button", name="ダンに電話する").click()
        page.locator('section[aria-label="通話の資料"]').wait_for()
        page.wait_for_timeout(350)
        assert page.locator("body").inner_text().strip() == "通話を終了"
        page.wait_for_timeout(350)

        def ask(words, css, tag=""):
            if words:
                dialogue.history.append({"role": "user", "text": words})
            stamp = time.monotonic()
            dialogue.heard_at = stamp

            async def answer():
                if args.no_delegation and words == args.request:
                    # Simulate an acknowledgement with no delegation, exercising the call's own watch.
                    dialogue.heard_at = stamp
                    router.spoke["dan_words"] = stamp
                    monitor = asyncio.create_task(router.watch_promises())
                    try:
                        for _ in range(60):
                            await asyncio.sleep(.025)
                            if router.reply.await_count:
                                break
                        assert router.reply.await_count == 1
                    finally:
                        monitor.cancel()
                        await asyncio.gather(monitor, return_exceptions=True)
                    return
                await router.answer("check-" + str(len(dialogue.history)), stamp)

            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                if words:
                    pool.submit(asyncio.run, answer()).result()

            def remaining():
                return max(1, 11500 - int((time.monotonic() - stamp) * 1000))

            try:
                if tag.startswith("video"):
                    page.locator("[data-direct=video]").wait_for(timeout=remaining())
                    editor = page.frame_locator("[data-direct=video] iframe")
                    editor.locator("[data-timeline-ruler]").wait_for(timeout=remaining())
                    editor.locator("[data-clip-id]").first.wait_for(timeout=remaining())
                    frame = page.locator("[data-direct=video] iframe").element_handle().content_frame()
                    frame.wait_for_function(FRAME, timeout=remaining())
                elif css:
                    page.locator(css).first.wait_for(timeout=remaining())
                if stage.direct:
                    while not stage.direct.get("visible") and remaining() > 1:
                        page.wait_for_timeout(60)
                    assert stage.direct.get("visible"), ("not in focus", words, router.reply.await_args)
                print(words, round(time.monotonic() - stamp, 3), flush=True)
            except Timeout:
                page.screenshot(path=str(out / "failure.png"))
                print(words, router.reply.await_args)
                raise
            if tag:
                page.mouse.move(1, 1)
                page.evaluate("document.activeElement.blur()")
                page.screenshot(path=str(out / (args.tag + "-" + tag + ".png")))

        if args.editor_case:
            # A single request in the call must bring up the actual editable work, with a visible
            # preview, ruler and clips. Never ask for another utterance to recover a missed request.
            import place_shot
            import unicodedata
            shots = Path(".data/place_shots/call")
            shots.mkdir(exist_ok=True, parents=True)
            expected = "4" if args.editor_case == "other" else "3"
            if args.editor_case == "resume":
                dialogue.history.clear()
                target = next(c for c in call_direct.videos(room) if "買ったSNS" in c["title"])
                path = call_direct.next_video_path(room)
                path.write_text(json.dumps({"room": room, "content": target["id"]}))
                call_direct.open_next_video(stage)
                assert stage.direct and path.exists()
            elif expected == "3":
                dialogue.history.clear()
                router.mark = (0, 0)
                dialogue.history.extend([
                    {"role": "user", "text": "スヤさんの動画の三本目と四本目、特に先に三本目完成させたい"},
                    {"role": "assistant", "text": "うん"},
                    {"role": "user", "text": "タイムラインに出してほしいですね、あのエディター出してほしい、あの動画の三本目の動画の"},
                    {"role": "user", "text": "あのSNS、買ったSNSを全部公開しますみたいな動画のさ、あの、あれを見たいですね"},
                ])
            try:
                words = {
                    "spoken": "エディター出してくださいまず。早くエディター出して、聞いてる?",
                    "other": "スヤさんの四本目のタイムラインを通話画面に出してほしいです",
                    "resume": "",
                }
                if args.request:
                    router.mark = (len(dialogue.history) - 1, len(dialogue.history[-1]["text"]))
                ask(args.request or words[args.editor_case], None, "video-request")
            finally:
                result = page.evaluate(place_shot.EXPECT_JS,dict(visible=[args.expect_visible], texts=[], noTexts=[]))
                if result[0]["ok"]:
                    # The editor starts at the top and uses the entire height of the call.
                    rect = page.locator(args.expect_visible).bounding_box()
                    result.append(dict(what="editor fills call height", rect=rect,
                        ok=bool(rect and rect["y"] <= 1 and abs(rect["height"] - page.viewport_size["height"]) <= 1)))
                    page.get_by_role("button", name="通話を終了").click(trial=True, timeout=2500)
                print("repro=" + ("NO" if all(r["ok"] for r in result) else "YES"),result,flush=True)
                page.screenshot(path=str(shots / (args.tag+".png")))
                (shots / (args.tag+".json")).write_text(json.dumps(result,ensure_ascii=False))
                if args.tag == "after":
                    place_shot.compare(shots)
            assert all(r["ok"] for r in result), result
            title = page.locator(args.expect_visible).get_attribute("title")
            assert "スヤさん"+expected+"本目" in unicodedata.normalize("NFKC", title), title
            assert stage.direct["visible"] and not stage.direct["playing"]
            if args.editor_case == "resume":
                assert not path.exists() and not router.reply.await_count
            assert not router.route.await_count
            if args.request:
                ask("1番のクリップを選んで", None)
                assert stage.direct["selected"] == stage.direct["rows"][0]["id"]
                clip = page.frame_locator(args.expect_visible).locator("[data-clip-id]").first
                clip.click(timeout=3000)
                page.wait_for_timeout(350)
                assert stage.direct["selected"] == clip.get_attribute("data-clip-id")
            duration = stage.direct["duration"]
            hangup = page.get_by_role("button", name="通話を終了")
            editor = page.frame_locator(args.expect_visible)
            export = editor.get_by_role("button", name="MP4で書き出す")
            export.click(trial=True, timeout=3000)
            button = hangup.bounding_box()
            assert button["x"] >= page.viewport_size["width"] - 60 and button["y"] < 16
            assert export.bounding_box()["x"] + export.bounding_box()["width"] <= button["x"]
            if args.editor_case == "other":
                toggle = page.get_by_role("button", name="会話の流れ")
                assert export.bounding_box()["x"] + export.bounding_box()["width"] <= toggle.bounding_box()["x"]
                frame = page.locator(args.expect_visible).element_handle().content_frame()
                clip = editor.locator("[data-clip-id]").first
                clip.click(timeout=3000)
                page.wait_for_timeout(400)
                assert stage.direct["selected"] == clip.get_attribute("data-clip-id")
                before = (stage.direct["id"], stage.direct["selected"], stage.direct["at"])
                toggle.click()
                page.locator("[data-freeboard]").wait_for(timeout=15000)
                assert not page.locator(args.expect_visible).is_visible()
                toggle.click()
                page.locator(args.expect_visible).wait_for()
                assert frame == page.locator(args.expect_visible).element_handle().content_frame()
                page.wait_for_timeout(500)
                assert stage.direct["visible"]
                assert before == (stage.direct["id"], stage.direct.get("selected"), stage.direct.get("at"))
                editor.get_by_title("ダンと制作を開く").click(timeout=3000)
                editor.get_by_title("ダンと制作を閉じる").click(timeout=3000)
                for width, height in [(687, 492), (390, 844)]:
                    page.set_viewport_size({"width": width, "height": height})
                    menu = editor.locator("[data-phone-menu]")
                    menu.click(trial=True, timeout=5000)
                    assert menu.bounding_box()["x"] + menu.bounding_box()["width"] <= toggle.bounding_box()["x"]
                    toggle.click(trial=True)
                    assert page.locator(args.expect_visible).bounding_box()["height"] == height
                    page.screenshot(path=str(out / f"{args.tag}-{width}.png"))
            hangup.click(timeout=3000)
            empty()
            print("PASS", title, duration)
            b.close()
            return

        ask("まだ送ってないのは誰？", 'tbody tr:has-text("参加者D")', "table")
        page.wait_for_timeout(350)
        assert page.locator("tbody tr").count() == 4
        ask("動画の様子は？", None, "video")
        try:
            exercise(page, ask, tmp, room, stage)
            page.get_by_role("button", name="通話を終了").click()
            empty()
            assert page.locator("[data-direct]").count() == 0
            page.goto(args.base + "/command-center", wait_until="domcontentloaded")
            page.wait_for_timeout(1300)
            assert not old_requests and not page.locator("[data-work-id]").count()
            assert "通話のやること" not in page.locator("body").inner_text()
        except Exception:
            page.screenshot(path=str(out / "failure.png"))
            raise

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
    if getattr(router, "editor_only", False):
        return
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

    def wait():
        page.wait_for_timeout(420)
        assert stage.direct.get("visible")

    def clips():
        seq = td._content_sequence(td._find_content(td._read_contents_raw(room), stage.direct["id"]))
        return [c for t in seq["tracks"] for c in t["clips"]]

    editor = page.frame_locator("[data-direct=video] iframe")
    assert "３本目" in stage.direct["title"]
    frame = page.locator("[data-direct=video] iframe").element_handle().content_frame()
    ask("2秒から再生して", None)
    editor.locator('button[title^="一時停止"]').first.wait_for(timeout=5000)
    page.wait_for_timeout(850)
    assert stage.direct["playing"] and stage.direct["at"] > 2.2, stage.direct["at"]
    ask("一時停止して", None)
    editor.locator('button[title^="再生 (Space)"]').first.wait_for(timeout=5000)
    ask("1番のクリップを選んで", None)
    assert stage.direct["selected"] == stage.direct["rows"][0]["id"]
    before = len(stage.direct["rows"])
    ask("2秒で切って", "text=映像を分割して保存しました")
    assert len(stage.direct["rows"]) == before + 1
    assert any(c["timeline_end"] == 2 for c in clips())
    assert frame == page.locator("[data-direct=video] iframe").element_handle().content_frame()
    target = next((i, r) for i, r in enumerate(stage.direct["rows"], 1) if r["caption"])
    # Click a real timeline clip, then use the spoken reference "there".
    clip = editor.locator('[data-clip-id="' + target[1]["id"] + '"]')
    assert clip.get_attribute("title").startswith(str(target[0]) + "番 ")
    clip.click()
    wait()
    field = editor.locator('textarea[placeholder="テロップ本文"]')
    field.wait_for(timeout=5000)
    assert field.input_value() == target[1]["label"]
    field.fill("手で直した字幕")
    for _ in range(80):
        page.wait_for_timeout(100)
        if stage.direct.get("visible") and stage.direct["rows"][target[0] - 1]["label"] == "手で直した字幕":
            break
    assert next(c for c in clips() if c["id"] == target[1]["id"])["text"] == "手で直した字幕"
    assert stage.direct["selected"] == target[1]["id"]
    ask("そこの字幕を「確認用の字幕」に直して", "text=字幕を保存しました")
    assert field.input_value() == "確認用の字幕"
    assert next(c for c in clips() if c["id"] == target[1]["id"])["text"] == "確認用の字幕"
    page.screenshot(path=str(out / "edited.png"))
    ask("スヤさんの4本目をエディターで開いて", None, "video4")
    assert "４本目" in stage.direct["title"]
    assert not any(c.get("text") == "確認用の字幕" for c in clips())
    ask("1番のクリップを選んで", None)
    assert stage.direct["selected"] == stage.direct["rows"][0]["id"]
    ask("スヤさんの3本目を見せて", None, "video3")
    assert any(r["label"] == "確認用の字幕" for r in stage.direct["rows"])
    ask(str(target[0]) + "番を選んで", None)
    assert field.input_value() == "確認用の字幕"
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
    p.add_argument("--request", help="An isolated display request after the owner identified the work")
    p.add_argument("--no-delegation", action="store_true")
    p.add_argument("--editor-case",choices=("spoken", "other", "resume"))
    p.add_argument("--expect-visible", default="[data-direct=video] iframe")
    with tempfile.TemporaryDirectory() as d:
        run(p.parse_args(), Path(d))
