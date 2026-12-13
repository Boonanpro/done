"""Local fixtures only. Saving, visibility and permission checks must not need a call."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from app.services import call_direct as direct
from app.services import call_tables as tables


@pytest.fixture
def inventory(tmp_path, monkeypatch):
    source = {"csv": "prices.csv", "title": "購入一覧", "names": ["購入表"], "editable": ["金額", "備考"]}
    monkeypatch.setattr(tables, "ROOT", tmp_path)
    monkeypatch.setattr(tables, "sources", lambda: [source])
    path = tmp_path / "prices.csv"
    path.write_text("案件,提案価格（税込）,備考\n赤,100,\n白,2000,\n黒,300,\n")
    v = direct.operate("room", None, "購入表を見せて", "")
    v.update(visible=True, seen=time.monotonic(), rev="abc")
    return v, path


def test_sorted_number_reads_original_and_stops_on_conflict(inventory):
    v, path = inventory
    ordered = direct.operate("room", v, "価格が高い順に並べて", "")
    assert [r["cells"][0] for r in ordered["rows"]] == ["白", "黒", "赤"]
    chosen = direct.operate("room", ordered, "二番目を選んで", "")
    saved = direct.operate("room", chosen, "そこの備考を「保留」にして", "")
    assert path.read_text().splitlines() == [
        "案件,提案価格（税込）,備考",
        "赤,100,",
        "白,2000,",
        "黒,300,保留",
    ]
    assert saved["rows"][1]["cells"][-1] == "保留"
    with pytest.raises(tables.Changed, match="更新"):
        direct.operate("room", chosen, "そこの備考を完了にして", "")
    assert "完了" not in path.read_text()


def test_hidden_old_or_invalid_focus_cannot_write(inventory):
    v, path = inventory
    stage = SimpleNamespace(direct=v, session_id="one")
    event = {"session_id": "one", "rev": "abc", "index": 2, "selected": "3", "visible": False}
    for overrides in ({"session_id": "bad"}, {"rev": "old"}, {"selected": "999"}, {"at": float("nan")}):
        assert not direct.focus(stage, {**event, **overrides})["accepted"]
    assert direct.focus(stage, event)["accepted"]
    assert not direct.focus(stage, {**event, "index": 1, "visible": True})["accepted"]
    with pytest.raises(tables.Changed):
        direct.operate("room", v, "そこの備考を済にして", "")
    assert "済" not in path.read_text()


def test_other_tasks_are_not_intercepted(inventory):
    v, path = inventory
    for phrase in (
        "送信案を見せて",
        "送信して",
        "3番の備考を済にしていい？って聞いて",
        "動画を公開して",
        "通話を切って",
    ):
        assert direct.operate("room", v, phrase, "") is None
    assert "済" not in path.read_text()


def test_sheet_writes_one_raw_cell_only_after_review(tmp_path, monkeypatch):
    src = {
        "title": "面談一覧",
        "names": [],
        "sheet": "sheet.json",
        "tab": "面談受付",
        "connector": "read.py",
        "editable": ["確定日時"],
        "shared": ["確定日時"],
        "columns": ["お名前", "確定日時", "確定連絡日", "受付状況"],
    }
    (tmp_path / "sheet.json").write_text(json.dumps({"id": "sample"}))
    monkeypatch.setattr(tables, "ROOT", tmp_path)
    monkeypatch.setattr(tables, "sources", lambda: [src])
    rows = [
        ["番号", "お名前", "受付状況", "", "", "", "", "確定日時", "", "", "確定連絡日"],
        ["1", "白", "辞退", "", "", "", "", "12/14 13:00"],
        ["2", "赤", "受付", "", "", "", "", "12/13 15:00"],
        ["3", "黒", "受付", "", "", "", "", "12/13 13:00", "", "", "済"],
    ]
    writes = []

    def invoke(cmd, **kw):
        request = json.loads(kw["input"])
        if request[0] == "PUT":
            writes.append(request)
            rows[2][7] = request[2]["values"][0][0]
        return SimpleNamespace(stdout=json.dumps({"values": rows}))

    monkeypatch.setattr(tables.subprocess, "run", invoke)
    v = direct.operate("room", None, "まだ送ってないのは誰？", "面談")
    assert len(v["rows"]) == 1 and v["rows"][0]["cells"][0] == "赤"
    v.update(visible=True, seen=time.monotonic())
    proposed = direct.operate("room", v, "1番の面談日時を12月20日10時に変更して", "")
    assert not writes and "赤さん" in proposed["pending"]["message"]
    saved = direct.operate("room", proposed, "この内容で保存して", "")
    assert len(writes) == 1 and writes[0][1] == "/sample/values/'面談受付'!H3"
    assert writes[0][3] == {"valueInputOption": "RAW"}
    assert saved["rows"][0]["cells"][1] == "12/20 10:00"


@pytest.mark.asyncio
async def test_only_owner_board_and_current_selection(inventory, monkeypatch):
    from app.services import voice_stage

    v, path = inventory
    stage = SimpleNamespace(direct=v, user_id="owner", direct_allowed=False)
    router = SimpleNamespace(
        stage=stage,
        user_id="owner",
        dialogue=SimpleNamespace(standalone_call=True),
        stage_requests=asyncio.Lock(),
        room_id="room",
    )
    monkeypatch.setattr(voice_stage, "for_room", lambda room: stage)
    assert await direct.dispatch(router, "購入一覧を見せて") is None
    stage.direct_allowed = True
    router.user_id = "other"
    assert await direct.dispatch(router, "購入一覧を見せて") is None
    router.user_id = "owner"
    router.dialogue.direct_moment = ("abc", "3", 0)
    assert "選択が変わり" in await direct.dispatch(router, "そこの備考を済にして")
    assert "済" not in path.read_text()


def test_editor_rechecks_manual_edits_and_rejects_the_old_cursor(monkeypatch):
    def content(text):
        clip = dict(id="caption", timeline_start=0, timeline_end=4, text=text)
        return dict(
            id="1",
            title="スヤさん３本目",
            timeline={"sequence": {"duration": 4, "tracks": [{"type": "video", "clips": [clip]}]}},
        )

    original = content("初稿")
    monkeypatch.setattr(direct.td, "_read_contents_raw", lambda _: [original])
    view = direct.operate("room", None, "スヤさんの3本目をエディターで開いて", "")
    assert view["id"] == "1" and "sequence" not in view and "assets" not in view
    view.update(rev="a", visible=True)
    stage = SimpleNamespace(session_id="s", room_id="room", direct=view)
    stage._apply = lambda _, direct: setattr(stage, "direct", direct)
    event = dict(
        session_id="s", rev="a", index=1, visible=True, content_id="2", editor_rev=view["editor_rev"]
    )
    assert not direct.focus(stage, event)["accepted"] and not view["visible"]
    revised = content("手で直した")
    monkeypatch.setattr(direct.td, "_read_contents_raw", lambda _: [revised])
    event.update(content_id="1", index=2, editor_rev=direct.rev_of(revised["timeline"]["sequence"]))
    assert direct.focus(stage, event)["accepted"]
    assert stage.direct["rows"][0]["label"] == "手で直した"
    assert not direct.focus(stage, {**event, "index": 3})["accepted"]


def test_editor_split_request_and_ambiguity(monkeypatch):
    works = [dict(id=str(i), title=f"音楽さん{i}本目｜録音") for i in (2, 12)]
    monkeypatch.setattr(direct, "videos", lambda room: works)
    monkeypatch.setattr(direct, "video", lambda room, c: c)
    previous = "音楽さんの二本目の動画の話。タイムラインで確認したい"
    for phrase in ("エディター出して、まず。聞いてる？", "パソコンじゃなくて通話のこの画面に出して"):
        assert direct.operate("room", None, phrase, previous)["id"] == "2"
    assert direct.operate("room", None, "12本目のタイムラインを見せて", previous)["id"] == "12"
    assert direct.operate("room", None, "2本目と12本目のエディターを開いて", "")["kind"] == "choices"
    for phrase in ("エディターを出さないで", "通話を切って", "PCで開いて", "コードエディターを開いて"):
        assert direct.operate("room", None, phrase, previous) is None


def test_only_next_owner_call_can_open_and_ack(tmp_path, monkeypatch):
    from app.services import voice_stage

    stage = SimpleNamespace(room_id="r", user_id="owner", direct=None, direct_allowed=False,
                            session_id="active", dialogue=SimpleNamespace(standalone_call=True))
    stage._live = lambda: ""
    stage._apply = lambda _, direct: setattr(stage, "direct", direct)
    monkeypatch.setattr(voice_stage, "ROOT", tmp_path)
    monkeypatch.setattr(voice_stage, "for_room", lambda _: stage)
    monkeypatch.setattr(direct, "videos", lambda _: [dict(id="x", title="作品")])
    monkeypatch.setattr(direct, "video", lambda _, c: dict(c, kind="video", editor_rev="r", rows=[]))
    path = direct.next_video_path("r")
    path.write_text(json.dumps(dict(room="r", content="x")))
    direct.open_next_video(stage)
    assert not stage.direct
    stage.direct_allowed = True
    direct.open_next_video(stage)
    event = dict(session_id="active", rev=stage.direct["rev"], index=1, visible=True,
                 content_id="other", editor_rev="r")
    assert not direct.focus(stage, event)["accepted"] and path.exists()
    assert direct.focus(stage, dict(event, index=2, content_id="x"))["accepted"]
    assert not path.exists()
    stage.direct = None
    direct.open_next_video(stage)
    assert not stage.direct
