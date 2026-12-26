"""返事の頭に付いた途中の英語の独り言を外す（app/agent/reply_text.py、2026-10-24 本番確認の不具合）"""
from app.agent.reply_text import drop_foreign_preamble, tidy_reply, user_speaks_japanese

JA_ASK = "尼崎駅の近くで今日やってるカフェを3つ調べて"
MONO = ("All three verified against official store pages for today (Saturday, Oct 24). The Nishimura Coffee "
        "result near the station is stale: that Q's Mall branch closed in 2019, so I dropped it.")
BODY = ("今日（土曜）やってる JR尼崎駅の近くのカフェ3つ。営業時間は各店の公式ページで確かめた。\n\n"
        "```openui-lang\nroot = Compare([\"店\"], [[\"ドトール\"]])\n```\n\n"
        "- [ドトール JR尼崎駅前店（公式）](https://shop.doutor.co.jp/doutor/spot/detail?code=2012054)")


def test_drops_english_monologue_before_japanese_reply():
    assert drop_foreign_preamble(f"{MONO}\n\n{BODY}", JA_ASK) == BODY


def test_drops_several_leading_paragraphs_and_keeps_the_rest_verbatim():
    text = f"Checked the pages.\nAll good now, writing the answer.\n\nOne more note on sources here.\n\n{BODY}\n\nThat's all."
    assert drop_foreign_preamble(text, JA_ASK) == f"{BODY}\n\nThat's all."


def test_english_user_keeps_everything():
    text = "Here's the translation:\n\n私は猫が大好きです。"
    assert drop_foreign_preamble(text, "Is this natural Japanese? 私は猫が好き") == text
    assert drop_foreign_preamble(f"{MONO}\n\n{BODY}", "find three cafes near Amagasaki station") == f"{MONO}\n\n{BODY}"


def test_english_only_reply_is_untouched():
    text = "The quick brown fox jumps over the lazy dog.\n\nAnother English paragraph."
    assert drop_foreign_preamble(text, JA_ASK) == text


def test_code_quote_and_list_at_the_head_are_kept():
    for head in ("```python\nprint('hello world from the code')\n```",
                 "> To be, or not to be, that is the question.",
                 "- Starbucks Amagasaki Q's Mall store opens at seven",
                 "[添付ファイル: report.pdf (/api/v1/files/report.pdf)]"):
        text = f"{head}\n\n日本語で説明します。上の部分はそのまま残します。"
        assert drop_foreign_preamble(text, JA_ASK) == text


def test_english_head_followed_by_code_is_kept():
    text = "Here is the script you asked for.\n\n```bash\nls\n```\n\n説明は以上です。"
    assert drop_foreign_preamble(text, JA_ASK) == text


def test_japanese_with_english_terms_is_japanese():
    text = "GitHub の PR を作ってマージしました。\n\n続きです。"
    assert drop_foreign_preamble(text, JA_ASK) == text


def test_user_language_reads_the_wrapped_message():
    wrapped = ("<conversation_so_far>前の話の流れがここに入ります。</conversation_so_far>\n\n"
               "<latest_user_message>\nplease find three cafes near the station\n</latest_user_message>")
    assert not user_speaks_japanese(wrapped)
    assert user_speaks_japanese(f"<room_state>Room state in English wrapper text.</room_state>\n<latest_user_message>{JA_ASK}</latest_user_message>")
    assert user_speaks_japanese(f"Internal recovery context.\n<user_request>{JA_ASK}</user_request>")
    assert not user_speaks_japanese(None)
    # Codex の包み: 指示文の中に印の名前が出てきても、本物の（最後の）包みの中で決める
    codex = ("<runtime_system_context>\n<user_request> の内容に応答すること。日本語の指示がここに長く続きます。\n"
             "</runtime_system_context>\n\n<user_request>\nfind three cafes near the station\n</user_request>")
    assert not user_speaks_japanese(codex)
    nested = f"<runtime_system_context>x</runtime_system_context><user_request>前の話<latest_user_message>{JA_ASK}</latest_user_message></user_request>"
    assert user_speaks_japanese(nested)


def test_tidy_reply_applies_to_text_blocks_only():
    blocks = [{"type": "tool", "name": "web_search"}, {"type": "text", "text": "Checking the official pages now."},
              {"type": "text", "text": f"{MONO}\n\n{BODY}"}]
    text, out = tidy_reply(f"{MONO}\n\n{BODY}", blocks, JA_ASK)
    assert text == BODY
    assert out[0] == blocks[0]
    assert out[1]["text"] == "Checking the official pages now."
    assert out[2]["text"] == BODY


# 「伝えることは無い」の印（10-25 本人「そのWATCH_NO_CHANGEもいらん」）
def test_silent_reply_is_recognized():
    from app.agent.reply_text import is_silent_reply
    assert is_silent_reply("WATCH_NO_CHANGE")
    assert is_silent_reply("  `WATCH_NO_CHANGE`\n")
    assert is_silent_reply("**WATCH_NO_CHANGE**")
    assert is_silent_reply("\n\n```\nWATCH_NO_CHANGE\n```\n")
    assert not is_silent_reply("")
    assert not is_silent_reply("できました。合計1,135円です。")
    assert not is_silent_reply("WATCH_NO_CHANGE " + "あ" * 300)
    # 印について話す普通の返事は捨てない（10-25 確かめたダンの指摘）
    assert not is_silent_reply("「WATCH_NO_CHANGE」は表示されなくなりました。")
    assert not is_silent_reply("WATCH_NO_CHANGE です")
    # 前置きの後に印で終わる返事も出さない（12/5 見張りの「変化なし」の前置きが本人に届いた）
    assert is_silent_reply("The 11月フォルダは空のままで、新しい写真・動画はありませんでした。\n\nWATCH_NO_CHANGE")
    assert is_silent_reply("Backup folder has no files — nothing new. WATCH_NO_CHANGE")
    assert is_silent_reply("変化はありません。\n**WATCH_NO_CHANGE**\n")
    assert not is_silent_reply("届いた写真を移しました。WATCH_NO_CHANGEと書く場面ではありません")
    assert not is_silent_reply("印はXWATCH_NO_CHANGE")


def test_silent_text_is_not_kept_as_a_work_line(monkeypatch):
    from app.agent import cli_runner

    def no_db():
        raise AssertionError("the mark must not reach the work record")
    monkeypatch.setattr("app.services.supabase_client.get_supabase_client", no_db)
    assert cli_runner._save_execution_event_sync("room-1", "reasoning", project_id="p", content="  WATCH_NO_CHANGE\n") is None


def test_silent_reply_sends_no_push(monkeypatch):
    import asyncio
    from app.api import chat_routes
    from app.services import push_service
    sent = []

    class Push:
        async def notify_room(self, **kw):
            sent.append(kw["body"])
    monkeypatch.setattr(push_service, "get_push_service", lambda: Push())
    asyncio.run(chat_routes._notify_dan_completion("room-1", "u1", None, "\n WATCH_NO_CHANGE \n"))
    assert sent == []
    asyncio.run(chat_routes._notify_dan_completion("room-1", "u1", None, "注文できたよ。"))
    assert sent and all("注文できたよ" in b for b in sent)


def test_silent_reply_is_never_saved(monkeypatch):
    from app.agent import cli_runner
    monkeypatch.setattr(cli_runner, "_answers_withdrawn", lambda room_id: False)
    answered = []
    monkeypatch.setattr(cli_runner.turn_flow, "turn_answered", lambda room_id: answered.append(room_id) or 0.0)

    def no_db():
        raise AssertionError("a silent reply must not reach the database")
    monkeypatch.setattr("app.services.supabase_client.get_supabase_client", no_db)
    assert cli_runner._save_ai_message_sync("room-1", "WATCH_NO_CHANGE", ends_turn=True) is False
    assert answered == ["room-1"]


def test_keep_mark_restores_the_reply_written_before_the_gate():
    """11/9: 関所に止められた後の一言が、エディターの調べ結果の返事の代わりに保存された。印ならその前の返事に戻す。"""
    from app.agent.reply_text import is_marker_only, resolve_reply
    parts = ["調べています。", BODY, "REPLY_UNCHANGED"]
    assert resolve_reply("REPLY_UNCHANGED", parts) == BODY
    assert resolve_reply("**REPLY_UNCHANGED**", parts) == BODY
    assert resolve_reply("`REPLY_UNCHANGED`", parts) == BODY
    assert is_marker_only("REPLY_UNCHANGED") and is_marker_only("WATCH_NO_CHANGE")
    # 印の前に返事が無ければ、伝えることは無い
    assert resolve_reply("REPLY_UNCHANGED", ["REPLY_UNCHANGED"]) == "WATCH_NO_CHANGE"
    # 普通の返事・印について話す返事はそのまま
    assert resolve_reply(BODY, parts) == BODY
    assert resolve_reply("「REPLY_UNCHANGED」の印を足しました。", parts) == "「REPLY_UNCHANGED」の印を足しました。"
    # 同じ文の塊の末尾に印が続いた時は、印の行を落として返事だけ
    assert resolve_reply("REPLY_UNCHANGED", ["答えです。\n\nREPLY_UNCHANGED"]) == "答えです。"


def test_stray_reaction_only_when_last_message_is_not_owner():
    from app.agent.reply_text import is_stray_reaction
    assert is_stray_reaction("👍", "ai")
    assert is_stray_reaction(" 👍\n", "system")
    assert not is_stray_reaction("👍", None)
    assert not is_stray_reaction("👍", "human")
    assert not is_stray_reaction("了解です👍", "ai")


def test_keep_mark_skips_the_line_written_before_a_tool():
    """12/26: 答えの後に「確認を走らせます」と書いて道具を使い、印で終えたら、その一言だけが本人に届いた。"""
    from app.agent.reply_text import mark_interim, resolve_reply
    parts = ["調べています。"]
    mark_interim(parts)
    parts += [BODY, "REPLY_UNCHANGED", "確認を、そのまま走らせます。"]
    mark_interim(parts)
    parts += ["REPLY_UNCHANGED", "REPLY_UNCHANGED"]
    assert resolve_reply("REPLY_UNCHANGED", parts) == BODY
    # 書き終えた返事が無い時は、途中の文でも空にはしない
    only = [BODY]
    mark_interim(only)
    assert resolve_reply("REPLY_UNCHANGED", only + ["REPLY_UNCHANGED"]) == BODY
    mark_interim([])
    mark_interim(None)


def test_every_model_path_marks_interim_text():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "app" / "agent"
    assert (root / "cli_runner.py").read_text(encoding="utf-8").count(" _mark_interim(") == 4   # 定義と3つの経路
    assert "cr._mark_interim(final_text_parts)" in (root / "codex_runner.py").read_text(encoding="utf-8")
