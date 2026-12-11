import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

from app.agent import cli_runner as cli
from app.agent import streaming_session
from app.services import followup_poller as poller
from app.services import followups, room_receiver, work_continuity

ERROR = "Failed to authenticate: OAuth session expired and could not be refreshed"


def test_recurring_watch_retries_without_publishing_auth_text(monkeypatch):
    from unittest.mock import MagicMock

    saved, events, scheduled = [], [], []
    session = MagicMock()
    session.is_turn_active.return_value = False
    session.take_followup_anchor.return_value = None
    session.last_turn_hung = False
    session._interrupt_sent = False
    session._user_cancelled = False
    session._pending.empty.return_value = True

    responses = iter([True, False])

    def run_turn(content, sink, **kwargs):
        if not next(responses):
            result = {"type": "result", "is_error": False, "result": "面談フォームを確認しました。"}
            sink(result)
            return result
        sink({"type": "assistant", "error": "authentication_failed", "message": {
            "content": [{"type": "text", "text": ERROR}]}})
        result = {"type": "result", "is_error": True, "result": ERROR}
        sink(result)
        return result

    session.run_turn.side_effect = run_turn
    monkeypatch.setattr(streaming_session, "get_or_create_session", lambda *a, **k: session)
    monkeypatch.setattr(cli, "_resolve_claude_cli", lambda: ("claude", None))
    monkeypatch.setattr(cli, "_resolve_cli_model", lambda room: "opus")
    monkeypatch.setattr(cli, "_resolve_cli_advisor", lambda *args: None)
    monkeypatch.setattr(cli, "_dan_compact_launch", lambda *args, **kwargs: ([], {}))
    monkeypatch.setattr(cli, "_build_reseed_context", lambda *args, **kwargs: "")
    monkeypatch.setattr(cli, "_save_ai_message_sync", lambda *a, **k: saved.append(a))
    monkeypatch.setattr(cli, "_update_run_sync", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_notify_achievement_poller", lambda: None)
    monkeypatch.setattr(cli, "_load_session", lambda *a: None)
    monkeypatch.setattr(cli.turn_flow, "record_time", lambda *a, **k: None)
    monkeypatch.setattr(room_receiver, "wait_turn", AsyncMock(return_value="turn"))
    monkeypatch.setattr(poller, "_resolve_project_id", lambda room: None)
    monkeypatch.setattr(poller, "_discard_no_change_report", AsyncMock(return_value=False))
    monkeypatch.setattr(followups, "reschedule_watch", lambda *args: scheduled.append(args))

    async def drive(**kwargs):
        async for event in cli._process_via_streaming_session(
                "room-auth", "owner", kwargs["content"], "sys", "mcp", None, None, False, None):
            events.append(event)
            yield event

    monkeypatch.setattr(cli, "process_message_cli", drive)
    start = datetime.now(timezone.utc)
    asyncio.run(poller._fire_every({"id": "watch", "room_id": "room-auth", "plain_note": "面談フォームを確認",
                                    "spec": {"interval_seconds": 900, "fire_count": 4}}))
    assert ERROR not in str(saved) + str(events)
    assert any(e.get("code") == "claude_auth" for e in events)
    assert len(scheduled) == 1
    _, kind, _, spec, next_at = scheduled[0]
    assert kind == "every" and spec["fire_count"] == 4 and spec["empty_wakes"] == 1
    assert 0 < (next_at - start).total_seconds() < 900
    asyncio.run(poller._fire_every({"id": "watch", "room_id": "room-auth", "plain_note": "面談フォームを確認",
                                    "spec": spec}))
    assert [args[1] for args in saved] == ["面談フォームを確認しました。"]
    assert scheduled[1][3]["fire_count"] == 5 and "empty_wakes" not in scheduled[1][3]


def test_one_time_watch_survives_auth_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(work_continuity, "DB", tmp_path / "work.sqlite")
    monkeypatch.setattr(room_receiver, "lane", AsyncMock(return_value="turn"))
    monkeypatch.setattr(poller, "_resolve_project_id", lambda room: None)

    async def runner(**kwargs):
        yield {"type": "error", "code": "claude_auth", "message": "ダンの認証を更新できませんでした。"}

    monkeypatch.setattr(cli, "process_message_cli", runner)
    _, landed = asyncio.run(work_continuity.execute(key="once", room_id="room", user_id="owner",
                                                    prompt="結果を確認", source="followup"))
    assert not landed
    row = work_continuity.get("once")
    assert row["status"] == "ready" and row["wake_at"] > datetime.now(timezone.utc).timestamp()
    assert row["attempts"] == 1


def test_new_session_reads_the_renewed_login_without_changing_the_parent(monkeypatch, tmp_path):
    from app.core import generations
    key = tmp_path / "saved"
    key.write_text("renewed\n")
    monkeypatch.setattr(generations, "TOKEN_FILE", key)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "previous")
    assert cli._room_claude_env()["CLAUDE_CODE_OAUTH_TOKEN"] == "renewed"
    key.unlink()
    assert cli._room_claude_env()["CLAUDE_CODE_OAUTH_TOKEN"] == "previous"


def test_an_answer_about_the_error_is_still_an_answer():
    assert not cli._claude_auth_failure({"type": "result", "result": ERROR, "is_error": False})


def test_one_shot_failed_login_does_not_become_a_reply(tmp_path):
    import json
    import queue
    import sys
    messages = [
        {"type": "assistant", "error": "authentication_failed", "message": {
            "content": [{"type": "text", "text": ERROR}]}},
        {"type": "result", "is_error": True, "errors": ["Request failed"]},
    ]
    program = "import sys; sys.stdin.read(); print(" + repr("\n".join(map(json.dumps, messages))) + ")"
    events = queue.Queue()
    result = cli._run_cli_process([sys.executable, "-c", program], "check", {}, "test-auth",
                                  events, cwd=str(tmp_path))
    assert cli._claude_auth_failure(result)
    assert not result["final_text_parts"]
    assert ERROR not in str(list(events.queue))
