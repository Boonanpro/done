import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from app.services import (
    call_flow,
    call_direct,
    voice_live,
    voice_router,
    voice_sideband,
    voice_stage,
    prompt_store,
)


@pytest.fixture
def call(tmp_path, monkeypatch):
    monkeypatch.setenv("DAN_PROMPTS_DIR", str(tmp_path / "prompts"))
    monkeypatch.setenv("DAN_VOICE_ROUTER", "1")
    monkeypatch.setenv("DAN_VOICE_PLAIN", "1")
    monkeypatch.setattr(voice_stage, "ROOT", tmp_path)
    monkeypatch.setattr(voice_stage, "_stages", {})
    monkeypatch.setattr("app.services.voice_editor.call_editor", lambda r: None)
    monkeypatch.setattr("app.services.command_job_state.list_owned", lambda *a: [])
    d = voice_sideband.Dialogue()
    d.standalone_call = True
    d.session_id = "s"
    stage = voice_stage.Stage("r", "s", d, lambda *a, **k: None, user_id="u")
    stage.direct_allowed = True
    router = voice_router.Router(
        "s", "u", "r", d, AsyncMock(), stage.record, {}, stage=stage, observe_only=True
    )
    router.reply = AsyncMock()
    router._settle = AsyncMock()
    return router


def test_instructions_only_for_call_page(call):
    general = voice_live.session_config(room_id="r", user_id="u", standalone_call=True)
    normal = voice_live.session_config(room_id="r", user_id="u")
    flow = prompt_store.sections("call/flow")
    assert flow["speech"] in general["instructions"] and flow["speech"] not in normal["instructions"]
    assert any(t["name"] == "call_flow" for t in general["_backend"]["tools"])
    assert "flow" in voice_router.route_options(call.dialogue)
    assert "revise" not in voice_router.route_options(call.dialogue)


@pytest.mark.asyncio
async def test_semantic_map_and_selected_branch_handoff(call, monkeypatch):
    executed = AsyncMock(return_value={"accepted": True, "receipt": {"id": "preview"}})
    monkeypatch.setattr("app.services.command_center.execute", executed)

    def response(key, p):
        return dict(
            available=True, answers={"route": dict(choice=key, probabilities={key: p})}, elapsed_ms=95
        )

    call.judge = AsyncMock()
    call.judge.choose.side_effect = [
        response("flow", 0.97),
        response("explain", 0.7),
        response("revise", 0.78),
    ]

    async def say(words):
        call.dialogue.add("user", words)
        await call.answer("test", time.monotonic())
        spoken = call.reply.call_args.args[2]
        call.dialogue.add("assistant", spoken)
        return spoken

    await say("今話していることがどこに渡っているか、図で確認したい")
    view = call.stage.direct
    assert view["kind"] == "flow"
    assert not call_flow.show(call.stage, "u", "other")["displayed"]
    assert not call_flow.show(call.stage, "other", "s")["displayed"]
    request = dict(
        index=1,
        session_id="s",
        rev=view["rev"],
        selected="router",
        flow_turn=0,
        prompt="call/router-threshold",
    )
    assert call_direct.focus(call.stage, request)["accepted"]
    assert not call_direct.focus(call.stage, {**request, "selected": "heard"})["accepted"]
    answer = await say("こいつは何を基準に行き先を決めたの")
    assert "97%" in answer and "60%" in answer
    assert not executed.called
    await say("この箱で使ってる判断基準を変更してくれ")
    assert executed.await_count == 1
    body = executed.call_args.args[0]
    assert body["action"] == "work" and "97%" in body["task"] and "変更してくれ" in body["task"]
    assert "revise" in call.judge.choose.call_args.args[1]["route"]["criteria"]
    assert not call_flow.context(None)
    view["seen"] -= 10
    assert not call_flow.context(call.stage)


@pytest.mark.asyncio
async def test_immediate_display_without_delegation(call):
    call.dialogue.add("user", "指示文出して")
    call.dialogue.heard_at -= 1
    watcher = asyncio.create_task(call.watch_heard())
    try:
        await asyncio.sleep(0.9)
        assert call.stage.direct["kind"] == "flow" and call.reply.await_count == 1
        assert [e["node"] for e in call.dialogue.routing_events] == ["heard", "shortcut", "stage"]
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


def test_no_implicit_revision_or_wrong_tab():
    for text in [
        "そこの動きを変えたらどうなる？",
        "ここは直さないで",
        "表示しなくていい",
        "指示文の地図を開ける？",
    ]:
        assert call_flow.command(text, True) != "revise"
    assert call_flow.command("そこどうなってんの", False) == ""
    assert call_flow.command("今の流れ見せて", False) == "flow"


def test_map_covers_every_emitted_node():
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[1] / "frontend/src/components/prompts/architecture.ts"
    ).read_text()
    for node in call_flow.NODES:
        assert f"id: '{node}'" in src
    for source in ["heard", "promise"]:   # promise: records from before 12/18, when Dan's own promise started work
        assert call_flow.history_event(dict(phase="promise_unrouted", why=source))[0] == "heard"
    assert call_flow.history_event(dict(phase="heard_handed", why="heard"))[0] == "heard"


def test_map_button_follows_session_and_does_not_restore_over_new_work(call, monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import voicelog_routes

    app = FastAPI()
    app.include_router(voicelog_routes.router)
    client = TestClient(app)
    stage = call.stage
    user = SimpleNamespace(user_id="u")
    monkeypatch.setattr(voicelog_routes, "_get_user", lambda _: user)
    path = "/voicelog/live/backend/stage/r/flow"
    stage._apply("元の資料", frame="/preview/example")
    body = {"session_id": "s", "version": stage.version, "opened": True}
    assert client.post(path, json={**body, "session_id": "old"}).status_code == 403
    user.user_id = "other"
    assert client.post(path, json=body).status_code == 403
    user.user_id = "u"
    assert not call_flow.opened(stage)
    assert client.post(path, json=body).json()["accepted"]
    assert call_flow.opened(stage) and stage.dialogue.flow_open
    assert stage.direct["underlay"] is None
    assert stage.frame == "/preview/example"
    assert not client.post(path, json=body).json()["accepted"]
    close = {**body, "version": stage.version, "opened": False}
    assert client.post(path, json=close).json()["accepted"]
    assert not stage.dialogue.flow_open and stage.frame == "/preview/example"
    call_flow.show(stage, "u", "s")
    close["version"] = stage.version
    stage._apply("新しい資料", frame="/preview/new")
    assert not client.post(path, json=close).json()["accepted"]
    assert stage.frame == "/preview/new" and not stage.dialogue.flow_open
