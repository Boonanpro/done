"""送信案の自動保存中に続きを入力し、表示と保存された文面の一致を確認する。
ローカルのエディターと試験専用アカウントだけを使う。送信リクエストは遮断する。
"""
import argparse
import asyncio
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv
from playwright.sync_api import expect, sync_playwright

import place_shot
from follow_github import live_root

ROOT = Path(__file__).resolve().parents[1]
USER = place_shot.TEST_USER["id"]


def fixture(base, channel):
    from app.services.chat_service import ChatService
    from app.services.editor_rooms import ensure_room
    from app.services.outbound_message_service import OutboundMessageService

    room = asyncio.run(ChatService().create_room(USER, "送信案の入力確認", []))["id"]
    with sync_playwright() as pw:
        api = pw.request.new_context(base_url=base, extra_http_headers={
            "Authorization": "Bearer " + place_shot.token()})
        result = api.post("/api/v1/production-assets/contents", data={
            "room_id": room, "title": "下書きの確認", "format": "16:9", "asset_ids": [],
            "timeline": {"sequence": {"format": "16:9", "frame_rate": 30, "duration": 0, "tracks": []}},
        })
        assert result.ok, result.status
        content = result.json()["id"]
    editor = asyncio.run(ensure_room(USER, room, content))
    service = OutboundMessageService()
    draft = service.create_draft(user_id=USER, room_id=editor["room_id"], channel=channel,
                                 to="never-send@example.invalid", to_name="確認用", body="ありがとうございます。",
                                 subject="日程" if channel == "email" else None, show_card=True)
    assert draft["status"] == "pending"
    path = f"/production-workspace?room_id={room}&content_id={content}"
    return service, draft["id"], path

def wait_until(page, condition):
    for _ in range(200):
        if condition():
            return
        page.wait_for_timeout(50)
    raise AssertionError("下書きの応答を確認できません")


def check(base, case, out):
    channel = "email" if case == "email" else "line"
    service, proposal, path = fixture(base, channel)
    held, statuses, attempts = [], [], []

    def save(route):
        response = route.fetch()
        statuses.append(response.status)
        if len(statuses) == 1:
            held.append((route, response))
        else:
            route.fulfill(response=response)

    def block_send(route):
        # Never forward the button press. Check which saved revision the UI would use.
        url = urlparse(route.request.url)
        attempts.append((url.path, parse_qs(url.query).get("expected_revision")))
        route.abort()

    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--mute-audio"])
        ctx = browser.new_context(service_workers="block", viewport={"width": 1440, "height": 900})
        ctx.route("**/proposals/*/send*", block_send)
        ctx.route(f"**/proposals/{proposal}/draft", save)
        token = place_shot.token()
        ctx.add_cookies([dict(name="done_access_token", value=token, url=base)])
        auth = json.dumps(dict(state=dict(user=place_shot.TEST_USER, token=token, isAuthenticated=True), version=0))
        ctx.add_init_script(f'localStorage.setItem("done-token",{json.dumps(token)});'
                            f'localStorage.setItem("done-auth",{json.dumps(auth)})')
        page = ctx.new_page()
        page.goto(base + path, wait_until="domcontentloaded", timeout=90000)
        field = page.locator("textarea").filter(has_text="ありがとうございます。")
        expect(field).to_be_editable(timeout=30000)
        first = "ありがとうございます。\n来週は"
        final = first + "水曜日に伺います。"
        subject = page.get_by_placeholder("件名", exact=True)
        if channel == "email":
            subject.fill("  訪問の件  ")
        field.fill(first)
        wait_until(page, lambda: held)
        assert statuses == [200], statuses
        field.fill(final)
        if channel == "email":
            subject.fill("訪問日のご連絡")
            # The next debounce fires before the first response reaches the browser.
            page.wait_for_timeout(1000)
            assert len(statuses) == 1, statuses
        if case == "conflict":
            service.update_draft(proposal, USER, body="別の端末での編集")
        route, response = held.pop()
        route.fulfill(response=response)
        if case == "flush":
            page.get_by_role("button", name="送信", exact=True).click(timeout=3000)
            wait_until(page, lambda: attempts or 400 in statuses)
        else:
            wait_until(page, lambda: len(statuses) >= 2)
        page.wait_for_timeout(350)
        saved = service.get(proposal, USER)
        result = dict(case=case, statuses=statuses, visible=field.input_value(), saved=saved["content"],
                      pending=saved["status"] == "pending", blocked=len(attempts))
        print(json.dumps(result, ensure_ascii=False))
        (out / "result.json").write_text(json.dumps(result, ensure_ascii=False))
        page.screenshot(path=str(out / "editor.png"))
        assert result["pending"] and result["visible"] == final
        if case == "conflict":
            assert not attempts and statuses == [200, 400] and saved["content"] == "別の端末での編集"
            expect(page.get_by_text("未保存", exact=True)).to_be_visible()
            return
        assert statuses == [200, 200] and saved["content"] == final
        if case == "flush":
            assert attempts == [(f"/api/v1/chat/proposals/{proposal}/send", [saved["updated_at"]])]
        else:
            assert not attempts
            expect(page.get_by_text("保存済み", exact=True)).to_be_visible()
        page.reload(wait_until="domcontentloaded")
        expect(field).to_have_value(final, timeout=20000)
        if channel == "email":
            expect(subject).to_have_value("訪問日のご連絡")
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:3002")
    args = parser.parse_args()
    if urlparse(args.base).hostname not in ("127.0.0.1", "localhost"):
        parser.error("ローカルの確認用画面を指定してください")
    load_dotenv(live_root() / ".env")
    for scenario in ("line", "email", "flush", "conflict"):
        check(args.base, scenario, ROOT / ".data" / "outbound-autosave" / str(urlparse(args.base).port) / scenario)
