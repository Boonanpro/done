"""ダンが外部へ送る前の関所（2026-11-11 本人と定義した「取り返しのつかない操作」の決まり）。

本人の承認は「その時に見えていた中身」への返事で、後で中身や前提が変わったら使えない。
11/11、本人の「進めて」（台本の作業と文の直しをまとめて頼んだ一言）を送る許可と読み、
台本の直しを本人が見る前に中村さんへ送った。決まりを文で書くだけだとモデルが読み違えるので、
送る道具（compose_message の send と approved=true）の入口でここを必ず通す。

通すのは次のどれか:
- ダンが本人の言葉をそのまま `approval` に写し、それが「この部屋の本人の最新の発言」の中にあり、
  送る・返す・投稿する等の、その操作を名指した言葉を含む。
  さらに、その発言より前からあった下書きを、発言の後に誰かが書き換えていない。
- ダンが「送っていいですか？」と、その下書き1つのことだけを聞き、本人が直後に「うん」「はい」「OK」等とだけ答えた
  （check_answer。2026-12-25 本人「明確な承認だろ」）。
- 上の言葉の決まりでは決まらないが、会話の流れを読む確認役（_judge）が本人の許可と読んだ
  （2026-12-25 本人「明らかに承認してるのに止まるのはおかしい」。言葉の一覧を足し続けても自然な返事に追いつかない）。
  中身の変更・取り消しの言葉・別の送信に使った許可は、ここでも先にコードで断る（judge_window）。
- 本人が前もって任せた予約・定期の送信（「明日9時に送っておいて」「承認不要・報告のみ」）で、その本人の言葉が
  この部屋の見張り（watch）の note に写してあり、approval がそれと同じ。
- 外部窓口（collab）で本人が自動返信を許した（autonomy=auto）窓口への送信。範囲の判断はモデル側。

本人がカードの送信ボタンを押す経路（sent_by="user"）はここを通らない。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# その操作を名指した言葉。「進めて」「いいよ」「OK」は、送ってよいかだけを聞いた問いへの返事の時に限り check_answer で通す。
_EXEC_WORDS = re.compile(
    r"(送って|送っと|送っちゃ|送ってお|送っていい|送ってよ|送って大丈夫|送ってOK|送ってok|送信して|送信お願い|送信で|送ろう|"
    r"送ってください|送っといて|送付して|送れ(?![なるたばま])|送信しろ|送っとけ|返信して|返信お願い|返事して|返しといて|返しておいて|返して|"
    r"投稿して|ポストして|公開して|出しといて|出しておいて|"
    r"\bsend\b|\bpost\b)",
    re.IGNORECASE,
)
# 助詞を伴う依頼は本人の文の終わりまで読む。引用・質問の途中を切り出しても依頼にしない。
_REPLY_REQUEST = re.compile(r"(?:返信|返事)を(?:して(?:ください|下さい|おいて)?|お願いします)[。！!]*$")
_STANDING_WORDS = re.compile(r"(承認不要|承認なし|承認無し|確認不要|確認なし|そのまま送|自動で送|報告だけ|報告のみ)")


# 発言全体にこれがあれば通さない（「送って」の部分だけを写して通す読み違いを防ぐ）
_NEG_WORDS = re.compile(
    r"(送らないで|送ってない|送っていない|送るな|送らんで|送っちゃだめ|送ってはだめ|送ってほしくな|送って欲しくな|送らなくて|"
    r"まだ送らな|まだ送るな|送るのは待|送るの待|送信は待|送信を待|ちょっと待って)"
)


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def _ts(v: Any) -> Optional[datetime]:
    if not v:
        return None
    try:
        # DB は末尾の0を落とす（05:36:18.6012）。3桁か6桁でないと読めない Python があるので6桁に揃える
        text = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), str(v))
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None


def check(
    *,
    approval: str,
    latest_owner_message: Optional[Dict[str, Any]],
    watch_notes: list[str],
    proposal: Optional[Dict[str, Any]],
    collab_autonomy: Optional[str] = None,
) -> Dict[str, Any]:
    """{"ok": bool, "reason": str, "basis": str}. 純粋関数（試験しやすいように DB を読まない）。"""
    ad = (proposal or {}).get("action_data") or {}
    if (ad.get("channel") == "collab") and (collab_autonomy or "").lower() == "auto":
        return {"ok": True, "basis": "collab_auto", "reason": "本人が自動返信を許した窓口"}

    quote = _norm(approval)
    if len(quote) < 2:
        return {"ok": False, "basis": "", "reason": (
            "approval に、この送信を許した本人の言葉をそのまま写してください（例:「送って」）。"
            "本人の言葉に送る許可が無いなら送らず、カードのまま本人に送ってよいか聞くこと。")}

    # 前もって任された定期の送信（見張りの note）
    for note in watch_notes or []:
        n = _norm(note)
        if quote in n and (_STANDING_WORDS.search(note or "") or _EXEC_WORDS.search(approval)):
            return {"ok": True, "basis": "watch_note", "reason": "見張りで前もって任された送信"}

    msg_text = (latest_owner_message or {}).get("content") or ""
    if not latest_owner_message or quote not in _norm(msg_text):
        return {"ok": False, "basis": "", "reason": (
            "approval の言葉が、この部屋の本人の最新の発言にありません。承認はその時に見えていた中身にだけ効きます。"
            "前の発言の許可や、他の部屋の許可は使えません。送らずに、今の中身を見せて本人に送ってよいか聞くこと。")}
    if _NEG_WORDS.search(msg_text):
        return {"ok": False, "basis": "", "reason": (
            "本人の最新の発言に、待つ・送らない・止める意味の言葉があります。送らずに、本人に送ってよいか聞くこと。")}
    reply_request = any(
        _REPLY_REQUEST.search(sentence) and sentence in quote
        for sentence in (_norm(part) for part in re.split(r"[。！!\n]+", msg_text))
        if sentence
    )
    if not (_EXEC_WORDS.search(approval) or reply_request):
        return {"ok": False, "basis": "", "reason": (
            f"「{approval.strip()[:40]}」は送ることを名指していません。「進めて」「いいよ」「OK」や、"
            "別の作業と一緒に頼まれた言葉は送る許可に数えません。送らずに、カードのまま本人に送ってよいか聞くこと。")}

    # 本人が承認した後に、承認より前からあった下書きの中身が変わっていないか
    m_at = _ts(latest_owner_message.get("created_at"))
    c_at = _ts((proposal or {}).get("created_at"))
    u_at = _ts((proposal or {}).get("updated_at"))
    if m_at and c_at and u_at and c_at < m_at and u_at > m_at:
        return {"ok": False, "basis": "", "reason": (
            "本人が送ってよいと言った後に、この下書きの中身が変わっています（ダンか本人が書き換えた）。"
            "その承認は使えません。変わった所を短く見せて、改めて送ってよいか聞くこと。")}
    return {"ok": True, "basis": "owner_message", "reason": "本人の最新の発言に送る許可がある"}


# 許可の後の発言にこれがあれば、前の許可は使わない（止める・保留・取り消しの言葉）
_HOLD_WORDS = re.compile(r"(保留|撤回|取り消|取消|中止|やめて|やめよう|やっぱり|待って|ストップ|送信停止|送信中止)")
# 前の発言の許可を探す範囲（本人の発言の件数・時間）
PRIOR_WINDOW_MESSAGES = 10
PRIOR_WINDOW_HOURS = 6


def check_recent(
    *,
    approval: str,
    owner_messages: list[Dict[str, Any]],
    watch_notes: list[str],
    proposal: Optional[Dict[str, Any]],
    collab_autonomy: Optional[str] = None,
    used_elsewhere: bool = False,
) -> Dict[str, Any]:
    """本人の最近の発言（新しい順）から、approval を含む許可の発言を探して確かめる。

    2026-11-21 本人の定義: 明確に承認していて、その後に条件が変わっていないなら、もう一度聞くのは二重確認でダメ。
    「送って」の2秒後に別の質問が来ただけで、許可が無いと断っていた（最新の1件しか見ていなかった）。
    承認が効かなくなるのは、条件が変わった時だけ:
    - 許可の後に、下書きの中身が変わった（check の updated_at の比べ）
    - 許可の後の本人の発言に、止める・待つ・取り消す言葉がある
    - その許可で、もう別の送信をした（1つの許可は1つの送信にだけ効く）
    別の話題の質問・指摘が後に続いても、許可はそのまま効く。
    """
    latest = owner_messages[0] if owner_messages else None
    first = check(approval=approval, latest_owner_message=latest, watch_notes=watch_notes,
                  proposal=proposal, collab_autonomy=collab_autonomy)
    if first["ok"]:
        return first
    quote = _norm(approval)
    if len(quote) < 2:
        return first
    newest_at = _ts((latest or {}).get("created_at"))
    for i, m in enumerate(owner_messages[1:PRIOR_WINDOW_MESSAGES], start=1):
        if quote not in _norm(m.get("content") or ""):
            continue
        at = _ts(m.get("created_at"))
        if not at or (newest_at and (newest_at - at).total_seconds() > PRIOR_WINDOW_HOURS * 3600):
            return first
        r = check(approval=approval, latest_owner_message=m, watch_notes=[], proposal=proposal)
        if not r["ok"]:
            return r
        for later in owner_messages[:i]:
            words = later.get("content") or ""
            if _NEG_WORDS.search(words) or _HOLD_WORDS.search(words):
                return {"ok": False, "basis": "", "reason": (
                    "本人が送ってよいと言った後の発言に、止める・待つ・取り消す意味の言葉があります。"
                    "送らずに、本人に送ってよいか聞くこと。")}
        if used_elsewhere:
            return {"ok": False, "basis": "", "reason": (
                "その「送って」の後に、ダンがもう別の送信をしています。1つの許可は1つの送信にだけ効きます。"
                "送らずに、本人に送ってよいか聞くこと。")}
        return {"ok": True, "basis": "owner_message_earlier", "message_id": m.get("id"),
                "reason": "本人の許可の後に、中身も条件も変わっていない（後の発言は別の話）"}
    return first


_PUNCT = re.compile(r"[\s、。，．,.!！?？「」『』…・〜~]+")


def _bare(s: str) -> str:
    """録画の聞き取りと照らす時は、区切りや句読点の違いを無視する（聞き取りの句読点は本人の言葉ではない）。"""
    return _PUNCT.sub("", s or "")


def _find_spoken(spoken: str, quote: str) -> Optional[tuple[int, int]]:
    """録画の言葉の中で、approval に当たる所。聞き取りは毎回「を」「は」が付いたり落ちたりする
    （同じ Loom を2回聞き取って「メッセージ送って」と「メッセージを送って」）ので、その2字だけは無視して探す。
    「に」と「が」のような入れ替わりは意味が変わるので同じに扱わない（「中村さんに送って」≠「中村さんが送って」）。"""
    at = spoken.find(quote)
    if at >= 0:
        return at, at + len(quote)
    keep = [i for i, ch in enumerate(spoken) if ch not in "をは"]
    loose = "".join(spoken[i] for i in keep)
    q = "".join(ch for ch in quote if ch not in "をは")
    at = loose.find(q) if len(q) >= 2 else -1
    if at < 0:
        return None
    return keep[at], keep[at + len(q) - 1] + 1


def recording_excerpts(text: str, limit: int = 6) -> list[str]:
    """録画の中で送る・返す話をしている所（見つからなかった時に、写すべき本人の言葉を示す）。"""
    out = []
    for m in _EXEC_WORDS.finditer(text or ""):
        piece = (text[max(0, m.start() - 40): m.end() + 20]).replace("\n", "")
        if not out or piece[:20] not in out[-1]:
            out.append(piece)
        if len(out) >= limit:
            break
    return out


def check_recording(
    *,
    approval: str,
    owner_messages: list[Dict[str, Any]],
    transcripts: Dict[str, str],
    proposal: Optional[Dict[str, Any]],
    used_after: Optional[Dict[str, bool]] = None,
) -> Dict[str, Any]:
    """本人がチャットに貼った自分の録画（Loom）の中で話した言葉を、本人の発言として照らす。

    2026-12-08 本人: Loom で「僕にメッセージ送ってもらっていいんで」と頼んだのに、関所がチャットの文字だけを読み、
    「Loomの言葉では送信の確認が通らず」と送らなかった。録画は本人が自分で話して貼った指示なので、
    その中の言葉もチャットの文字と同じ決まりで扱う:
    - approval が録画の言葉の中にそのままあり、送ることを名指している
    - その言葉の前後に、送らない・待つ意味の言葉が無い
    - 録画を貼った発言の後の本人の発言に、止める・待つ・取り消す言葉が無い
    - 録画を貼った後に、それより前からあった下書きが書き換わっていない
    - その許可で、もう別の送信をしていない
    owner_messages は新しい順。transcripts は 発言id → その発言に貼られた録画の言葉（全部つなげた物）。
    """
    no = {"ok": False, "basis": "", "reason": ""}
    quote = _bare(approval)
    if len(quote) < 2:
        return no
    for i, m in enumerate(owner_messages):
        spoken = _bare(transcripts.get(m.get("id") or "") or "")
        span = _find_spoken(spoken, quote)
        if not span:
            continue
        at, end = span
        if not _EXEC_WORDS.search(spoken[at:end]):
            return dict(no, reason=(
                f"録画の「{spoken[at:end][:40]}」は送ることを名指していません。送らずに、本人に送ってよいか聞くこと。"))
        around = spoken[max(0, at - 40): end + 40]
        if _NEG_WORDS.search(around):
            return dict(no, reason="録画の中で、その言葉の前後に送らない・待つ意味の言葉があります。本人に送ってよいか聞くこと。")
        for later in owner_messages[:i]:
            words = later.get("content") or ""
            if _NEG_WORDS.search(words) or _HOLD_WORDS.search(words):
                return dict(no, reason=(
                    "録画で送ってよいと言った後の本人の発言に、止める・待つ・取り消す意味の言葉があります。"
                    "送らずに、本人に送ってよいか聞くこと。"))
        m_at = _ts(m.get("created_at"))
        c_at = _ts((proposal or {}).get("created_at"))
        u_at = _ts((proposal or {}).get("updated_at"))
        if m_at and c_at and u_at and c_at < m_at and u_at > m_at:
            return dict(no, reason=(
                "本人が録画で送ってよいと言った後に、この下書きの中身が変わっています。"
                "変わった所を短く見せて、改めて送ってよいか聞くこと。"))
        if (used_after or {}).get(m.get("id") or ""):
            return dict(no, reason=(
                "その録画の許可の後に、ダンがもう別の送信をしています。1つの許可は1つの送信にだけ効きます。"
                "送らずに、本人に送ってよいか聞くこと。"))
        return {"ok": True, "basis": "owner_recording", "message_id": m.get("id"),
                "reason": "本人が貼った自分の録画の中で、送ることを頼んでいる"}
    return no


# 問いへの返事として、それだけで「はい」になる言葉。発言の全体がこれだけの時に限る
_YES = re.compile(
    r"(?:うん|うむ|はい|ええ|おう|いいよ|いいです|良いよ|良いです|よいです|いいね|ok|okay|オッケー|オーケー|おけ|おっけー?|"
    r"大丈夫|問題ない|問題なし|それで|これで|お願い|頼む|頼んだ|よろしく|どうぞ|了解|承認|やって|進めて|ゴー|go|"
    r"です|します|ください|ね|よ)+", re.IGNORECASE)
_YES_FILLER = re.compile(r"(?:です|します|ください|ね|よ)+")
_ASKS_SEND = re.compile(
    r"(?:送って|送信して|返信して|返して|投稿して)(?:も)?(?:いい|良い|よい|よろしい|大丈夫|OK)(?:です|でしょう)?か?$|"
    r"(?:送り|送信し|返信し|投稿し)(?:ます|ましょう)か$", re.IGNORECASE)
_MARKER = re.compile(r"\[送信案: ([\w-]+)\]")


def _asks_only_send(text: str) -> bool:
    """その返事の問いが「送っていいですか」だけか。別の問いが混ざれば「うん」がどちらへの返事か決められない。"""
    # リンク先やURLの中の「?」は問いではない（/message-preview?proposal=… を別の問いと数えて「うん」を断った）
    plain = re.sub(r"\]\([^)]*\)|https?://[^\s)）」]+", "", _MARKER.sub("", text or ""))
    plain = re.sub(r"「[^」]*」|『[^』]*』", "", plain).replace("*", "")
    asked = [_norm(q) for q in re.findall(r"([^。！!？?\n]*)[？?]", plain)]
    return bool(asked) and all(_ASKS_SEND.search(q) for q in asked)


def check_answer(
    *,
    approval: str,
    owner_messages: list[Dict[str, Any]],
    answer: Optional[Dict[str, Any]],
    before: list[Dict[str, Any]],
    last_card_id: str,
    proposal: Optional[Dict[str, Any]],
    used_after: bool = False,
) -> Dict[str, Any]:
    """ダンの「送っていいですか？」への「うん」を、その下書きを送る許可として確かめる。

    2026-12-25: 「この文面と請求書を送っていいですか？」への「うん」を、返事の言葉だけを見て断り、もう一度聞いた。
    何への返事かは直前の問いで決まるので、問いと返事を組で見る。
    owner_messages は本人の発言（新しい順）、answer はその中の返事、before は返事より前の全員の発言（新しい順）、
    last_card_id は返事より前に最後に出した送信案。
    """
    no = {"ok": False, "basis": "", "reason": ""}
    pid = (proposal or {}).get("id")
    if not pid or not answer or not is_yes(answer.get("content") or "") \
            or _bare(approval) != _bare(answer.get("content") or ""):
        return no
    turn = []
    for row in before:
        if row.get("sender_type") != "ai":
            break
        turn.append(row)
    # 送信案カードだけの行は飛ばし、返事のすぐ前にあるダンの文を問いとして読む（間に別の知らせがあれば通さない）
    question = next((r for r in turn if _MARKER.sub("", r.get("content") or "").strip()), None)
    if not question or not _asks_only_send(question.get("content") or ""):
        return dict(no, reason=(
            f"「{approval.strip()[:40]}」のすぐ前に、送ってよいかだけを聞いた問いがありません。"
            "送らずに、カードのまま本人に送ってよいか聞くこと。"))
    cards = {i for r in turn for i in _MARKER.findall(r.get("content") or "")}
    if last_card_id != pid or cards - {pid}:
        return dict(no, reason="その問いがどの送信案のことか、1つに決まりません。送らずに、どれを送るか本人に聞くこと。")
    asked_at, updated = _ts(question.get("created_at")), _ts((proposal or {}).get("updated_at"))
    if not asked_at or not updated or updated > asked_at:
        return dict(no, reason=(
            "送ってよいか聞いた後に、この下書きの中身が変わっています。変わった所を短く見せて、改めて聞くこと。"))
    at = _ts(answer.get("created_at"))
    newest = _ts((owner_messages[0] if owner_messages else {}).get("created_at"))
    if not at or not newest or (newest - at).total_seconds() > PRIOR_WINDOW_HOURS * 3600:
        return dict(no, reason="その返事から時間がたっています。送らずに、本人に送ってよいか聞くこと。")
    for later in owner_messages:
        later_at = _ts(later.get("created_at"))
        words = later.get("content") or ""
        if later_at and later_at > at and (_NEG_WORDS.search(words) or _HOLD_WORDS.search(words)):
            return dict(no, reason=(
                "本人が送ってよいと答えた後の発言に、止める・待つ・取り消す意味の言葉があります。"
                "送らずに、本人に送ってよいか聞くこと。"))
    if used_after:
        return dict(no, reason=(
            "その返事の後に、ダンがもう別の送信をしています。1つの許可は1つの送信にだけ効きます。"
            "送らずに、本人に送ってよいか聞くこと。"))
    return {"ok": True, "basis": "owner_answer", "message_id": answer.get("id"),
            "reason": "送ってよいか聞いた問いに、本人がはいと答えた"}


def is_yes(text: str) -> bool:
    bare = _bare(text)
    return bool(_YES.fullmatch(bare)) and not _YES_FILLER.fullmatch(bare)


def _answer_result(approval, room_id, user_id, proposal, recent):
    """approval と全文が同じ「うん」等の発言の前後を読み、check_answer に渡す。該当が無ければ None。"""
    if not is_yes(approval):
        return None
    answer = next((m for m in recent if _bare(m.get("content") or "") == _bare(approval)), None)
    if not answer or not (proposal or {}).get("id"):
        return None
    from app.services.supabase_client import get_supabase_client
    sb = get_supabase_client().client
    at = answer["created_at"]
    before = (sb.table("chat_messages").select("content,sender_type,created_at").eq("room_id", room_id)
              .lt("created_at", at).order("created_at", desc=True).limit(20).execute()).data or []
    shown = (sb.table("chat_messages").select("content").eq("room_id", room_id).eq("sender_type", "ai")
             .lt("created_at", at).like("content", "%[送信案: %").order("created_at", desc=True)
             .limit(1).execute()).data or []
    ids = _MARKER.findall(shown[0]["content"]) if shown else []
    others = (sb.table("dan_proposals").select("id,status,action_data")
              .eq("source_room_id", room_id).eq("type", "outbound").eq("user_id", user_id)
              .in_("status", ["sent", "sending"]).gt("updated_at", at).limit(20).execute()).data or []
    used = any(o["id"] != proposal["id"] and (o["status"] == "sending"
               or (o.get("action_data") or {}).get("sent_by") == "dan") for o in others)
    return check_answer(approval=approval, owner_messages=recent, answer=answer, before=before,
                        last_card_id=ids[-1] if len(set(ids)) == 1 else "", proposal=proposal, used_after=used)


def judge_window(
    *, approval: str, owner_messages: list[Dict[str, Any]], proposal: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """会話の流れで読んでよい許可の発言。言葉の読み方と関係なく断る条件に当たれば None。

    owner_messages は新しい順。本人の発言に無い言葉、時間のたった発言、止める言葉、後で変わった下書きは、
    モデルの読みに任せない。
    """
    quote = _bare(approval)
    if len(quote) < 2 or not (proposal or {}).get("id") or proposal.get("status") != "pending":
        return None
    newest = _ts((owner_messages[0] if owner_messages else {}).get("created_at"))
    index = next((i for i, m in enumerate(owner_messages) if quote in _bare(m.get("content") or "")), None)
    if index is None:
        return None
    said = owner_messages[index]
    at, updated = _ts(said.get("created_at")), _ts(proposal.get("updated_at"))
    if not at or not newest or not updated or updated > at \
            or (newest - at).total_seconds() > PRIOR_WINDOW_HOURS * 3600:
        return None
    if _NEG_WORDS.search(said.get("content") or ""):
        return None
    for later in owner_messages[:index]:
        words = later.get("content") or ""
        if _NEG_WORDS.search(words) or _HOLD_WORDS.search(words):
            return None
    return said


def read_verdict(raw: Optional[str]) -> Dict[str, Any]:
    """確認役の答え。読めない時は許可にしない。"""
    try:
        data = json.loads(re.search(r"\{.*\}", raw or "", re.S).group(0))
    except Exception:
        return {"allowed": False, "reason": ""}
    if not isinstance(data, dict) or data.get("allowed") is not True:
        return {"allowed": False, "reason": str((data or {}).get("reason") or "") if isinstance(data, dict) else ""}
    return {"allowed": True, "reason": str(data.get("reason") or "")}


def _judge(approval, room_id, user_id, proposal, recent):
    """言葉の決まりで決まらない時、会話の流れを読んで決める。対象外なら None。"""
    said = judge_window(approval=approval, owner_messages=recent, proposal=proposal)
    if not said:
        return None
    from app.agent.cli_runner import run_oneshot_cli
    from app.services import prompt_store
    from app.services.supabase_client import get_supabase_client
    sb = get_supabase_client().client
    others = (sb.table("dan_proposals").select("id,status,action_data")
              .eq("source_room_id", room_id).eq("type", "outbound").eq("user_id", user_id)
              .in_("status", ["sent", "sending"]).gt("updated_at", said["created_at"]).limit(20).execute()).data or []
    if any(o["id"] != proposal["id"] and (o["status"] == "sending"
           or (o.get("action_data") or {}).get("sent_by") == "dan") for o in others):
        return None
    cols = "id,content,sender_type,sender_id,created_at"
    before = (sb.table("chat_messages").select(cols).eq("room_id", room_id).lte("created_at", said["created_at"])
              .order("created_at", desc=True).limit(8).execute()).data or []
    after = (sb.table("chat_messages").select(cols).eq("room_id", room_id).gt("created_at", said["created_at"])
             .order("created_at").limit(31).execute()).data or []
    if len(after) > 30:
        return None
    def who(row):
        if row.get("sender_type") == "ai":
            return "ダン"
        return "本人" if row.get("sender_type") == "human" and row.get("sender_id") == user_id else "本人以外"
    ad = proposal.get("action_data") or {}
    facts = {
        "会話": [{"話し手": who(r), "時刻": r.get("created_at"), "発言": (r.get("content") or "")[-3000:],
                **({"確かめる発言": True} if r.get("id") == said.get("id") else {})} for r in before[::-1] + after],
        "送信案": {"id": proposal["id"], "宛先": ad.get("to_name") or ad.get("to"), "手段": ad.get("channel"),
                "件名": ad.get("subject"), "本文": (proposal.get("content") or "")[:3000]},
    }
    raw = run_oneshot_cli(prompt_store.text("work/send-permission") + "\n" + json.dumps(facts, ensure_ascii=False),
                          "sonnet", 60)
    verdict = read_verdict(raw)
    if verdict["allowed"]:
        return {"ok": True, "basis": "conversation", "message_id": said.get("id"), "reason": verdict["reason"]}
    return {"ok": False, "basis": "", "reason": verdict["reason"]}


def review_prior(approval, proposal, owner, context, later, receipt):
    """Revalidate an identified instruction against the draft visible at the time."""
    denied = {"ok": False, "basis": "", "reason": "この返信案への元の指示、または承認時の条件を照合できません。"}
    references = re.findall(r"\[送信案: ([\w-]+)\]|/message-preview\?proposal=([\w-]+)", context)
    ids = {a or b for a, b in references}
    if ids != {proposal.get("id")} or proposal.get("status") != "pending":
        return denied
    at = _ts(owner.get("created_at"))
    updated = _ts(proposal.get("updated_at"))
    if not at or not updated or updated > at:
        return denied
    # A fragment of a quotation or conditional question cannot be carried forward.
    sentences = [part.strip() for part in re.split(r"[。！!\n]", owner["content"])]
    directive = approval.strip().rstrip("。！!")
    if directive not in sentences or not re.search(
            r"(?:して|送って|送っといて|返して|送付して|出して)(?:ください|下さい|おいて)?$|お願いします$", directive):
        return denied
    original = check(approval=approval, latest_owner_message=owner, proposal=proposal, watch_notes=[])
    if not original["ok"]:
        return original
    for row in later:
        words = row.get("content") or ""
        if row.get("sender_type", "human") == "human" and (
                _NEG_WORDS.search(words) or re.search(r"保留|撤回|取り消|取消|送信中止|送信停止|やめて|やっぱり待", words)):
            return dict(denied, reason="元の指示の後に保留・取り消しの可能性がある発言があります。")
    evidence = [owner, approval, context, proposal, later]
    token = hashlib.sha256(json.dumps(evidence, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
    if receipt != token:
        return dict(denied, review_token=token, original=owner, context=context, subsequent=later,
                    draft={"body": proposal.get("content"), "delivery": proposal.get("action_data")},
                    reason="元の指示とその後の会話を読み、取り消し・変更・新着連絡・添付や期限の変化を実際の相手先でも確認すること。条件が同じ時だけ review_token を渡してください。")
    return {"ok": True, "basis": "reviewed_owner_message", "reason": "同じ送信案と本人の元の指示を照合しました。"}


def _prior(sb, room_id, user_id, proposal, owner_id, approval, receipt):
    owner = (sb.table("chat_messages").select("id,content,created_at").eq("id", owner_id)
             .eq("room_id", room_id).eq("sender_type", "human").eq("sender_id", user_id).limit(1).execute()).data
    if not owner or not proposal or not proposal.get("id"):
        return {"ok": False, "reason": "本人の元の指示または送信案がありません。"}
    owner = owner[0]
    before = (sb.table("chat_messages").select("content,sender_type,created_at").eq("room_id", room_id)
              .lt("created_at", owner["created_at"]).order("created_at", desc=True).limit(1).execute()).data
    context = ""
    updated = _ts(proposal.get("updated_at"))
    if before and updated and before[0]["sender_type"] == "ai" and _ts(before[0]["created_at"]) >= updated:
        context = before[0]["content"]
    source = proposal["source_room_id"]
    # Older messages linked to the room containing the card, not the card itself.
    linked_rooms = set(re.findall(r"/chat/([\w-]+)", context))
    if linked_rooms == {source}:
        cards = (sb.table("dan_proposals").select("id").eq("source_room_id", source)
                 .eq("type", "outbound").eq("user_id", user_id)
                 .lte("created_at", before[0]["created_at"]).limit(2).execute()).data
        if cards == [{"id": proposal["id"]}]:
            context += "\n[送信案: " + proposal["id"] + "]"
    later = (sb.table("chat_messages").select("id,room_id,sender_type,content,created_at")
             .in_("room_id", sorted({source, room_id})).gt("created_at", owner["created_at"])
             .order("created_at").order("id").limit(101).execute()).data
    if len(later) > 100:
        return {"ok": False, "reason": "承認後の会話が多く、変更の有無を一度に照合できません。"}
    return review_prior(approval, proposal, owner, context, later, receipt)


def _used_elsewhere(sb, room_id, user_id, proposal, rows, approval, *, voice_job_id=None) -> bool:
    """前の発言の許可を使う時だけ: その発言の後に、ダンが別の送信案を送った（送信中にした）か。"""
    quote = _norm(approval)
    if not rows or len(quote) < 2 or quote in _norm(rows[0].get("content") or ""):
        return False
    m = next((r for r in rows[1:] if quote in _norm(r.get("content") or "")), None)
    if not m:
        return False
    others = (sb.table("dan_proposals").select("id,status,action_data,updated_at")
              .eq("source_room_id", room_id).eq("type", "outbound").eq("user_id", user_id)
              .in_("status", ["sent", "sending"]).gt("updated_at", m["created_at"])
              .limit(20).execute()).data or []
    pid = (proposal or {}).get("id")
    return any(o["id"] != pid
               and not (voice_job_id and (o.get("action_data") or {}).get("voice_job_id") == voice_job_id)
               and (o["status"] == "sending" or (o.get("action_data") or {}).get("sent_by") == "dan")
               for o in others)


def _voice_approval(sb, job, room_id, proposal, approval, rows):
    """Only a request spoken in this handoff can authorize an already displayed card."""
    from app.services.outbound_message_service import card_marker

    denied = {"ok": False, "basis": "", "reason": "この通話で、表示済みの案への送信指示を確認できません。"}
    instruction = _norm((job.get("draft_context") or {}).get("instruction"))
    quote = _norm(approval)
    if not quote or quote not in instruction or not proposal or not proposal.get("id"):
        return denied
    approved = next((m for m in rows if quote in _norm(m.get("content"))), None)
    if not approved:
        return denied
    words = _norm(approved["content"]).removeprefix("🎙").lstrip("\ufe0f")
    if (not words or words not in instruction or _HOLD_WORDS.search(words)
            or re.search(r"送信しない|送るのやめ|送信しなくて|送らず|送信しちゃだめ|送信しちゃダメ", words)
            or not re.search(r"(?:送って|送っておいて|送っといて|送信して|送信しといて|返信して|送付して|"
                             r"送信お願い(?:します)?|送れ|送信しろ)(?:ください|下さい)?[ねよ]?[。！!]*$", words)):
        return denied
    # An explicit addressee overrides whichever card happened to be open.
    names = re.findall(r"([一-龯ァ-ヶA-Za-z0-9]{2,16})(?:さん|様)(?:に|へ|宛)", words)
    ad = proposal.get("action_data") or {}
    target = _norm(ad.get("to_name") or ad.get("to"))
    if len(names) == 1 and not re.search(r"(?:さん|様)(?:と|、|にも)", words) and not target.startswith(names[0]):
        return denied
    at = _ts(approved.get("created_at"))
    issued = _ts(job.get("created_at"))
    created, edited = _ts(proposal.get("created_at")), _ts(proposal.get("updated_at"))
    if not (at and issued and created and edited and created <= edited <= at <= issued
            and (issued - at).total_seconds() <= PRIOR_WINDOW_HOURS * 3600):
        return denied
    shown = (sb.table("chat_messages").select("created_at").eq("room_id", room_id)
             .eq("sender_type", "ai").eq("content", card_marker(proposal["id"])).limit(1).execute()).data
    if not shown or not (created <= _ts(shown[0]["created_at"]) <= at):
        return denied
    # A delivery-status question is neither permission nor a cancellation.
    # Keep all other clauses, including a hold in the same utterance, intact.
    index = rows.index(approved)
    later = [dict(r, content=re.sub(r"送って(?:い)?ない人(?:が|は)?(?:いる|いますか)[?？]",
                                    "", r.get("content") or "")) for r in rows[:index]]
    used = _used_elsewhere(sb, room_id, job["user_id"], proposal, rows, approval, voice_job_id=job.get("id"))
    return check_recent(approval=approval, owner_messages=later + rows[index:], watch_notes=[],
                        proposal=proposal, used_elsewhere=used)


async def authorize(
    *, approval: str, room_id: str, user_id: str, proposal: Optional[Dict[str, Any]],
    owner_message_id: str = "", review_token: str = "",
    voice_job: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """DB から材料を読んで check する。読めない時は通さない（送らない側に倒す）。"""
    import asyncio

    def _load():
        from app.services.supabase_client import get_supabase_client
        from app.services import followups
        sb = get_supabase_client().client
        if owner_message_id and not voice_job:
            return _prior(sb, room_id, user_id, proposal, owner_message_id, approval, review_token)
        rows = (sb.table("chat_messages").select("id,content,created_at")
                .eq("room_id", room_id).eq("sender_type", "human").eq("sender_id", user_id)
                .order("created_at", desc=True).limit(PRIOR_WINDOW_MESSAGES).execute()).data or []
        if voice_job:
            return _voice_approval(sb, voice_job, room_id, proposal, approval, rows)
        notes = [w.get("plain_note") or "" for w in followups.list_watches(room_id)]
        return rows, notes, _used_elsewhere(sb, room_id, user_id, proposal, rows, approval)

    try:
        loaded = await asyncio.to_thread(_load)
        if owner_message_id or voice_job:
            return loaded
        recent, notes, used = loaded
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "basis": "", "reason": f"本人の発言を読めず、送る許可を確かめられません（{e}）。送らないこと。"}

    autonomy = None
    ad = (proposal or {}).get("action_data") or {}
    crid = ((ad.get("reply_to") or {}).get("collab_room_id")) or ad.get("collab_room_id")
    if ad.get("channel") == "collab" and crid:
        try:
            from app.services.collab_service import CollabService
            room = await CollabService().get_room(crid)
            autonomy = ((room or {}).get("ai_assist_config") or {}).get("autonomy")
        except Exception:
            autonomy = None
    result = await _by_rules(approval, room_id, user_id, proposal, recent, notes, autonomy, used)
    if result["ok"]:
        return result
    try:
        judged = await asyncio.to_thread(_judge, approval, room_id, user_id, proposal, recent)
    except Exception as e:  # noqa: BLE001
        logger.warning("send permission judge failed: %s", e)
        judged = None
    if not judged:
        return result
    logger.info("send permission judged: proposal=%s ok=%s %s", (proposal or {}).get("id"), judged["ok"], judged["reason"])
    if judged["ok"]:
        return judged
    return dict(result, reason=result["reason"] + (f"（会話の流れの読み: {judged['reason']}）" if judged["reason"] else ""))


async def _by_rules(approval, room_id, user_id, proposal, recent, notes, autonomy, used):
    """決まった言葉・問いと返事・録画の言葉で決まる分。"""
    import asyncio

    result = check_recent(approval=approval, owner_messages=recent, watch_notes=notes,
                          proposal=proposal, collab_autonomy=autonomy, used_elsewhere=used)
    if not result["ok"]:
        try:
            answered = await asyncio.to_thread(_answer_result, approval, room_id, user_id, proposal, recent)
        except Exception as e:  # noqa: BLE001
            return dict(result, reason=f"問いと返事を読めず、送る許可を確かめられません（{e}）。送らないこと。")
        if answered and (answered["ok"] or answered["reason"]):
            return answered
    if result["ok"] or any(_norm(approval) in _norm(m.get("content") or "") for m in recent):
        return result
    # チャットの文字に無い言葉は、本人が貼った自分の録画（Loom）の中を探す
    try:
        heard = await asyncio.to_thread(_recording_result, approval, room_id, user_id, proposal, recent)
    except Exception as e:  # noqa: BLE001
        return dict(result, reason=result["reason"] + f"（本人が貼った録画の言葉も読めませんでした: {e}）")
    if heard is None:
        return result
    return heard if heard["ok"] or heard["reason"] else result


def _recording_result(approval, room_id, user_id, proposal, recent):
    """本人の最近の発言に貼られた録画を聞き取り、check_recording に渡す。録画が無ければ None。"""
    from app.services import owner_recordings
    newest_at = _ts((recent[0] if recent else {}).get("created_at"))
    window = [m for m in recent
              if not newest_at or not _ts(m.get("created_at"))
              or (newest_at - _ts(m.get("created_at"))).total_seconds() <= PRIOR_WINDOW_HOURS * 3600]
    transcripts = {}
    for m in window:
        ids = owner_recordings.loom_ids(m.get("content") or "")
        if ids:
            transcripts[m["id"]] = "\n".join(owner_recordings.loom_text(i) for i in ids)
    if not transcripts:
        return None
    used_after = {}
    from app.services.supabase_client import get_supabase_client
    sb = get_supabase_client().client
    pid = (proposal or {}).get("id")
    for mid in transcripts:
        at = next(m["created_at"] for m in window if m["id"] == mid)
        others = (sb.table("dan_proposals").select("id,status,action_data")
                  .eq("source_room_id", room_id).eq("type", "outbound").eq("user_id", user_id)
                  .in_("status", ["sent", "sending"]).gt("updated_at", at).limit(20).execute()).data or []
        used_after[mid] = any(o["id"] != pid and (o["status"] == "sending" or (o.get("action_data") or {}).get("sent_by") == "dan")
                              for o in others)
    r = check_recording(approval=approval, owner_messages=window, transcripts=transcripts,
                        proposal=proposal, used_after=used_after)
    if not r["ok"] and not r["reason"]:
        said = [e for t in transcripts.values() for e in recording_excerpts(t)][:6]
        r["reason"] = ("approval の言葉が、本人のチャットの発言にも、本人が貼った録画（Loom）の聞き取りにもありません。"
                       + ("録画の中で送る話をしている所: " + " / ".join(f"「…{e}…」" for e in said)
                          + "。この中に本人の許可があれば、その部分をそのまま approval に写して送り直すこと。" if said else "")
                       + "許可が無ければ、送らずに本人に送ってよいか聞くこと。")
    return r
