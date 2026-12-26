"""返事の本文から、頭に付いた途中の独り言を外す（2026-10-24）。

本番の確認で「尼崎駅の近くで今日やってるカフェを3つ調べて」への返事の頭に、モデルが最後の道具の後に書いた
英語の独り言（「All three verified against official store pages for today ... so I dropped it.」）が1段落
残り、その後に日本語の返事が続いた。作業中の文は画面で隠している（frontend/src/lib/chat-shapes/live-line.ts）が、
終わった後に保存される本文には残っていた。指示（「作業の途中で文を書かない」）だけでは止まらないので、保存の手前で外す。

外すのは次の全部が揃う時だけ:
- 本人の言葉が日本語（英語で話しかけられた時は何も外さない）。
- 返事の先頭から続く、英語が主の普通の文の段落（コード・引用・表・箇条書き・見出し・添付の印は文ではないので外さない）。
- その段落の後に、日本語が主の普通の文の段落が来る（返事の本体が日本語）。

文の言語の決め方は live-line.ts の isJapaneseSentence と同じ（日本語の字が2つ以上で、英字が日本語の字の3倍を超えない）。
どのモデルの経路も cli_runner._save_ai_message_sync の手前でこれを通す（PC・スマホ・開発室は同じ保存済みの本文と
blocks を描くので、ここで直せば全部そろう）。
"""
from __future__ import annotations

import re
from typing import Any, List, Optional

_JA_CHAR = re.compile(r"[぀-ヿ㐀-鿿ｦ-ﾝ]")
_LATIN_CHAR = re.compile(r"[A-Za-z]")
# 本人の言葉を包みから取り出す（内側の包みから。cli_runner._wrap_latest_user_message と codex_runner.wrap_turn_content）
_USER_WRAPPERS = ("latest_user_message", "user_request")
# 文ではない段落の書き出し（コード・引用・表・箇条書き・見出し・添付の印・部品）
_NOT_PROSE_START = re.compile(r"^\s*(?:```|~~~|>|\||[-*+]\s|\d+[.)]\s|#|\[添付|<)")


def _plain(text: str) -> str:
    t = re.sub(r"`[^`]*`", " ", text)
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", " ", t)
    return t


def is_japanese(text: str) -> bool:
    """日本語が主の文か（live-line.ts の isJapaneseSentence と同じ決まり）"""
    t = _plain(text or "")
    ja = len(_JA_CHAR.findall(t))
    latin = len(_LATIN_CHAR.findall(t))
    return ja >= 2 and latin <= ja * 3


def _is_english_prose(paragraph: str) -> bool:
    if _NOT_PROSE_START.match(paragraph) or "```" in paragraph:
        return False
    t = _plain(paragraph)
    ja = len(_JA_CHAR.findall(t))
    latin = len(_LATIN_CHAR.findall(t))
    return latin >= 12 and latin > ja * 3


def _is_japanese_prose(paragraph: str) -> bool:
    return not _NOT_PROSE_START.match(paragraph) and is_japanese(paragraph)


def user_speaks_japanese(user_text: Optional[str]) -> bool:
    """本人の言葉が日本語か。ダンが付けた包みがあれば、中の本人の言葉だけで決める。"""
    s = user_text or ""
    for tag in _USER_WRAPPERS:
        # 最後の開きの印から。指示文の中に印の名前が書かれていても、本物の包みは一番後ろにある
        start = s.rfind(f"<{tag}>")
        if start < 0:
            continue
        inner = s[start + len(tag) + 2:]
        end = inner.find(f"</{tag}>")
        s = inner if end < 0 else inner[:end]
        break
    return is_japanese(s)


def drop_foreign_preamble(text: str, user_text: Optional[str]) -> str:
    """本人が日本語で話していて、返事の本体が日本語なら、頭に付いた英語の独り言の段落を外す。それ以外はそのまま。"""
    if not text or not user_speaks_japanese(user_text):
        return text
    paragraphs = re.split(r"\n\s*\n", text.lstrip())
    i = 0
    while i < len(paragraphs) and _is_english_prose(paragraphs[i]):
        i += 1
    if i == 0 or i >= len(paragraphs) or not _is_japanese_prose(paragraphs[i]):
        return text
    rest = text.lstrip()
    for _ in range(i):
        rest = re.split(r"\n\s*\n", rest, maxsplit=1)[1]
    return rest.lstrip("\n")


def tidy_reply(text: str, blocks: Optional[List[Any]], user_text: Optional[str]) -> tuple[str, Optional[List[Any]]]:
    """保存する本文と、画面（スマホは blocks から描く）の文のブロックの両方に同じ決まりを当てる。"""
    text = drop_foreign_preamble(text, user_text)
    if blocks:
        blocks = [
            {**b, "text": drop_foreign_preamble(b.get("text", ""), user_text)}
            if isinstance(b, dict) and b.get("type") == "text"
            else b
            for b in blocks
        ]
    return text, blocks


# 「本人に伝えることは無い」の印（2026-10-25）。見張りや付箋の部屋どうしの連絡で起こされたダンは、伝える新しいことが
# 無ければこの印だけを返す。今までは保存した後で app/services/followup_poller.py が消していたので、消すまでの間に画面と
# 通知に「WATCH_NO_CHANGE」が出た（本人「そのWATCH_NO_CHANGEもいらん」）。印の返事は、どの経路でも保存しない。
SILENT_MARKS = ("WATCH_NO_CHANGE",)
# 印を包むだけの飾り（コードの囲み・太字）。中身が印と完全に同じ時だけ「印だけ」と見る。印について話す普通の返事
# （「『WATCH_NO_CHANGE』は表示されなくなりました」）は捨てない（10-25 確かめたダンの指摘）。
_WRAP = re.compile(r"^(?:```[\w-]*\s*|`+|\*+|_+)?\s*(.*?)\s*(?:```|`+|\*+|_+)?$", re.S)


def is_silent_reply(text: Optional[str]) -> bool:
    """本人に何も見せない返事か。前後の空白・改行と、印を包む飾りを除いて、本文が印と完全に同じ時だけ。"""
    t = (text or "").strip()
    if not t:
        return False
    m = _WRAP.match(t)
    inner = (m.group(1) if m else t).strip()
    if inner in SILENT_MARKS:
        return True
    # 印の前に「新しい物はありませんでした」などの前置きを書き、最後に印を置いた返事。前置きごと本人の部屋に出て、
    # 見張りの「変化なし」が何度も届いた（2026-12-05 本人「そんな報告いらないんだけどなんなん？」）。印で終わる返事は、
    # 伝えることが無いと決めた返事なので、前置きも含めて出さない。印の後ろに文が続く返事は今までどおり普通の返事。
    tail = re.sub(r"[\s*`~_。．.!！]+$", "", inner)
    return any(re.search(r"(?:^|[\s。．.!！:：、—*`~-])" + re.escape(mk) + r"$", tail) for mk in SILENT_MARKS)


# 👍だけの返事は、本人の直前の発言に押す受領のスタンプとして描く（frontend の project-chat-panel.tsx）。本人の発言に答えて
# いない番（並行作業の結果・GitHub の知らせ・見張りなど、裏の知らせで起こされた番）の👍は、画面ではダン自身の発言の
# 下に付いて「自分の発言にいいね」に見えた（2026-11-24 本人「何で自分の発言にいいねしてんの？」）。そういう番の👍は
# 伝えることが無いのと同じなので保存しない。
REACTION_MARK = "👍"


def is_reaction(text: Optional[str]) -> bool:
    return (text or "").strip() == REACTION_MARK


def is_stray_reaction(text: Optional[str], last_sender_type: Optional[str]) -> bool:
    """👍だけの返事で、部屋の最後の発言が本人のもの（human）ではない（押す先が無い）か。送り手が読めない時は判断しない。"""
    return is_reaction(text) and bool(last_sender_type) and last_sender_type not in ("human", "user")


# 「前に書いた返事のままでよい」の印（2026-11-09）。終わり際の関所（scripts/hook_*.py の Stop hook）に止められた後に
# 書いた文が、本人に届く返事の全部になる（Claude の result も Codex の最後の agent_message も最後の文だけ）。
# 11/9 17:55、関所の取り違えに「上の返事のままにします」とだけ答え、その一言がエディターの調べ結果の返事の代わりに
# 保存された。関所に止められて返事を変えない時は、この印だけを書く。保存の手前で、印の前に書いた最後の返事に戻す。
KEEP_MARK = "REPLY_UNCHANGED"


class _Interim(str):
    """道具を使う前に書いた途中の文（「〜を確かめます」）。返事としては終わっていない。"""


def mark_interim(parts: Optional[List[str]]) -> None:
    """道具が使われた時に呼ぶ。直前の文は返事の終わりではなく途中の文だったと印を付ける。
    12/26、関所に3回止められた間の「確認を走らせます」が、印で戻す「最後の返事」に選ばれ、質問への答えの代わりに
    本人へ届いた。どのモデルの経路も、道具の呼び出しでこれを通す。"""
    if parts and not is_marker_only(parts[-1]):
        parts[-1] = _Interim(parts[-1])


def _inner(text: Optional[str]) -> str:
    t = (text or "").strip()
    m = _WRAP.match(t)
    return (m.group(1) if m else t).strip()


def is_keep_reply(text: Optional[str]) -> bool:
    """本文が「前の返事のまま」の印だけか（印を包む飾りは除く）。"""
    return _inner(text) == KEEP_MARK


def is_marker_only(text: Optional[str]) -> bool:
    """画面へ流さない印だけの文か（伝えることは無い・前の返事のまま）。"""
    return is_silent_reply(text) or is_keep_reply(text)


def resolve_reply(text: Optional[str], parts: Optional[List[str]]) -> str:
    """本文が「前の返事のまま」の印なら、印の前に書いた最後の返事に戻す。前に返事が無ければ「伝えることは無い」の印。
    それ以外はそのまま。どのモデルの経路も、保存と画面への result の手前でこれを通す。"""
    if not is_keep_reply(text):
        return text or ""
    # 返事として書き終えた文を先に探す。1つも無い時だけ、道具の前に書いた途中の文から選ぶ
    written = list(reversed(parts or []))
    for part in [p for p in written if not isinstance(p, _Interim)] + [p for p in written if isinstance(p, _Interim)]:
        if part and part.strip() and not is_marker_only(part):
            # 印が前の文の末尾に続けて書かれた時（同じ文の塊）も、印の行は落とす
            return re.sub(r"\n*\s*`*\*?" + KEEP_MARK + r"\*?`*\s*$", "", part).rstrip() or part
    return SILENT_MARKS[0]


def already_answered(owner_reply: Optional[str]) -> str:
    """カードと一緒に本人への回答を届けた時、道具の結果に添える一文。これが無いと、最後の返事でも同じ回答を書き、
    本人に同じ話が2回届く（2026-12-25 本人「なんでお前2回同じことを返信してくるん」）。"""
    if not (owner_reply or "").strip():
        return ""
    # 最後の返事を印だけ（何も出さない）にすると、通知も鳴らない。問いの1文を最後の返事にする。
    return ("本人への回答（owner_reply）はカードと一緒にもう本人のチャットに届いた。最後の返事で同じ説明・要約を"
            "繰り返さない。最後の返事は、このカードで進めてよいかを聞く1文だけにする。"
            "届いた回答に無い新しいことや訂正がある時だけ、それを足す。")
