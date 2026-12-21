"""One request, one editable timeline. No live connection, browser, worker or owner data."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import call_direct, voice_live, voice_router, voice_sideband, voice_stage


@pytest.fixture
def call(tmp_path, monkeypatch):
    monkeypatch.setattr(voice_stage, "ROOT", tmp_path)
    monkeypatch.setattr(voice_stage, "_stages", {})
    monkeypatch.setenv("DAN_VOICE_ROUTER", "1")
    monkeypatch.setenv("DAN_VOICE_PLAIN", "1")
    monkeypatch.delenv("DAN_VOICE_BACKGROUND", raising=False)

    def content(n):
        clip = dict(id="shot", timeline_start=0, timeline_end=6, asset_id="real")
        return dict(id=str(n), title=f"撮影さん{n}本目｜朝の風景",
                    timeline={"sequence": {"duration": 6, "tracks": [{"type": "video", "clips": [clip]}]}})

    monkeypatch.setattr(call_direct.td, "_read_contents_raw", lambda room: [content(n) for n in (3, 4, 13)])
    d = voice_sideband.Dialogue()
    d.standalone_call = True
    d.session_id = "live"
    d.add("user", "撮影さんの三本目と四本目、先に三本目を仕上げたい")
    d.add("assistant", "四本目もあるね")
    stage = voice_stage.Stage("room", d.session_id, d, lambda *a, **k: None, user_id="owner")
    stage.direct_allowed = True
    router = voice_router.Router("live", "owner", "room", d, AsyncMock(), stage.record, {},
                                 stage=stage, observe_only=True)
    router.mark = (1, len(d.history[-1]["text"]))
    router.reply = AsyncMock()
    router.running = lambda: [{"kind": "job", "label": "編集", "id": "id"}]
    return router


def test_editor_capability_only_on_the_standalone_call(call):
    config = voice_live.session_config(standalone_call=True)
    assert "タイムライン" in config["instructions"]
    assert "show_editor_on_stage" in config["_backend"]["instructions"]
    tools = config["_backend"]["tools"]
    assert [t["name"] for t in tools].count("show_editor_on_stage") == 1
    assert not any(t["name"] == "show_editor_on_stage" for t in voice_live.session_config()["_backend"]["tools"])
    assert "editor" not in voice_router.route_options(None)


@pytest.mark.asyncio
async def test_semantic_display_request_before_a_running_job_change(call):
    # No editor keyword or fixed ending. The spoken intent classifier is simulated.
    phrase = "さっきのやつ、手元でカット位置がいじれる状態で確認したいな"
    assert not call_direct.editor_request(phrase)
    call.dialogue.add("user", phrase)
    call.dialogue.heard_at = time.monotonic() - 1
    def choice(key):
        return {"choice": key, "probabilities": {key: .98}}
    async def choose(state, questions, **kwargs):
        assert "タイムライン" in questions["route"]["criteria"]["editor"]
        return {"available": True, "answers": {"route": choice("editor"), "work_0": choice("change")}}
    call.judge = SimpleNamespace(choose=choose)
    await call.answer("id", time.monotonic())
    assert call.stage.direct["id"] == "3"
    assert not call.stage.image and not call.stage.frame
    assert "開いています" in call.reply.await_args.args[2]


@pytest.mark.asyncio
async def test_no_delegation_and_no_second_request(call):
    d = call.dialogue
    for fragment in ("画面を、", "エディターを。", "早く出せや"):
        d.add("user", fragment)
    d.heard_at -= 2
    assert call.settled() == "heard"
    call.heard_handed = d.heard_at
    call.hand("heard")
    await asyncio.gather(*call.tasks)
    assert call.stage.direct["id"] == "3" and not call.settled()
    assert call.stage.version == 1


@pytest.mark.asyncio
async def test_real_function_dispatch_focus_and_scope(call):
    d, stage = call.dialogue, call.stage
    d.add("user", "じゃあ次の方を手元でいじりたい")
    async def open_work():
        response = await voice_sideband.execute_call(
            {"name": "show_editor_on_stage", "call_id": "c", "arguments": json.dumps({"work": "撮影さんの四本目"})},
            "owner", "room", d, stage.record, "turn")
        return json.loads(response["output"])
    result = await open_work()
    assert result["requested"] and not result["displayed"]
    v = stage.direct
    assert v["id"] == "4"
    assert call_direct.focus(stage, dict(session_id="live", rev=v["rev"], index=1, visible=True,
                                        content_id="4", editor_rev=v["editor_rev"]))["accepted"]
    assert (await open_work())["displayed"] and stage.direct is v
    d.session_id = "past"
    assert not (await open_work())["displayed"]
    assert not (await call_direct.show_editor(stage, "other", "live"))["displayed"]
    assert stage.direct is v


@pytest.mark.asyncio
async def test_wrong_tool_never_opens_pc_chat_or_screenshot(call, monkeypatch):
    from app.services import voice_responses
    def unexpected(*a, **kw):
        pytest.fail("Attempted to use the server desktop, chat or browser")
    monkeypatch.setattr("app.services.voice_tools.host", unexpected)
    monkeypatch.setattr("app.services.room_files.show", unexpected)
    monkeypatch.setattr("app.services.voice_parts.open_target", unexpected)
    monkeypatch.setattr("app.services.command_center.execute", unexpected)
    url = "https://dan.paina.info/production-workspace?room_id=room&content_id=3"
    stage = call.stage
    call.dialogue.add("user", "タイムラインごと見せろ")
    for name, args in (("open_on_pc", {"target": url}), ("show_page_on_stage", {"url": url}),
                       ("show_in_chat", {"files": ["render.mp4"]}), ("start_work", {"task": "編集画面を開いて"}),
                       ("show_external_screen", {"source": "browser"})):
        result = await voice_responses.run_function(name, args, "owner", "room", call.dialogue)
        assert result["requested"] and stage.direct["id"] == "3"
    assert (await stage.show_page(url))["requested"]
    assert not (await stage.show_page(url.replace("=room", "=other")))["shown"]
    assert not stage.image and not stage.frame


@pytest.mark.parametrize("words", ["出さないで", "画像エディター出して", "Xのタイムラインを見せて",
                                   "エディター出していい？", "タイムラインごと見せろって字幕に変えて"])
def test_non_display_requests(words):
    assert not call_direct.editor_request(words)
