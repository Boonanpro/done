from app.services.send_authorization import check

T0 = "2026-11-11T07:30:00+00:00"   # 下書きを置いた
T1 = "2026-11-11T07:44:46+00:00"   # 本人の発言
T2 = "2026-11-11T07:50:00+00:00"   # 発言の後


def prop(created=T0, updated=T0, channel="line"):
    return {"created_at": created, "updated_at": updated, "action_data": {"channel": channel}}


def msg(text, at=T1):
    return {"content": text, "created_at": at}


def test_11_11_progress_word_is_not_send_permission():
    # 実際の事故: 台本の作業と文の直しをまとめて頼んだ「進めて」で送った
    m = msg("進めて。\n送る文章は編集したから直した上で進めよう。ちなみに今ある色変えとか…全部新しく提案モードで入れて。")
    assert not check(approval="進めて", latest_owner_message=m, watch_notes=[], proposal=prop())["ok"]
    assert not check(approval="送る文章は編集したから直した上で進めよう", latest_owner_message=m,
                     watch_notes=[], proposal=prop())["ok"]


def test_explicit_send_passes():
    m = msg("この文面でOK、送って")
    r = check(approval="送って", latest_owner_message=m, watch_notes=[], proposal=prop())
    assert r["ok"] and r["basis"] == "owner_message"


def test_quote_must_be_in_latest_owner_message():
    m = msg("台本どうなった？")
    assert not check(approval="送って", latest_owner_message=m, watch_notes=[], proposal=prop())["ok"]
    assert not check(approval="送って", latest_owner_message=None, watch_notes=[], proposal=prop())["ok"]


def test_changed_after_approval_is_refused():
    m = msg("送って")
    assert not check(approval="送って", latest_owner_message=m, watch_notes=[],
                     proposal=prop(created=T0, updated=T2))["ok"]


def test_draft_written_after_delegation_passes():
    # 「文面は任せるから送っておいて」の後にダンが作った下書き
    m = msg("文面は任せるから送っておいて")
    assert check(approval="送っておいて", latest_owner_message=m, watch_notes=[],
                 proposal=prop(created=T2, updated=T2))["ok"]


def test_negation_in_message_blocks_partial_quote():
    for text in ("まだ送らないで、台本を見てから送って", "送ってほしくない", "送るのは待って", "まだ送ってないよね？送って大丈夫？"):
        assert not check(approval="送って", latest_owner_message=msg(text), watch_notes=[], proposal=prop())["ok"], text


def test_bare_ok_or_iiyo_is_not_enough():
    for text in ("いいよ", "OK", "やって", "それで"):
        assert not check(approval=text, latest_owner_message=msg(text), watch_notes=[], proposal=prop())["ok"], text


def test_standing_watch_note():
    note = "毎月1日に請求書メールを送る。承認不要・実行して報告のみ"
    assert check(approval="承認不要・実行して報告のみ", latest_owner_message=msg("ありがとう"),
                 watch_notes=[note], proposal=prop())["ok"]
    # 前もって任されていない見張りは使えない
    assert not check(approval="請求書メールを送る", latest_owner_message=msg("ありがとう"),
                     watch_notes=["毎月1日に請求書メールを送る準備をする"], proposal=prop())["ok"]


def test_collab_auto_policy():
    assert check(approval="", latest_owner_message=None, watch_notes=[],
                 proposal=prop(channel="collab"), collab_autonomy="auto")["ok"]
    assert not check(approval="", latest_owner_message=None, watch_notes=[],
                     proposal=prop(channel="collab"), collab_autonomy="approval")["ok"]


def test_empty_approval_refused():
    assert not check(approval="", latest_owner_message=msg("送って"), watch_notes=[], proposal=prop())["ok"]


def test_scheduled_send_with_owner_words_in_watch_note():
    note = "明日の朝9時に吉田さんへ請求書メールを送る。本人の言葉「明日の朝9時に吉田さんへ送っておいて」"
    assert check(approval="明日の朝9時に吉田さんへ送っておいて", latest_owner_message=msg("おはよう"),
                 watch_notes=[note], proposal=prop())["ok"]


def test_reply_request_with_object_particle_and_another_task():
    for instruction in ("相手の要求に答える返信をして。", "取引先にお返事をしてください。"):
        message = msg(instruction + "\nあと部品の調達状況も知りたい。")
        for updated, expected in ((T0, True), (T2, False)):
            assert check(approval=instruction, latest_owner_message=message,
                         watch_notes=[], proposal=prop(updated=updated))["ok"] == expected


def test_partial_reply_quote_is_not_an_instruction():
    for text in ("返信をしていいか聞いて", "返信をしてほしくない", "「返信をして」と書いた例文です"):
        assert not check(approval="返信をして", latest_owner_message=msg(text),
                         watch_notes=[], proposal=prop())["ok"]


def test_prior_consent_binds_one_visible_draft_and_reviewed_conditions():
    from app.services.send_authorization import review_prior
    draft = dict(prop(), id="draft-a", source_room_id="draft-room", status="pending")
    owner = dict(msg("相手の要求に答える返信をして。"), id="owner-a")
    later = [msg("部品は届いた？", T2)]
    def run(context="[送信案: draft-a]", rows=later, card=draft, receipt=""):
        return review_prior(owner["content"], card, owner, context, rows, receipt)
    first = run()
    assert not first["ok"]
    receipt = first["review_token"]
    assert run(receipt=receipt)["ok"]
    assert not run(context="[送信案: draft-b]", receipt=receipt)["ok"]
    assert not run(card=dict(draft, updated_at=T2), receipt=receipt)["ok"]
    assert not run(rows=[msg("一旦保留で", T2)], receipt=receipt)["ok"]
    assert not run(rows=[msg("送らないで", T2)], receipt=receipt)["ok"]
    assert not run(rows=[msg("価格が変わった", T2)], receipt=receipt)["ok"]


def test_another_recipient_uses_own_review():
    from app.services.send_authorization import review_prior
    owner = dict(msg("この文面で送って。"), id="owner-b")
    card = dict(prop(), id="draft-b", status="pending")
    args = (owner["content"], card, owner, "/message-preview?proposal=draft-b", [msg("今何時？", T2)])
    receipt = review_prior(*args, "")["review_token"]
    assert review_prior(*args, receipt)["ok"]


# 2026-11-21 本人「明確に承認してて条件が変わってないのに再度確認するのは二重確認でダメ」
def _om(text, at, i):
    return {"id": f"m{i}", "content": text, "created_at": at}


def test_11_21_later_unrelated_question_keeps_approval():
    from app.services.send_authorization import check_recent
    ok_msg = _om("シュタインさんへの件、送って。日程等何か連絡来ても何も返事せず保存だけして。", "2026-11-21T09:43:58+00:00", 1)
    q = _om("中村さんのローンチの1本目で年末訴求してる？っていう質問に答えて。", "2026-11-21T09:44:39+00:00", 2)
    # 下書きは許可の後にダンが作った
    p = prop(created="2026-11-21T09:44:41+00:00", updated="2026-11-21T09:44:41+00:00")
    r = check_recent(approval="送って", owner_messages=[q, ok_msg], watch_notes=[], proposal=p)
    assert r["ok"] and r["basis"] == "owner_message_earlier"
    # 叱られた後の発言が続いても同じ
    scold = _om("だから送信の道具を直せって。二重確認でありダメな行為だろ。", "2026-11-21T09:59:19+00:00", 3)
    assert check_recent(approval="送って", owner_messages=[scold, q, ok_msg], watch_notes=[], proposal=p)["ok"]


def test_later_hold_or_change_blocks_earlier_approval():
    from app.services.send_authorization import check_recent
    ok_msg = _om("送って", T1, 1)
    for text in ("やっぱり待って", "あれ保留で", "送らないで"):
        later = _om(text, T2, 2)
        assert not check_recent(approval="送って", owner_messages=[later, ok_msg], watch_notes=[],
                                proposal=prop(created=T2, updated=T2))["ok"], text
    # 許可の後に、許可より前からあった下書きが書き換わった
    later = _om("ところで台本どう？", T2, 2)
    assert not check_recent(approval="送って", owner_messages=[later, ok_msg], watch_notes=[],
                            proposal=prop(created=T0, updated=T2))["ok"]


def test_earlier_approval_used_once_and_window():
    from app.services.send_authorization import check_recent
    ok_msg = _om("送って", T1, 1)
    later = _om("ところで台本どう？", T2, 2)
    assert not check_recent(approval="送って", owner_messages=[later, ok_msg], watch_notes=[],
                            proposal=prop(created=T2, updated=T2), used_elsewhere=True)["ok"]
    old = _om("送って", "2026-11-11T00:00:00+00:00", 1)
    assert not check_recent(approval="送って", owner_messages=[later, old], watch_notes=[],
                            proposal=prop(created=T2, updated=T2))["ok"]
    # 前の発言に送る言葉が無ければ通さない
    assert not check_recent(approval="いいよ", owner_messages=[later, _om("いいよ", T1, 1)], watch_notes=[],
                            proposal=prop(created=T2, updated=T2))["ok"]


# --- 本人が貼った自分の録画（Loom）の言葉（2026-12-08） ---
from app.services.send_authorization import check_recording
from app.services.owner_recordings import loom_ids

LOOM_MSG = {"id": "m1", "content": "追FBです！ https://www.loom.com/share/13f209f920d94f3faaf2663a0c4bd7f9",
            "created_at": "2026-12-08T08:13:29+00:00"}
SPOKEN = ("要所要所にモザイクをかけて送るっていう感じですね。それやってほしいですね。"
          "その素材を用意してきてやってほしいですね。僕に\nメッセージ送ってもらっていいんで。"
          "これプログラムを受講して起きた変化に関しては")
CARD = {"id": "p1", "created_at": "2026-12-08T08:26:54+00:00", "updated_at": "2026-12-08T08:26:54+00:00",
        "action_data": {"channel": "line"}}


def test_loom_ids_from_owner_message():
    assert loom_ids(LOOM_MSG["content"]) == ["13f209f920d94f3faaf2663a0c4bd7f9"]
    assert loom_ids("台本どうなった？") == []


def test_12_08_loom_words_are_owner_permission():
    # 実際の件: Loom で「僕にメッセージ送ってもらっていいんで」と頼んだのに、チャットの文字に無いと止めた
    r = check_recording(approval="僕にメッセージ送ってもらっていいんで", owner_messages=[LOOM_MSG],
                        transcripts={"m1": SPOKEN}, proposal=CARD)
    assert r["ok"] and r["basis"] == "owner_recording"


def test_loom_quote_ignores_punctuation_and_line_breaks():
    r = check_recording(approval="僕に、メッセージ送ってもらっていいんで。", owner_messages=[LOOM_MSG],
                        transcripts={"m1": SPOKEN}, proposal=CARD)
    assert r["ok"]


def test_loom_words_without_send_word_do_not_pass():
    r = check_recording(approval="その素材を用意してきてやってほしいですね", owner_messages=[LOOM_MSG],
                        transcripts={"m1": SPOKEN}, proposal=CARD)
    assert not r["ok"]


def test_loom_words_not_spoken_do_not_pass():
    r = check_recording(approval="中村さんに送って", owner_messages=[LOOM_MSG],
                        transcripts={"m1": SPOKEN}, proposal=CARD)
    assert not r["ok"]


def test_loom_negation_near_the_words_refuses():
    spoken = "まだ送らないでね。僕にメッセージ送ってもらっていいんで、それは来週。"
    r = check_recording(approval="僕にメッセージ送ってもらっていいんで", owner_messages=[LOOM_MSG],
                        transcripts={"m1": spoken}, proposal=CARD)
    assert not r["ok"] and r["reason"]


def test_loom_permission_withdrawn_in_later_chat():
    later = {"id": "m2", "content": "さっきのLINEはやっぱり待って", "created_at": "2026-12-08T08:20:00+00:00"}
    r = check_recording(approval="僕にメッセージ送ってもらっていいんで", owner_messages=[later, LOOM_MSG],
                        transcripts={"m1": SPOKEN}, proposal=CARD)
    assert not r["ok"] and r["reason"]


def test_loom_permission_after_unrelated_chat_still_counts():
    later = {"id": "m2", "content": "効果音の一覧ってどこ？", "created_at": "2026-12-08T08:20:00+00:00"}
    r = check_recording(approval="僕にメッセージ送ってもらっていいんで", owner_messages=[later, LOOM_MSG],
                        transcripts={"m1": SPOKEN}, proposal=CARD)
    assert r["ok"]


def test_loom_permission_used_once():
    r = check_recording(approval="僕にメッセージ送ってもらっていいんで", owner_messages=[LOOM_MSG],
                        transcripts={"m1": SPOKEN}, proposal=CARD, used_after={"m1": True})
    assert not r["ok"]


def test_loom_draft_rewritten_after_recording_refuses():
    old = dict(CARD, created_at="2026-12-08T08:00:00+00:00", updated_at="2026-12-08T08:30:00+00:00")
    r = check_recording(approval="僕にメッセージ送ってもらっていいんで", owner_messages=[LOOM_MSG],
                        transcripts={"m1": SPOKEN}, proposal=old)
    assert not r["ok"]


def test_loom_transcription_wobble_still_matches():
    # 同じ Loom を聞き取り直すと「メッセージを送って」になった（12/8 実測）
    spoken = "その素材を用意してきてやってほしいですね僕にメッセージを送ってもらっていいんででこれプログラムを"
    r = check_recording(approval="僕にメッセージ送ってもらっていいんで", owner_messages=[LOOM_MSG],
                        transcripts={"m1": spoken}, proposal=CARD)
    assert r["ok"]


def test_recording_excerpts_show_send_talk():
    from app.services.send_authorization import recording_excerpts
    ex = recording_excerpts(SPOKEN)
    assert any("メッセージ送ってもらっていいんで" in e for e in ex)


def test_loom_particle_swap_is_not_the_same_words():
    # 12/8 実測: 録画の「中村さんが送って」に「中村さんに送って」を当てていた
    spoken = "これまでに中村さんが送って今のところなんかずっと"
    r = check_recording(approval="中村さんに送って", owner_messages=[LOOM_MSG],
                        transcripts={"m1": spoken}, proposal=CARD)
    assert not r["ok"]


def test_12_12_imperative_okure_passes():
    # 12/12 本人「当日面談の方は今すぐ送れ。」が通らず、送るのが遅れた
    m = msg("文章は両方直した。\nそれ確認できたらリマインドメッセージを送る\n当日面談の方は今すぐ送れ。")
    assert check(approval="当日面談の方は今すぐ送れ。", latest_owner_message=m, watch_notes=[], proposal=prop())["ok"]
    # 「送れない」「送れる？」「送れば」は許可ではない
    for t in ("今日は送れないかも", "これ送れる？", "送ればいいのかな", "送れました？"):
        assert not check(approval=t, latest_owner_message=msg(t), watch_notes=[], proposal=prop())["ok"], t


# ---- 「送っていいですか？」への「うん」（2026-12-25） ----
def _answer(text="うん", question="直してもらった文面も、このままで大丈夫です。**この文面と、着手金の請求書（22万円）を送っていいですか？**",
            before=None, card="p1", updated="2026-12-25T05:31:42+00:00", later=(), used=False):
    from app.services.send_authorization import check_answer
    ans = {"id": "m1", "content": text, "created_at": "2026-12-25T05:36:18+00:00"}
    if before is None:
        before = [{"sender_type": "ai", "content": question, "created_at": "2026-12-25T05:33:50+00:00"},
                  {"sender_type": "human", "content": "赤字の方どう？", "created_at": "2026-12-25T05:32:54+00:00"}]
    rows = [{"content": t, "created_at": "2026-12-25T05:39:57+00:00"} for t in later] + [ans]
    return check_answer(approval=text, owner_messages=rows, answer=ans, before=before, last_card_id=card,
                        proposal={"id": "p1", "updated_at": updated}, used_after=used)["ok"]


def test_yes_to_send_question_is_permission():
    for text in ("うん", "はい", "いいよ", "OK", "うん、お願いします！", "それで大丈夫です", "進めて"):
        assert _answer(text), text
    assert _answer(later=["じゃあその仕組み自体が間違ってるから直せ。明確な承認だろ。"])
    assert _answer(question="**この文面で送っていいですか？** 請求書も続けて送ります。")


def test_yes_is_refused_when_unclear_or_changed():
    for text in ("うんこじゃね", "うーん", "うん、でも金額は直して", "ですよね", "いいえ", "よくない"):
        assert not _answer(text), text
    assert not _answer(question="台本を直しますか？ この文面で送っていいですか？")
    assert not _answer(question="台本を直して進めますか？")
    assert not _answer(question="直しました。")
    assert not _answer(card="p2")
    assert not _answer(updated="2026-12-25T05:35:00+00:00")
    assert not _answer(later=["やっぱり待って"])
    assert not _answer(used=True)
    q = {"sender_type": "ai", "content": "この文面で送っていいですか？", "created_at": "2026-12-25T05:33:50+00:00"}
    notice = {"sender_type": "ai", "content": "荷物が届きます。", "created_at": "2026-12-25T05:35:00+00:00"}
    assert not _answer(before=[notice, q])
    other = {"sender_type": "ai", "content": "[送信案: p2]", "created_at": "2026-12-25T05:33:00+00:00"}
    assert not _answer(before=[q, other])


def test_timestamp_with_trimmed_fraction_is_read():
    # DB の時刻は末尾の0が落ちる。読めないと「承認の後に変わった」を見逃す
    m = msg("送って", at="2026-12-25T05:36:18.6012+00:00")
    assert not check(approval="送って", latest_owner_message=m, watch_notes=[],
                     proposal=prop(created="2026-12-25T05:00:00.1+00:00", updated="2026-12-25T05:37:00.12+00:00"))["ok"]


def test_question_mark_inside_a_link_is_not_another_question():
    # 12/25 19:36: 下書きへのリンク（/message-preview?proposal=…）の「?」で「うん。」を断った
    q = ("先に金先生への返信だけ済ませたいです。[返信案](/message-preview?proposal=p1)は、12月の売上を直しました。\n"
         "参考: https://example.com/a?b=1\n**この内容で金先生に送っていいですか？**")
    assert _answer("うん。", question=q)
    assert not _answer("うん。", question="[台本](/s?id=1)を直しますか？" + q)


def _window(text, later=(), updated="2026-12-25T10:30:00+00:00", status="pending", approval=None):
    from app.services.send_authorization import judge_window
    rows = [{"id": "l", "content": t, "created_at": "2026-12-25T10:42:00+00:00"} for t in later]
    rows.append({"id": "m", "content": text, "created_at": "2026-12-25T10:36:00+00:00"})
    return judge_window(approval=approval or text, owner_messages=rows,
                        proposal={"id": "p1", "status": status, "updated_at": updated})


def test_only_a_standing_reply_reaches_the_reader():
    assert _window("明らかに承認してるのに止まるのはおかしい")
    assert _window("うん。", later=["その仕組み自体がおかしい"])
    assert not _window("うん。", later=["やっぱり待って"])
    assert not _window("うん、でもまだ送らないで", approval="うん")
    assert not _window("うん。", updated="2026-12-25T10:40:00+00:00")
    assert not _window("うん。", status="sent")
    assert not _window("うん。", approval="本人の発言に無い言葉")


def test_unreadable_verdict_is_not_permission():
    from app.services.send_authorization import read_verdict
    assert read_verdict('```json\n{"allowed": true, "reason": "x"}\n```')["allowed"]
    for raw in (None, "", "はい", '{"allowed": "true"}', '{"allowed": false}', "{x}", '{"reason": "y"}'):
        assert not read_verdict(raw)["allowed"], raw
