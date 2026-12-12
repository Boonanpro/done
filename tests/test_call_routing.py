"""No network, no microphone, no dispatch. Requests include split transcript chunks."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from app.services import voice_router, command_job_state, command_center, voice_worker_screen


def job(key, words, **extra):
    return dict(
        id=key,
        user_id="owner",
        origin_room_id="room",
        room_id="room",
        state="running",
        created_at="2026-12-12T02:18:00+00:00",
        updated_at="2026-12-12T02:19:00+00:00",
        draft_context={"session": "call", "instruction": words},
        task=words,
        from_call=True,
        **extra,
    )


def test_send_does_not_steer_video(monkeypatch):
    video = job("video", "スヤさんの動画を編集して")
    send = job("send", "このまま送ってください")
    rows = [video, send]
    monkeypatch.setattr(command_job_state, "list_owned", lambda *a: rows)
    mock = AsyncMock(return_value={"job": {}})
    monkeypatch.setattr(command_center, "execute", mock)

    def run(words):
        d = NS(history=[dict(role="user", text=words)], began_iso="2026-12-12T02:05:00+00:00")
        r = voice_router.Router(
            "call", "owner", "room", d, None, lambda *a, **kw: None, {}, observe_only=True
        )
        r.reply = AsyncMock()
        r.to_chat_dan = AsyncMock()
        asyncio.run(r.run("change:job:video", "", "", "d", 0))
        return r

    run("早く送れって、だから！早く送\nれや")
    assert mock.call_args.args[0]["job_id"] == "send"
    mock.reset_mock()
    rows.pop()
    r = run("メッセージに関しては問題ないので、このまま送ってください")
    mock.assert_not_called()
    assert r.to_chat_dan.call_args.args[1] == "message"
    run("冒頭を短くして。まだ送らないで")
    assert mock.call_args.args[0]["job_id"] == "video"


def test_worker_cannot_take_over():
    stage = NS(
        user_id="owner",
        version=1,
        session_id="call",
        results=[],
        listening=False,
        dialogue=NS(standalone_call=True),
        image="",
        _live=lambda: "",
        _apply=lambda *a, **kw: setattr(stage, "image", kw["image"]),
    )
    row = job(
        "v",
        "動画を編集",
        browser_room="b",
        screen={"url": "/api/v1/files/admin.jpg", "at": "2026", "browser_room": "b"},
    )
    voice_worker_screen.Follower(stage, "owner", "room", "2025").update([row])
    assert not stage.image


def test_device_policy():
    from app.services.voice_live import speech_wake

    assert speech_wake("laptop")["wake_policy"]["vad_threshold"] > 0.5
    assert speech_wake("pinebuds") == speech_wake("default") == {}


def test_send_destination_is_not_permission():
    from app.services.call_send import wants_send

    for phrase in (
        "送ってくれてありがとう",
        "もう送れてる？",
        "送信しないで",
        "送っていい？",
        "動画を直して",
        "頼み: 送って\\n本人の答え: やめる",
    ):
        assert not wants_send(phrase)
    for phrase in ("このまま送ってください", "早く送れや", "メールで返信して"):
        assert wants_send(phrase)


def test_only_owner_ui_quotes_are_kept(tmp_path, monkeypatch):
    import json
    from app.services import voice_sideband as calls, owner

    monkeypatch.setattr(owner, "resolve_owner_user_id", lambda: "owner")
    path = tmp_path / "wishes.jsonl"
    monkeypatch.setattr(calls, "UI_REQUESTS", path)
    turns = [
        dict(role="user", text="動画を見せて。ここに字幕の番号が出てほしい。"),
        dict(role="assistant", text="右側に出そうか。"),
        dict(role="user", text="（チャットに送った）ここにリンクを出してほしい"),
        dict(role="user", text="やっぱり左がいいな"),
    ]
    candidates = ["右側に出そうか。", "勝手な要約", "やっぱり左がいいな"]
    calls.remember_call_ui("other", "r", "then", turns, candidates)
    assert not path.exists()
    for _ in range(2):
        calls.remember_call_ui("owner", "r", "then", turns, candidates)
    assert {json.loads(line)["quote"] for line in path.read_text().splitlines()} == {
        "やっぱり左がいいな",
        "ここに字幕の番号が出てほしい。",
    }
    assert len(path.read_text().splitlines()) == 2


def test_produced_file_does_not_reopen_worker_screen():
    stage = NS(
        user_id="owner",
        version=2,
        session_id="call",
        results=[],
        listening=False,
        dialogue=NS(standalone_call=True),
        image="",
        direct=None,
        _live=lambda: "",
        _apply=lambda *a, **kw: setattr(stage, "frame", kw["frame"]),
    )
    row = job("v", "動画を編集", screen={"url": "/api/v1/files/admin.jpg", "at": "2026"})
    row.update(state="completed", result="映像です。\n/api/v1/files/movie.mp4")
    voice_worker_screen.Follower(stage, "owner", "room", "2025").update([row])
    assert stage.frame == "/api/v1/files/movie.mp4" and not stage.image


def test_after_call_keeps_ui_feedback_out_of_jobs(tmp_path, monkeypatch):
    import json
    from app.services import voice_sideband as calls, owner, api_job_providers, inbox

    path = tmp_path / "wishes.jsonl"
    monkeypatch.setattr(calls, "UI_REQUESTS", path)
    monkeypatch.setattr(owner, "resolve_owner_user_id", lambda: "owner")
    monkeypatch.setattr(command_job_state, "list_owned", lambda *args: [])
    monkeypatch.setattr(inbox, "_env", lambda: None)
    monkeypatch.setattr(command_center, "execute", AsyncMock())
    words = "送信案は写真も一緒に並んでると見やすいな"

    class Extraction:
        def start(self, prompt, tools, messages):
            assert "ui_quotes" in prompt and words in messages[0]

        async def step(self):
            return {"text": json.dumps({"ui_quotes": [words], "left": []})}

    monkeypatch.setattr(api_job_providers, "make", lambda _: Extraction())
    assert (
        asyncio.run(
            calls.after_call("owner", "room", [{"role": "user", "text": words}], "2026-12-12T00:00:00Z")
        )
        == []
    )
    assert json.loads(path.read_text())["quote"] == words
    command_center.execute.assert_not_awaited()
