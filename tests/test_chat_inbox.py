from app.agent import chat_inbox


def test_followups_stay_with_their_run_until_read(tmp_path, monkeypatch):
    monkeypatch.setenv("DAN_CHAT_INBOX_DB", str(tmp_path / "inbox"))
    chat_inbox.start("room", "run")
    def send(id, body, room="room", run="run"):
        return chat_inbox.offer(room, run, id, body, lambda: True)

    assert not send("a", "wrong room", room="other")
    assert not send("a", "old turn", run="old")
    assert send("a", "受付は何時？")
    assert send("a", "受付は何時？")
    assert send("b", "資料は後で")
    received = chat_inbox.receive("room", "run", False)
    assert received.count("受付は何時？") == 1
    assert received.index("受付は何時？") < received.index("資料は後で")
    assert send("c", "ホテルは続けて")
    assert "ホテルは続けて" in chat_inbox.receive("room", "run", True)
    assert chat_inbox.receive("room", "run", True) == ""
    assert not send("d", "次の仕事")
