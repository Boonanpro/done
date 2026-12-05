"""An edited manual-channel card goes to its room once, and remains sending until delivery."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent.v2.tools import _execute_compose_message
from app.api import chat_routes
from app.services import outbound_message_service as outbound, room_receiver, work_continuity as work
from tests.test_chat_shapes_answer_to import FakeDB


@pytest.fixture
def card(tmp_path, monkeypatch):
    owner, room, pid = "owner", "flight-room", "card-1"
    row = dict(id=pid, type="outbound", user_id=owner, source_room_id=room, status="pending",
               content="古い時刻", title="旅程", created_at="2026-12-05T00:00:00Z", updated_at="first",
               action_data={"channel": "line", "to": "テスト宛先"})
    db = FakeDB({"dan_proposals": [row], "chat_room_members": [{"room_id": room, "user_id": owner}]})
    svc = outbound.OutboundMessageService(db)
    events = []
    monkeypatch.setattr(svc, "_post_room_message", lambda room_id, text: events.append((room_id, text)))
    monkeypatch.setattr(outbound, "OutboundMessageService", lambda: svc)
    monkeypatch.setattr("app.services.owner.resolve_owner_user_id", lambda: owner)
    monkeypatch.setattr(work, "DB", tmp_path / "queue.sqlite")
    monkeypatch.setenv("DAN_PROMPTS_DIR", str(tmp_path / "prompts"))
    monkeypatch.setattr(room_receiver, "lane", AsyncMock(return_value="turn"))
    monkeypatch.setattr("app.services.restart_signal.draining", lambda: False)
    monkeypatch.setattr("app.services.followup_poller._resolve_project_id", lambda room_id: None)
    app = FastAPI()
    for suffix, handler, method in [("draft", chat_routes.update_outbound_draft, "PATCH"),
                                    ("send", chat_routes.send_outbound_draft, "POST")]:
        app.add_api_route("/proposals/{proposal_id}/" + suffix, handler, methods=[method])
    async def get(pid, user):
        return svc.get(pid, user)
    app.dependency_overrides[chat_routes.get_chat_service] = lambda: SimpleNamespace(get_proposal=get)
    app.dependency_overrides[chat_routes.get_current_user] = lambda: SimpleNamespace(user_id=owner)
    with TestClient(app) as client:
        yield SimpleNamespace(svc=svc, client=client, pid=pid, room=room, owner=owner, events=events, db=db)


@pytest.mark.parametrize("channel", ["line", "web_form"])
@pytest.mark.asyncio
async def test_edited_card_runs_in_origin_room_and_is_recorded_after_delivery(card, channel, monkeypatch):
    c = card
    c.db.tables["dan_proposals"][0]["action_data"]["channel"] = channel
    path = f"/proposals/{c.pid}"
    edited = "帰りは18:45です。\n20:35に着きます。"
    rev = c.client.patch(path + "/draft", json={"body": edited}).json()["updated_at"]
    assert c.client.post(path + "/send", params={"expected_revision": "first"}).status_code == 400
    for _ in range(2):  # A second tap or a lost response cannot issue another delivery.
        response = c.client.post(path + "/send", params={"expected_revision": rev})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "sending" and not c.events
    assert c.client.patch(path + "/draft", json={"body": "別の本文"}).status_code == 400
    job, = work.room_work(c.room)
    delivered = []

    async def receiving_turn(*, room_id, user_id, content, **kwargs):
        assert room_id == c.room and user_id == c.owner
        assert "Galaxy S24" in content and c.pid in content
        args = {"action": "list", "proposal_id": c.pid}
        assert (await _execute_compose_message(args, "別の部屋", user_id))["count"] == 0
        draft, = (await _execute_compose_message(args, room_id, user_id))["drafts"]
        assert draft["status"] == "sending" and draft["card_request"] == job["id"]
        delivered.append((draft["channel"], draft["to"], draft["body"]))
        action = {"action": "mark_sent", "proposal_id": c.pid, "card_request": job["id"]}
        assert not (await _execute_compose_message(action, "別の部屋", user_id))["success"]
        assert not (await _execute_compose_message(dict(action, card_request="old"), room_id, user_id))["success"]
        result = await _execute_compose_message(action, room_id, user_id)
        assert result["sent"]["status"] == "sent"
        work.checkpoint(job["id"], room_id, token=work.get(job["id"])["token"],
                        status="done", evidence="送信内容を確認")
        yield {"type": "result", "text": "送信済み"}

    monkeypatch.setattr("app.agent.cli_runner.process_message_cli", receiving_turn)
    await work.dispatch()
    await asyncio.gather(*list(work._tasks.values()))
    await work.dispatch()
    assert delivered == [(channel, "テスト宛先", edited)]
    assert len(c.events) == 1 and c.events[0][0] == c.room and edited in c.events[0][1]
    assert c.svc.get(c.pid)["action_data"]["sent_by"] == "dan"
    assert work.get(job["id"])["status"] == "done"
    assert c.client.post(path + "/send").status_code == 400


def test_no_owner_or_room_authority_and_queue_failure_leave_no_send(card, monkeypatch):
    c = card
    path = f"/proposals/{c.pid}/send"
    monkeypatch.setattr("app.services.owner.resolve_owner_user_id", lambda: "different")
    assert c.client.post(path).status_code == 400
    monkeypatch.setattr("app.services.owner.resolve_owner_user_id", lambda: c.owner)
    members = c.db.tables["chat_room_members"].pop()
    assert c.client.post(path).status_code == 400
    c.db.tables["chat_room_members"].append(members)
    def fail(**kwargs):
        raise OSError("queue unavailable")
    monkeypatch.setattr(work, "enqueue", fail)
    assert c.client.post(path).status_code == 500
    assert c.svc.get(c.pid)["status"] == "pending" and work.room_work(c.room) == [] and not c.events
