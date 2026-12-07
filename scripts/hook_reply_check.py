# -*- coding: utf-8 -*-
"""Stop hook: みきさんへの返事に、言わない約束の書き方が入っていたら、一度だけ止めて書き直させる（2026-10-27）。

みきさんが叱った返事（10/16〜10/27 の19件）と叱られなかった返事（40件）、ダンの過去1週間の返事（1,040件）を
採点して作った。点検に入れたのは、言葉で確実に見つけられて、誤って止めることが少ない型だけ:
  - 英語の返事（10/22〜10/25 に並行作業の報告が23件、丸ごと英語で届いた）
  - 終わっていないことの途中の知らせ（「終わったら知らせます」「入れ替わったら効きます」「結果を足します」）
  - 試験の件数や通った報告（「試験は117個すべて通りました」）
  - PR・コミット・マージなど開発の手続き（みきさんが同じ言葉を使っていれば止めない）
  - 仕組みの中の呼び名（作る役・確かめ役・WATCH_NO_CHANGE など。返事が WATCH_NO_CHANGE だけの時は止めない）
SOUL.md の話し方は文章の決まりで、これは返事を出す直前の点検。主語が無い・本筋の答えが先に無い・何の件か無い、は
AI の判定が当たらなかった（2つのAIの一致 69〜85%、叱られた返事を見つけたのは半分）ので点検にしていない。
本人「意味分からん難しい話を長々されるのは困る」（10/25）、「WATCH_NO_CHANGE もいらん」（10/25）。

止めると、その後に書いた文だけが本人に届く返事になる（hook_artifact_verify_gate.py と同じ）。なので「直した返事の
全部をもう一度書く」よう案内する。同じ返事で止めるのは1回だけ（stop_hook_active の時は止めない）。
exit 0 = 通す / stdout に {"decision":"block","reason":…} = 続けさせる（Claude と Codex で同じ形）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from app.agent.reply_text import is_keep_reply, is_silent_reply, resolve_reply
from reply_continuation import backed, clauses

STORE = Path(os.environ.get("DAN_REPLY_CHECK_DIR") or (ROOT / ".data" / "reply_check"))
QUIET = "WATCH_NO_CHANGE"


def strip(text: str) -> str:
    """部品・コード・リンク先・添付・メールアドレスを外した、本人が読む文の部分。"""
    t = re.sub(r"```.*?```", " ", text or "", flags=re.S)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+|\S+@\S+\.\w+", " ", t)
    t = re.sub(r"\[添付[^\]]*\]", " ", t)
    t = re.sub(r"\*\*【[^】]*】\*\*", " ", t)
    return t


def english_ratio(t: str) -> float:
    a = len(re.findall(r"[A-Za-z]", t))
    j = len(re.findall(r"[぀-ヿ一-鿿]", t))
    return a / (a + j + 1)


RULES = [
    ("interim", "終わっていないことの途中の知らせ",
     re.compile(r"終わ(ったら|り次第)[^。\n]{0,6}(お)?知らせ|済んだら[^。\n]{0,6}(お)?知らせ|まだ効いていません|効くのは次"
                r"|入れ替わ(ったら|るまで)|本体が入れ替わ|反映待ち|結果を足します"), None,
     "「始めます」「直しました」のように今の事実だけを書く。後で知らせることや、効き始めを待っていることは書かない。"),
    ("test-count", "試験の件数や通った報告",
     re.compile(r"(試験|テスト)[^。\n]{0,20}(\d+\s*(件|個|本)|全部|すべて)[^。\n]{0,10}(通|合格)"), r"試験|テスト",
     "ダンが確かめたことは書かない。確かめた結果、みきさんの使い方が変わる所だけを書く。"),
    ("dev-flow", "PR・コミット・マージなど開発の手続き",
     re.compile(r"PR\s?#?\d+|プルリク|コミット(し|を|まで|して|前|済)|マージ(し|済|前|まで)|ブランチ|main を取り込|follow_github"),
     r"PR|プルリク|コミット|マージ|ブランチ|プッシュ|push|main|GitHub",
     "みきさんが聞いていなければ書かない。本番に入れてよいかを聞く時は「本番に入れていいですか」とだけ書く。"),
    ("roles", "仕組みの中の呼び名",
     re.compile(r"作る役|確かめ(る)?役|担当のダン|部屋の担当|worktree|WATCH_[A-Z_]+|\[(artifact_seen|place_shot|place_map)\]"), r"役|担当",
     "みきさんが見て分かる言葉（「作っているダン」「確かめたダン」）にするか、書かない。"),
]


def local_delivery_links(reply: str) -> list[str]:
    """Reject machine addresses used as clickable destinations, not code examples.

    A local path cannot be repaired by prefixing the chat origin. Never copy the
    target automatically: it may be a private file that was not meant to publish.
    """
    from urllib.parse import unquote, urlsplit
    visible = re.sub(r"(?ms)^([`~]{3,})([^\n]*)\n.*?^\1[ \t]*$",
                     lambda m: m.group(0) if m.group(2).strip() == 'openui-lang' else '', reply)
    visible = re.sub(r"`[^`\n]+`", '', visible)
    targets = re.findall(r"!?\[[^\]\n]*\]\(<?([^)>\n]+)>?\)", visible)
    targets += re.findall(r"(?m)^ {0,3}\[[^\]\n]+\]:\s*<?([^>\s]+)", visible)
    targets += re.findall(r'Button\(\s*"[^"\n]*"\s*,\s*"([^"\n]+)"', visible)
    targets += re.findall(r'https?://[^\s<>"\)\]]+', visible)
    bad = []
    for raw in targets:
        value = unquote(raw.strip())
        try:
            parsed = urlsplit(value)
            # External sites can legitimately have /home/ or /Users/ routes.
            path = (parsed.path if parsed.hostname in ('dan.paina.info', 'localhost', '127.0.0.1', '::1') else '') if parsed.scheme in ('http', 'https') else value
            local = parsed.scheme == 'file' or parsed.hostname in ('localhost', '127.0.0.1', '::1')
        except ValueError:
            path, local = value, False
        if local or re.match(r'(?i)^(?:[a-z]:[\\/]|~[\\/]|/(?:Users|home|tmp|private|Volumes|var|opt|etc|mnt)(?:/|$))', path):
            bad.append(raw)
    return list(dict.fromkeys(bad))


# A Stop is the final reply, not a progress message. Match an immediate start
# only when the whole reply is acknowledgement, starting, or promised steps.
START = re.compile(r"(?:^始め|(?:作業|作成|制作|設定|編集|修正|確認|調査)を始め|作り始め|取りかかり|取り掛かり)ま(?:す|した)$"
                   r"|(?:これから|今から)[^。]*(?:作り|作成し|設定し|調べ|確認し|修正し|進め)ます$")
ACK = re.compile(r"^(?:わかりました|分かりました|了解(?:です|しました)?|承知しました|はい|うん)[、,]?")
DEFERRED = re.compile(r"明日|来週|から先|いただければ|もらえれば|たら|次第|(?:承認|許可|返事)(?:後|を待って)")


def start_only(said: str) -> bool:
    started = False
    for sentence in re.split(r"[。！!\n]+", said):
        sentence = ACK.sub("", sentence.strip(), count=1).strip()
        if not sentence:
            continue
        if START.search(sentence):
            if sentence.endswith("ます") and DEFERRED.search(sentence):
                return False
            started = True
        elif not sentence.endswith("ます"):
            return False
    return started


def check(reply: str, ask: str = "") -> list[dict]:
    if re.sub(r"[\s*`~]", "", reply or "") == QUIET:   # 「**WATCH_NO_CHANGE**」なども画面には出ない印
        return []
    body = strip(reply)
    hits = [{"id": "local-delivery-link", "name": "本人の画面で開けない保存場所へのリンク",
             "at": target, "fix": "成果物は公開して本文まで開けるURLへ直す。ファイルはattach_imageで添付する。リンクを消すだけで納品済みにしない。"}
            for target in local_delivery_links(reply)]
    if len(body) > 60 and english_ratio(body) > 0.5:
        hits.append({"id": "english", "name": "英語の返事", "at": body.strip()[:50].replace("\n", " "),
                     "fix": "日本語で書き直す。英語のエラー文は貼らず、何が止まったかと次にどうするかを日本語1文ずつで書く。"})
    said = re.sub(r"「[^「」\n]{0,80}」", "「」", body)   # 決まりの説明で言葉を「」に入れて引いた所は数えない（10/27 点検自身の報告で止まった）
    if start_only(said):
        hits.append({"id": "start-only", "name": "開始の返事だけで作業が終わる", "at": "", "fix": ""})
    for rid, name, rx, allow, fix in RULES:
        m = rx.search(said)
        if not m or (allow and re.search(allow, ask or "")) or (ask and m.group(0) in ask):
            continue
        s, e = max(0, m.start() - 20), min(len(said), m.end() + 20)
        hits.append({"id": rid, "name": name, "at": said[s:e].strip().replace("\n", " "), "fix": fix})
    return hits


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") in ("text", "input_text", "output_text"))
    return ""


def read_turn(path: str) -> tuple[int, str, list[str]]:
    """Read real messages only. Claude also logs API request copies and synthetic hook feedback."""
    start, last, parts = 0, "", []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for number, line in enumerate(f, 1):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                kind = row.get("type")
                if kind not in ("user", "assistant", "response_item") or row.get("isMeta"):
                    continue
                msg = row.get("message") or row.get("payload") or {}
                if not isinstance(msg, dict):
                    continue
                content = msg.get("content")
                t = _text_of(content)
                if not t.strip():
                    continue
                role = msg.get("role") or kind
                if role == "user" and not t.startswith("Stop hook feedback:"):
                    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                        continue
                    start, last, parts = number, t, []
                elif role == "assistant" and msg.get("phase") != "commentary":
                    parts.append(t)
    except OSError:
        pass
    return start, last, parts


def _owner_words(last: str) -> str:
    for tag in ("latest_user_message", "user_request"):   # ダンの包み紙（Claude・Codex）の中の本人の言葉だけ
        found = re.findall(rf"<{tag}>(.*?)</{tag}>", last, flags=re.S)
        if found:
            return found[-1][-4000:]
    return "" if "<runtime_system_context>" in last else last[-4000:]


def owner_words(path: str) -> str:
    return _owner_words(read_turn(path)[1])


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _sentences(text):
    return [s.strip() for s in re.split(r"(?<=。)|\n", text) if s.strip()]


def _fingerprint(sentence):
    return _digest("".join(sentence.split()))


def missing_answer(path: str, turn: int, message: str, ask: str, keeping: bool, blocked: bool) -> bool:
    """Carry facts across the continuation, without storing the owner's text.
    Key the checkpoint to a real user message, including when a session is resumed.
    The continuation can correct facts: ask for a deliberate review in that case."""
    if not path or not turn:
        return False
    record = STORE / ("draft-" + _digest(path) + ".json")
    try:
        state = json.loads(record.read_text())
    except (FileNotFoundError, ValueError):
        state = {}
    if not isinstance(state, dict) or state.get("turn") != turn:
        state = {}
    if blocked:
        if state:
            return False
        facts = [_fingerprint(s) for s in _sentences(message)
                 if not clauses(strip(s)) and not check(s, ask)]
        if not facts:
            return False
        state = {"turn": turn, "facts": facts}
    else:
        if not state or is_silent_reply(message):
            return False
        remaining = set(state["facts"]).difference(map(_fingerprint, _sentences(message)))
        if not remaining:
            return False
        if keeping and state.get("reviewed") == _digest(message):
            # Confirming a deliberate paraphrase/correction is fine. Confirming
            # a reference to an answer the owner never saw still loses that answer.
            refers_to_draft = re.search(r"(?:さっき|先ほど|先程|直前|前述|上記|前の)(?:の)?"
                                        r"(?:返事|回答|説明|報告)?(?:の)?(?:とおり|通り)", message)
            if not refers_to_draft:
                return False
        state["reviewed"] = _digest(message)
    # One small checkpoint per transcript. Atomic replacement also survives a killed hook.
    record.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=record.parent, delete=False) as f:
        json.dump(state, f)
    os.replace(f.name, record)
    return not blocked


def reason(hits: list[dict]) -> str:
    """止めた理由。Codex の橋渡しは理由を600字で切るので、いちばん大事な「全部をもう一度書く」を先に置き、短く保つ。"""
    if any(hit['id'] in ('start-only', 'unsupported-continuation') for hit in hits):
        from app.services import prompt_store
        return prompt_store.sections('chat/complete-reply')['initial'] + '\n' + prompt_store.text('chat/continue-work')
    head = ("[返事の点検] この後に書く文だけがみきさんに届く。下の所を直した返事の全部を、前置きなしでもう一度書いて終えること"
            "（WATCH_NO_CHANGE だけでよい場面なら、それだけ）。みきさんに言わない約束の書き方:\n")
    lines = "\n".join(f"- {h['name']}「{h['at'][:30]}」: {h['fix'][:60]}" for h in hits[:3])
    return (head + lines)[:590]


def blocked_before(session: str, key: str) -> bool:
    STORE.mkdir(parents=True, exist_ok=True)
    f = STORE / (re.sub(r"[^\w-]", "_", session or "unknown")[:80] + ".json")
    try:
        seen = set(json.loads(f.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        seen = set()
    if key in seen:
        return True
    f.write_text(json.dumps(sorted(seen | {key})[-200:]), encoding="utf-8")
    return False


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace") or "{}")
    except ValueError:
        return 0
    if payload.get("hook_event_name") not in (None, "Stop"):
        return 0
    path = payload.get("transcript_path") or ""
    turn, owner, parts = read_turn(path) if path else (0, "", [])
    candidate = payload.get("last_assistant_message") or (parts[-1] if parts else "")
    keeping = is_keep_reply(candidate)
    message = candidate
    if keeping:
        message = resolve_reply(candidate, parts) if parts else ""
    ask = _owner_words(owner)
    hits = check(message, ask)
    continuing = (keeping and not message) or not backed(clauses(strip(message)), os.environ.get("DAN_ROOM_ID"))
    if continuing:
        hits.append({"id": "unsupported-continuation"})
    if payload.get("stop_hook_active"):
        hits = [h for h in hits if h['id'] in ('local-delivery-link', 'unsupported-continuation')]
    soft_block = hits and not any(h["id"] in {"local-delivery-link", "start-only", "unsupported-continuation"} for h in hits)
    if soft_block:
        session = str(payload.get("session_id") or _digest(path)[:16])
        if blocked_before(session, hashlib.sha1(message.encode("utf-8")).hexdigest()[:16]):
            hits = []
    review = missing_answer(path, turn, message, ask, keeping, bool(hits))
    if hits:
        feedback = reason(hits)
    elif review:
        from app.services import prompt_store
        feedback = prompt_store.sections("chat/complete-reply")["review"]
    else:
        return 0
    sys.stdout.write(json.dumps({"decision": "block", "reason": feedback}, ensure_ascii=False))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
