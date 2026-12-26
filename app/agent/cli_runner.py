"""
CLI Runner - プロジェクト実行をClaude CLI (subprocess) で行う

SDK経由だとTask tool（分身）がフリーズする問題を回避するため、
CLIプロセスを直接起動してJSON streamを読む方式に切り替え。

Windows + uvicorn の制約:
  uvicorn --reload は SelectorEventLoop を使うため、サブプロセス生成ができない。
  → CLI呼び出しを別スレッドで実行し、そのスレッド内でsubprocessを管理する。
"""

import asyncio
import json
import logging
import os
import sys
import shutil
import subprocess
import tempfile
import threading
import time
import re
import queue as thread_queue
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, List, Optional, Dict, Any

logger = logging.getLogger(__name__)
from app.tools.browser_metrics import measure_browser_request
from app.services import work_locks as _work_locks

# セッション管理: インメモリキャッシュ + DB永続化
_cli_sessions: Dict[str, str] = {}
_sessions_in_db: Dict[str, str] = {}   # what cli_sessions already holds, as far as this process wrote it

PROJECT_ROOT = Path(__file__).parent.parent.parent  # app/agent/ → app/ → D:\done\

# 事業部の作業ディレクトリ（D:\done の外に置くことで開発者向け CLAUDE.md の混入を防ぐ）
from app.paths import DAN_WORKSPACE as CLI_WORKSPACE
from app.paths import localize as _localize_paths
CLI_WORKSPACE.mkdir(parents=True, exist_ok=True)

# ワンショット生成（タイトル等）専用の中立な空ディレクトリ。
# CLAUDE.md / MCP / プロジェクト設定を一切読み込ませず、起動を軽く・出力を素にする。
_ONESHOT_CWD = Path(tempfile.gettempdir()) / "dan_oneshot"
_ONESHOT_CWD.mkdir(parents=True, exist_ok=True)

_SENTINEL = object()  # キュー終了シグナル

# Streaming path tuning.
# Idle (no-output) seconds before a turn is treated as hung. This is NOT a cap
# on total turn duration — an actively streaming turn runs as long as it needs.
# Generous so a long bash/build or a Task subagent that stays quiet for a while
# is not mistaken for a hang.
_STREAMING_IDLE_TIMEOUT = int(os.getenv("DAN_STREAMING_IDLE_TIMEOUT", "1800"))
# Cadence for SSE keepalive frames during silent-but-active stretches so proxies
# don't drop the connection and the live view doesn't blank out.
_STREAMING_KEEPALIVE_SECONDS = 20

# アクティブなCLIプロセスを追跡（room_id → Popen）
_active_processes: Dict[str, subprocess.Popen] = {}
_active_process_runs: Dict[str, tuple] = {}
_process_lock = threading.Lock()
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# 停止されたroom_idを記録（次回起動時に--fork-sessionを付けるため）
_interrupted_rooms: set = set()

# スレッドローカル: 現在のroom_idを自動追跡（_cli_debugで使用）
_thread_local = threading.local()


def _env_flag(name: str, default: bool = True) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.lower() not in {"0", "false", "no", "off"}


def _latency_debug(message: str) -> None:
    try:
        timestamp = datetime.now(timezone.utc).isoformat()
        with (PROJECT_ROOT / "dan_latency.log").open("a", encoding="utf-8") as f:
            f.write(f"{timestamp} {message}\n")
    except Exception:
        logger.debug("Failed to write DAN latency log", exc_info=True)


def is_cli_active(room_id: str) -> bool:
    """CLIサブプロセスがまだ実行中かどうかを返す"""
    with _process_lock:
        return room_id in _active_processes


def register_cli_process(room_id, run_id, process):
    """Capture run and process together; a later DB lookup is not sufficient."""
    with _process_lock:
        previous = _active_processes.get(room_id)
        _active_processes[room_id] = process
        _active_process_runs[room_id] = (run_id, process)
        return previous


def unregister_cli_process(room_id, process):
    with _process_lock:
        if _active_processes.get(room_id) is process:
            _active_processes.pop(room_id, None)
        captured = _active_process_runs.get(room_id)
        if captured and captured[1] is process:
            _active_process_runs.pop(room_id, None)


def request_cli_run_stop(room_id, run_id):
    """Stop a captured one-shot process, never the room's replacement.

    The CLI may have spawned tools. Parent exit alone is deliberately not
    reported as complete termination of the work. Streaming is handled by its
    own turn identity, not by this process table.
    """
    with _process_lock:
        captured = _active_process_runs.get(room_id)
        if (not run_id or not captured or captured[0] != run_id
                or _active_processes.get(room_id) is not captured[1]):
            return {'accepted': False, 'stopped': False}
        process = captured[1]
    from app.services.cancellation import CancellationRegistry
    CancellationRegistry.mark_matched_run_cancelled(room_id, run_id)
    _terminate_process(process)
    return {'accepted': True, 'process_exited': process.poll() is not None, 'stopped': False}


def kill_cli_process(room_id: str, allow_arm_pending: bool = True) -> bool:
    """ユーザーのキャンセル要求を実行中ターンへ届ける。

    常駐ストリーミングセッションのターンには interrupt（Escキー相当の丁寧な
    中断）を送る。従来はこの関数が one-shot 経路のプロセス表しか見ておらず、
    常駐経路のターンには何も起きなかった（キャンセルボタンが実質無効・
    「キャンセルしたのに走り出す」の正体）。プロセス kill はしない——途中で
    殺すとストリームが同期ズレし `<invoke>` テキストリークが再発する。

    allow_arm_pending: ターンがまだ始まっていない時に「直後に始まるターンを
    殺す予約」を武装してよいか。実際に送信を取り消している場合（フロントが
    取消対象メッセージIDを添えてきた場合）だけ True にすること。何も走って
    いない時のキャンセル連打で武装すると、直後の正当な送信を闇討ちする地雷に
    なる（2026-07-24 実測）。"""
    try:
        from app.agent.streaming_session import get_session
        s = get_session(room_id)
        if s and s.is_alive():
            if s.is_turn_active():
                if s.interrupt():
                    _interrupted_rooms.add(room_id)
                    # sinkが「ユーザー中断による空ターン」を見分けるための印。
                    # 空のまま終わったターンはゴミ吹き出しを保存しない（Escパリティ）
                    s._user_cancelled = True
                    _cli_debug(f"[STREAMING] user cancel → interrupt sent (room {room_id[:8]})")
                    return True
            elif allow_arm_pending:
                # 送信取消の意思が明確な場合のみ: 直後に始まるターンを即中止させる
                # （後追いで走り出す事故の根絶）
                s.cancel_next_turn()
                s._user_cancelled = True
                _cli_debug(f"[STREAMING] user cancel armed for next turn (room {room_id[:8]})")
                return True
            else:
                _cli_debug(f"[STREAMING] user cancel no-op (nothing running, room {room_id[:8]})")
                return False
    except Exception as e:
        _cli_debug(f"[STREAMING] cancel wiring failed (room {room_id[:8]}): {e}")
    with _process_lock:
        process = _active_processes.pop(room_id, None)
    if process is None:
        return False
    _interrupted_rooms.add(room_id)
    _terminate_process(process)
    return True


def _terminate_process(process: subprocess.Popen):
    """プロセスをterminate→wait→kill（フォールバック）で確実に終了させる"""
    try:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _cli_debug(f"Process PID={process.pid} did not exit after terminate, using kill()")
            process.kill()
            process.wait(timeout=3)
    except Exception as e:
        _cli_debug(f"_terminate_process error: {e}")


def _load_session(room_id: str) -> Optional[str]:
    """DBからCLIセッションIDを読み込む（インメモリキャッシュ優先）"""
    if room_id in _cli_sessions:
        return _cli_sessions[room_id]
    if room_id.startswith('editor_'):
        p=_editor_session_path(room_id)
        try:return p.read_text(encoding='utf-8').strip() or None
        except FileNotFoundError:return None
    try:
        from app.services.supabase_client import get_supabase_client
        sb = get_supabase_client().client
        result = sb.table("cli_sessions").select("cli_session_id").eq("room_id", room_id).execute()
        if result.data:
            session_id = result.data[0].get("cli_session_id")
            if session_id:
                _cli_sessions[room_id] = session_id
                return session_id
    except Exception as e:
        logger.warning(f"Failed to load CLI session for {room_id}: {e}")
    return None


def _save_session(room_id: str, session_id: str):
    """CLIセッションIDをDBに永続化"""
    _cli_sessions[room_id] = session_id
    if _sessions_in_db.get(room_id) == session_id:
        # The CLI repeats its session id on every system event; each one used to be written again (2026-10-13: a
        # write every 15 s per working room, to a database that was short of memory).
        return
    if room_id.startswith('editor_'):
        p=_editor_session_path(room_id);p.parent.mkdir(parents=True,exist_ok=True)
        tmp=p.with_suffix('.tmp');tmp.write_text(session_id,encoding='utf-8');tmp.replace(p)
        return
    try:
        from app.services.supabase_client import get_supabase_client
        from datetime import datetime, timezone
        sb = get_supabase_client().client
        sb.table("cli_sessions").upsert({
            "room_id": room_id,
            "cli_session_id": session_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
        _sessions_in_db[room_id] = session_id
    except Exception as e:
        logger.warning(f"Failed to save CLI session for {room_id}: {e}")


def _clear_cli_session(room_id: str) -> None:
    """Forget a room's saved Claude CLI session (in-memory cache + DB) so the
    next turn starts a fresh conversation instead of resuming a stale or
    poisoned transcript."""
    _cli_sessions.pop(room_id, None)
    _sessions_in_db.pop(room_id, None)
    if room_id.startswith('editor_'):
        _editor_session_path(room_id).unlink(missing_ok=True)
        return
    try:
        from app.services.supabase_client import get_supabase_client
        get_supabase_client().client.table("cli_sessions").delete().eq("room_id", room_id).execute()
    except Exception as e:
        _cli_debug(f"_clear_cli_session failed: {e}")


def _editor_session_path(room_id: str) -> Path:
    import hashlib
    return PROJECT_ROOT/'uploads'/'editor-sessions'/(hashlib.sha256(room_id.encode()).hexdigest()+'.txt')


def _is_parse_error_text(text: Optional[str]) -> bool:
    """True when a turn result is the CLI's unparseable-tool-call error — the
    signature of the `<invoke>`-as-text leak that poisons a session."""
    return "could not be parsed" in (text or "").lower()


def _is_thinking_desync_error(text: Optional[str]) -> bool:
    """True when a turn failed with the Anthropic 400 that says the assistant's
    `thinking`/`redacted_thinking` blocks were modified, e.g.:

        API Error: 400 messages.N.content.M: thinking or redacted_thinking
        blocks in the latest assistant message cannot be modified. These blocks
        must remain as they were in the original response.

    This happens when a --resume transcript ended up with a turn split across
    messages (a lone `[thinking]` assistant message separated from its `[text]`
    continuation), so replaying it no longer byte-matches the signed original.
    The transcript can't be salvaged in place — like a parse-error poison, the
    only fix is to drop the session and reseed from the DB so the next turn
    starts a fresh, well-formed conversation with the context preserved."""
    low = (text or "").lower()
    return (
        ("thinking" in low and "cannot be modified" in low)
        or "thinking or redacted_thinking blocks" in low
    )


def _has_tool_call_leak(text: Optional[str]) -> bool:
    """成功扱いで終わったターンの本文にツール呼び出しがテキストとして漏れて
    いるか（「court」化けの本体）。合図が化けてツール実行がされないまま
    ターンが正常終了するため is_error にならず、既存の復旧網（parse-error /
    thinking-desync / ループガード）のどれにも掛からない。漏れた本文は
    transcript と DB に残り、次ターンのモデルがその書式を真似して再発する。
    検知したら呼び出し側でセッションを手放し、次ターンを新規+DB reseed
    （汚染行は _RESEED_SKIP_MARKERS で除外）にする。

    判定は「行頭が <invoke name=" で始まる行がある」こと。通常の回答が
    ツール呼び出しXMLを行頭から生で書くことはまず無い（説明で引用する場合は
    コードフェンス内でも行頭一致し得るが、誤検知コストはセッション1回の
    作り直しだけで会話は失われない）。"""
    if not text:
        return False
    return any(
        line.lstrip().startswith('<invoke name="') for line in text.splitlines()
    )


# Lines from history that would re-poison a fresh session if fed back verbatim.
_RESEED_SKIP_MARKERS = ("<invoke", "could not be parsed", "function_calls")


def _detect_user_lang(text: Optional[str]) -> str:
    """Best-effort UI language for harness-generated notices (recovery messages),
    inferred from the user's own message. Returns 'ja' when it contains Japanese
    kana/kanji, 'en' when it is basically Latin script, else 'ja' (this
    deployment's default). Intentionally simple — extend the map below to add
    languages."""
    s = text or ""
    for ch in s:
        o = ord(ch)
        if (0x3040 <= o <= 0x30FF) or (0x4E00 <= o <= 0x9FFF) or (0xFF66 <= o <= 0xFF9D):
            return "ja"
    if any("a" <= c.lower() <= "z" for c in s):
        return "en"
    return "ja"


# Harness-generated recovery notices, by kind and language. These are NOT model
# output — they replace the CLI's cryptic English errors (e.g. the parse-error
# poison) with a clear, localized note telling the user the session was rebuilt
# (context preserved) and they can just resend.
_RECOVERY_MESSAGES = {
    "parse_error": {
        "ja": "うまく処理できませんでした（内部のツール呼び出しが壊れました）。"
        "文脈は保持したままセッションを立て直したので、もう一度同じ内容を送ってください。",
        "en": "Something went wrong (an internal tool call was malformed). "
        "I rebuilt the session with the context preserved — please send the same message again.",
    },
    "thinking_desync": {
        "ja": "前回の会話の内部状態が壊れていたため、文脈は保持したまま"
        "セッションを立て直しました。もう一度同じ内容を送ってください。",
        "en": "The previous turn's internal state was corrupted, so I rebuilt the "
        "session with the context preserved. Please send the same message again.",
    },
    "idle_hang": {
        "ja": "（長時間の処理が一定時間まったく応答しなくなったため、ここで一旦区切りました。"
        "ツールは実行済み＝作業自体は進んでいる場合があります。"
        "「続きをやって」や「今どこまで終わってる？」と送ってください。）",
        "en": "(A long-running task went silent for a while, so I paused here. Tools may "
        "have already run, so the work itself may have progressed. Send \"continue\" "
        "or \"where are we?\" to resume.)",
    },
    "loop_detected": {
        "ja": "同じ操作を何度も繰り返して先に進めなくなっていたため、いったん区切りました。"
        "文脈は保持したままセッションを立て直したので、別のやり方で進めるか、"
        "状況（うまくいかない画面など）を教えてもらえれば続けます。",
        "en": "I was repeating the same action over and over without making progress, so I "
        "stopped here. I rebuilt the session with the context preserved — tell me how "
        "you'd like to proceed (or what's stuck) and I'll continue with a different approach.",
    },
}


def _recovery_message(kind: str, lang: str = "ja") -> str:
    """Return a localized harness recovery notice, falling back to Japanese."""
    by_lang = _RECOVERY_MESSAGES.get(kind, {})
    return by_lang.get(lang) or by_lang.get("ja", "")


def _one_line(value: Any, limit: int = 240) -> str:
    """Compact DB text for room-state prompts without doing an LLM summary."""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = " ".join(part.strip() for part in text.split("\n") if part.strip())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def _is_underspecified_continuation(text: str) -> bool:
    """Short messages that depend on current room context, not global memory."""
    s = unicodedata.normalize("NFKC", text or "").strip().lower()
    s = s.strip(" \t\r\n。、.!?！？")
    if not s or len(s) > 80:
        return False
    markers = (
        "continue",
        "go on",
        "resume",
        "carry on",
        "where were we",
        "what were we doing",
        "\u7d9a\u3051\u3066",      # 続けて
        "\u7d9a\u304d",            # 続き
        "\u3064\u3065\u3051\u3066",  # つづけて
        "\u4eca\u3069\u3053\u307e\u3067",  # 今どこまで
        "\u3069\u3053\u307e\u3067",        # どこまで
        "\u3055\u3063\u304d\u306e\u7d9a\u304d",  # さっきの続き
    )
    return any(marker in s for marker in markers)


def _build_room_state_context(
    room_id: str,
    project_id: Optional[str] = None,
    *,
    max_chars: int = 2500,
    message_limit: int = 8,
    event_limit: int = 16,
    run_limit: int = 3,
    with_place: bool = True,
    with_work: bool = True,
) -> str:
    """Build a small authoritative room state from DB.

    This is intentionally cheap and rule-based. The full chat DB remains the
    source of truth, while this snapshot gives the model enough context to avoid
    falling back to global Claude history when its CLI transcript is missing or
    unreliable.
    """
    if not room_id:
        return ""
    try:
        from app.services.supabase_client import get_supabase_client

        sb = get_supabase_client().client
        messages = (
            sb.table("chat_messages")
            .select("sender_type,content,created_at")
            .eq("room_id", room_id)
            .order("created_at", desc=True)
            .limit(message_limit)
            .execute()
        ).data or []

        runs = (
            sb.table("agent_runs")
            .select("id,state,created_at,updated_at,claude_session_id,metadata")
            .eq("room_id", room_id)
            .order("created_at", desc=True)
            .limit(run_limit)
            .execute()
        ).data or []

        events_query = (
            sb.table("execution_events")
            .select("event_type,tool_name,tool_label,content,created_at,run_id,seq")
            .eq("room_id", room_id)
            .order("seq", desc=True)
            .limit(event_limit)
        )
        events = events_query.execute().data or []

        project = None
        if project_id:
            result = (
                sb.table("projects")
                .select("id,title,status,description,updated_at")
                .eq("id", project_id)
                .limit(1)
                .execute()
            )
            if result.data:
                project = result.data[0]
    except Exception as e:
        _cli_debug(f"_build_room_state_context fetch failed: {e}")
        return ""

    lines = [
        "<room_state>",
        "Authoritative state from DAN DB for this room. Prefer this over any stale Claude CLI transcript.",
        f"room_id: {room_id}",
    ]
    if project:
        lines.extend([
            "project:",
            f"- title: {_one_line(project.get('title'), 120)}",
            f"- status: {_one_line(project.get('status'), 80)}",
            f"- description: {_one_line(project.get('description'), 260)}",
        ])

    if runs:
        lines.append("recent_runs:")
        for run in reversed(runs):
            sid = (run.get("claude_session_id") or "")[:8]
            lines.append(
                "- "
                f"{run.get('created_at', '')} state={run.get('state', '')} "
                f"run={str(run.get('id', ''))[:8]} cli={sid}"
            )

    if events:
        lines.append("recent_work_events:")
        for ev in reversed(events):
            label = ev.get("tool_label") or ev.get("content") or ev.get("tool_name") or ev.get("event_type")
            lines.append(
                "- "
                f"{ev.get('created_at', '')} {ev.get('event_type', '')}: "
                f"{_one_line(label, 180)}"
            )

    if messages:
        lines.append("recent_chat:")
        for msg in reversed(messages):
            content = (msg.get("content") or "").strip()
            if not content:
                continue
            low = content.lower()
            if any(mark in low for mark in _RESEED_SKIP_MARKERS):
                continue
            role = "user" if msg.get("sender_type") in ("human", "user") else "dan"
            lines.append(f"- {msg.get('created_at', '')} {role}: {_one_line(content, 260)}")

    lines.extend([
        "If the user asks to continue and the current task is unclear, infer from this room_state first.",
        "Do not say you cannot identify the prior work until you have used this room-specific DB state.",
        "</room_state>",
    ])
    body = "\n".join(line for line in lines if line is not None)
    if len(body) > max_chars:
        # Keep the header/rules and the most recent tail.
        head = "\n".join(lines[:4]) + "\n...\n"
        tail_budget = max(0, max_chars - len(head))
        body = head + body[-tail_budget:]
    place = _place_block(room_id, project_id, sb) if with_place else ""
    from app.services.work_continuity import context as work_context
    if with_work:
        body += work_context(room_id)
    return (place + "\n" + body) if place else body


def _place_block(room_id: str, project_id: Optional[str], sb=None) -> str:
    """この部屋がみきさんのどの画面に出ているか（場所の地図、2026-10-25）。どの組み立てでも切り詰めの外、先頭に置く。"""
    try:
        from app.agent.place_map import place_context
        return place_context(room_id, project_id, sb)
    except Exception as e:
        _cli_debug(f"place_context failed: {e}")
        return ""


def _build_reseed_context_legacy_unused(room_id: str, max_chars: int = 8000, max_msgs: int = 40) -> str:
    """Rebuild a room's recent conversation from the DB as a context preamble
    for a FRESH session. Used after a poisoned/desynced session is dropped so
    Dan keeps the context (no re-explaining) without resuming the contaminated
    transcript. Contaminated lines are filtered out so they can't re-poison.
    Returns "" when there is no usable history."""
    try:
        from app.services.supabase_client import get_supabase_client
        rows = (
            get_supabase_client().client.table("chat_messages")
            .select("sender_type,content,created_at")
            .eq("room_id", room_id).order("created_at", desc=True).limit(max_msgs).execute()
        ).data or []
    except Exception as e:
        _cli_debug(f"_build_reseed_context fetch failed: {e}")
        return ""

    lines = []
    for m in reversed(rows):  # oldest -> newest
        content = (m.get("content") or "").strip()
        if not content:
            continue
        low = content.lower()
        if any(mark in low for mark in _RESEED_SKIP_MARKERS):
            continue  # never re-feed contaminated tool-call text
        who = "ユーザー" if m.get("sender_type") == "human" else "ダン"
        lines.append(f"{who}: {content[:1500]}")
    if not lines:
        return ""

    body = "\n".join(lines)
    if len(body) > max_chars:
        body = body[-max_chars:]  # keep the most recent
    return (
        "<conversation_so_far>\n"
        "（内部メモ: セッションがリセットされたため、この部屋のこれまでの会話を再共有します。"
        "この見出し自体やログはユーザーに表示しないこと。文脈として読み、続きから自然に対応してください。"
        "過去のやり取りを最初から繰り返し報告しないこと。）\n\n"
        f"{body}\n"
        "</conversation_so_far>"
    )


# Transcript size guard. A Claude CLI session transcript grows with every tool
def _build_reseed_context(
    room_id: str,
    project_id: Optional[str] = None,
    max_chars: int = 12000,
    max_msgs: int = 40,
) -> str:
    """Rebuild this room's context from DB for a fresh CLI session.

    This intentionally overrides the older chat-only implementation above.
    Recovery needs both chat text and work events; otherwise a fresh model can
    know the conversation topic but still miss where the actual work stopped.
    """
    try:
        from app.services.supabase_client import get_supabase_client

        sb = get_supabase_client().client
        rows = (
            sb.table("chat_messages")
            .select("sender_type,content,created_at")
            .eq("room_id", room_id)
            .order("created_at", desc=True)
            .limit(max_msgs)
            .execute()
        ).data or []
        events = (
            sb.table("execution_events")
            .select("event_type,tool_name,tool_label,content,created_at,run_id,seq")
            .eq("room_id", room_id)
            .order("seq", desc=True)
            .limit(40)
            .execute()
        ).data or []
        runs = (
            sb.table("agent_runs")
            .select("id,state,created_at,updated_at,claude_session_id,metadata")
            .eq("room_id", room_id)
            .order("created_at", desc=True)
            .limit(5)
            .execute()
        ).data or []
    except Exception as e:
        _cli_debug(f"_build_reseed_context fetch failed: {e}")
        return ""

    state = _build_room_state_context(
        room_id,
        project_id,
        max_chars=5000,
        message_limit=12,
        event_limit=24,
        run_limit=5,
        with_place=False,
        with_work=False,
    )

    chat_lines = []
    for m in reversed(rows):
        content = (m.get("content") or "").strip()
        if not content:
            continue
        low = content.lower()
        if any(mark in low for mark in _RESEED_SKIP_MARKERS):
            continue
        who = "user" if m.get("sender_type") in ("human", "user") else "dan"
        chat_lines.append(f"- {m.get('created_at', '')} {who}: {_one_line(content, 900)}")

    event_lines = []
    for ev in reversed(events):
        label = ev.get("tool_label") or ev.get("content") or ev.get("tool_name") or ev.get("event_type")
        etype = "thinking" if (ev.get("metadata") or {}).get("kind") == "thinking" else ev.get("event_type", "")
        event_lines.append(
            f"- {ev.get('created_at', '')} {etype}: {_one_line(label, 260)}"
        )

    run_lines = []
    for run in reversed(runs):
        run_lines.append(
            "- "
            f"{run.get('created_at', '')} state={run.get('state', '')} "
            f"run={str(run.get('id', ''))[:8]} cli={str(run.get('claude_session_id') or '')[:8]}"
        )

    sections = []
    if state:
        sections.append(state)
    if run_lines:
        sections.append("<recent_runs_full>\n" + "\n".join(run_lines) + "\n</recent_runs_full>")
    if event_lines:
        sections.append("<recent_work_events_full>\n" + "\n".join(event_lines) + "\n</recent_work_events_full>")
    if chat_lines:
        sections.append("<recent_chat_full>\n" + "\n".join(chat_lines) + "\n</recent_chat_full>")
    if not sections:
        return ""

    body = "\n\n".join(sections)
    if len(body) > max_chars:
        body = body[-max_chars:]
    place = _place_block(room_id, project_id, sb)
    from app.services.work_continuity import context as work_context
    return (
        (place + "\n" if place else "")
        + "<conversation_so_far>\n"
        "Internal recovery context from this exact room. Use it as context only; "
        "do not quote this wrapper. Continue naturally from the latest room-specific "
        "state and avoid replaying old work.\n\n"
        f"{body}\n"
        "</conversation_so_far>"
        + work_context(room_id)
    )


def _is_silent_text(text: Optional[str]) -> bool:
    """画面へ流さない印だけの文か（伝えることは無い・前の返事のまま。app/agent/reply_text.py）。失敗したら印ではない扱い。"""
    try:
        from app.agent.reply_text import is_marker_only
        return is_marker_only(text)
    except Exception:  # noqa: BLE001
        return False


def _resolve_reply(text: str, parts: Optional[list]) -> str:
    """本文が「前の返事のまま」の印なら、関所に止められる前に書いた返事に戻す（app/agent/reply_text.py）。"""
    try:
        from app.agent.reply_text import resolve_reply
        return resolve_reply(text, parts)
    except Exception as exc:  # noqa: BLE001
        _cli_debug(f"[REPLY] resolve failed: {exc}")
        return text


def _mark_interim(parts: Optional[list]) -> None:
    """道具の前に書いた文を、返事ではなく途中の文と印を付ける（app/agent/reply_text.py）。"""
    try:
        from app.agent.reply_text import mark_interim
        mark_interim(parts)
    except Exception as exc:  # noqa: BLE001
        _cli_debug(f"[REPLY] mark failed: {exc}")


def _tidy_reply(text: str, blocks: Optional[list], user_text: Optional[str]) -> tuple:
    """保存の手前で、返事の頭に付いた途中の英語の独り言を外す（app/agent/reply_text.py）。失敗しても本文はそのまま。"""
    try:
        from app.agent.reply_text import tidy_reply
        return tidy_reply(text, blocks, user_text)
    except Exception as exc:  # noqa: BLE001
        _cli_debug(f"[REPLY] tidy failed: {exc}")
        return text, blocks


def _wrap_latest_user_message(context: str, content: str) -> str:
    if not context:
        return content
    return f"{context}\n\n<latest_user_message>\n{content}\n</latest_user_message>"


# Transcript size guard. A Claude CLI session transcript grows with every tool
# result (Read/Grep/Bash output, file contents, screenshots …). Once it is large,
# resuming it with --resume re-prefills the whole thing and the first token can
# take minutes. Above this size we drop the session and reseed from the DB
# instead: the conversation itself lives in chat_messages, so the context is
# preserved while the per-turn prompt shrinks back to
# system prompt + recent excerpt + the new message. This is the same mechanism
# used when a session is poisoned — here it fires on size. Set
# DAN_TRANSCRIPT_RESET_BYTES=0 to disable the guard.
_TRANSCRIPT_RESET_BYTES = int(os.getenv("DAN_TRANSCRIPT_RESET_BYTES", str(1_500_000)))


def _session_transcript_path(session_id: str) -> Optional[Path]:
    """Locate the Claude CLI transcript .jsonl for a session id, if present.

    The CLI stores transcripts under ~/.claude/projects/<cwd-slug>/<sid>.jsonl.
    We glob by session id so this does not depend on the cwd-slug naming.
    """
    if not session_id:
        return None
    projects = Path.home() / ".claude" / "projects"
    if not projects.exists():
        return None
    try:
        for p in projects.glob(f"*/{session_id}.jsonl"):
            return p
    except Exception:
        return None
    return None


def _transcript_exceeds_limit(session_id: str) -> bool:
    """True when a session transcript is big enough that a --resume prefill would
    dominate latency. Best-effort: returns False when the guard is disabled or
    the transcript file cannot be found."""
    if _TRANSCRIPT_RESET_BYTES <= 0:
        return False
    path = _session_transcript_path(session_id)
    if path is None:
        return False
    try:
        return path.stat().st_size >= _TRANSCRIPT_RESET_BYTES
    except Exception:
        return False


# Proactive rotation: the felt "送っても動かない" latency is the fresh-session
# reseed prefill (~15-23s to first token) that today fires AT SEND TIME once the
# transcript crosses the hard limit. We move that cost OFF the critical path:
# when a turn ends with the transcript past a SOFT threshold, a background thread
# builds the DB reseed, spawns a replacement session, primes it (so its KV cache
# is warm), and atomically swaps it in. The next user message then lands on a
# small, warm session — context preserved (from the DB reseed), no send-time wait.
# Set DAN_PREWARM_ROTATE=0 to disable (falls back to send-time recycle).
_TRANSCRIPT_SOFT_BYTES = int(os.getenv("DAN_TRANSCRIPT_SOFT_BYTES", str(900_000)))
_PREWARM_ROTATE = os.getenv("DAN_PREWARM_ROTATE", "1").strip().lower() in ("1", "true", "yes", "on")
_PREWARM_IDLE_TIMEOUT = int(os.getenv("DAN_PREWARM_IDLE_TIMEOUT", "180"))
_prewarm_inflight: set = set()
_prewarm_lock = threading.Lock()


def _transcript_soft_exceeded(session_id: Optional[str]) -> bool:
    """True when a transcript is big enough to rotate proactively (below the hard
    limit but past the soft one). Best-effort; False if disabled or unknown."""
    if not session_id or _TRANSCRIPT_RESET_BYTES <= 0 or _TRANSCRIPT_SOFT_BYTES <= 0:
        return False
    path = _session_transcript_path(session_id)
    if path is None:
        return False
    try:
        return path.stat().st_size >= _TRANSCRIPT_SOFT_BYTES
    except Exception:
        return False


def _schedule_prewarm_rotation(
    room_id: str,
    project_id: Optional[str],
    old_session,
    build_cmd,
    env: Dict[str, str],
    run_cwd: str,
    model: str,
) -> None:
    """At turn end, if the live transcript is past the soft threshold, rotate to
    a freshly reseeded + primed session in the BACKGROUND so the next send is
    instant. No-op unless enabled and the transcript is actually large. Fully
    fail-safe: any error leaves the existing session in place."""
    if not _PREWARM_ROTATE:
        return
    from app.agent.streaming_session import StreamingSession, swap_idle_session

    with _prewarm_lock:
        if room_id in _prewarm_inflight:
            return
        _prewarm_inflight.add(room_id)

    def _run() -> None:
        try:
            reseed = _build_reseed_context(room_id, project_id=project_id)
            if not reseed:
                return
            priming = _wrap_latest_user_message(
                reseed,
                "[CONTEXT PRELOAD] これは裏側の文脈読み込みです。ユーザーには表示されません。"
                "作業や返信は一切せず、必ず半角で READY とだけ返してください。",
            )
            replacement = StreamingSession(room_id, build_cmd, env, run_cwd)
            replacement.model = model
            captured: Dict[str, Any] = {}

            def _discard(ev: Dict[str, Any]) -> None:
                if isinstance(ev, dict) and ev.get("type") == "system":
                    sid = ev.get("session_id")
                    if sid:
                        captured["session_id"] = sid

            # Idle-gap timeout for the priming turn only. A compliant prime
            # ("reply READY") finishes in seconds; this just bounds how long a
            # misbehaving prime can hold a background process (never 30 min).
            primed = replacement.prewarm(priming, _discard, timeout=_PREWARM_IDLE_TIMEOUT)
            if not primed or not replacement.is_alive():
                try:
                    replacement.stop()
                except Exception:
                    pass
                return

            # Only swap if the room still holds the session we were scheduled
            # for and it is idle. If a new turn started while we primed — on the
            # old session, or on a fresh one after recycling it — keep that
            # (in-use) session and discard ours: swapping would stop the session
            # the turn is running on.
            swapped, prev = swap_idle_session(room_id, replacement, old_session)
            if not swapped:
                try:
                    replacement.stop()
                except Exception:
                    pass
                _cli_debug(f"[STREAMING] prewarm rotation skipped; room {room_id[:8]} session is in use")
                return

            if captured.get("session_id"):
                _save_session(room_id, captured["session_id"])
            if prev is not None and prev is not replacement:
                try:
                    prev.stop()
                except Exception:
                    pass
            _cli_debug(f"[STREAMING] prewarm rotation complete for room {room_id[:8]}")
        except Exception as e:  # noqa: BLE001
            _cli_debug(f"[STREAMING] prewarm rotation failed for room {room_id[:8]}: {e}")
        finally:
            with _prewarm_lock:
                _prewarm_inflight.discard(room_id)

    threading.Thread(target=_run, daemon=True).start()


# Image-eviction guard (root fix for screenshot-driven bloat & collapse).
# Browser screenshots dominate transcript size — each is ~125KB of base64 and a
# single browsing turn can add a dozen. Re-prefilling every old screenshot on
# each --resume both slows the first token AND degrades the model into
# repetition collapse ("court" spam). Unlike text, a stale screenshot carries
# almost no value: the model only needs the most RECENT views to keep acting.
# Before each resume we rewrite the transcript jsonl in place, keeping the last
# DAN_IMAGE_EVICT_KEEP screenshots intact and replacing older image blocks with
# a tiny text placeholder. The conversation thread — and every
# tool_use/tool_result pairing — stays intact, so unlike the size-triggered
# drop+reseed this loses NO conversational context. Set DAN_IMAGE_EVICT_KEEP=0
# to disable.
_IMAGE_EVICT_KEEP = int(os.getenv("DAN_IMAGE_EVICT_KEEP", "3"))


def _iter_image_blocks(blocks):
    """Yield (list, index) for every image block in a content list, recursing
    into tool_result content (where browser screenshots actually live)."""
    if not isinstance(blocks, list):
        return
    for i, b in enumerate(blocks):
        if not isinstance(b, dict):
            continue
        bt = b.get("type")
        if bt == "image":
            yield (blocks, i)
        elif bt == "tool_result":
            inner = b.get("content")
            if isinstance(inner, list):
                yield from _iter_image_blocks(inner)


def _compact_transcript_images(session_id: str, keep_recent: Optional[int] = None) -> bool:
    """Strip stale screenshots from a CLI transcript, keeping the last N intact.

    Returns True if the transcript was rewritten (images evicted). Best-effort:
    any failure leaves the transcript untouched and returns False, so the caller
    falls back to the existing size-triggered drop+reseed.
    """
    keep = _IMAGE_EVICT_KEEP if keep_recent is None else keep_recent
    if keep <= 0:
        return False
    path = _session_transcript_path(session_id)
    if path is None:
        return False
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except Exception as e:
        _cli_debug(f"_compact_transcript_images read failed: {e}")
        return False

    parsed: list = []          # per line: dict (json) | str (verbatim) | None (blank)
    image_refs: list = []      # (container_list, index) for every image block, in file order
    for line in raw_lines:
        if not line.strip():
            parsed.append(None)
            continue
        try:
            obj = json.loads(line)
        except Exception:
            parsed.append(line)  # un-parseable: preserve verbatim
            continue
        parsed.append(obj)
        msg = obj.get("message") if isinstance(obj, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            image_refs.extend(_iter_image_blocks(content))

    if len(image_refs) <= keep:
        return False  # nothing stale to evict

    for blocks, idx in image_refs[:-keep]:
        try:
            media = (blocks[idx].get("source") or {}).get("media_type", "") or ""
        except Exception:
            media = ""
        suffix = f" ({media})" if media else ""
        blocks[idx] = {
            "type": "text",
            "text": f"[古いスクリーンショットは文脈節約のため省略{suffix}]",
        }

    try:
        out_lines = []
        for item in parsed:
            if item is None:
                out_lines.append("")
            elif isinstance(item, str):
                out_lines.append(item)
            else:
                out_lines.append(json.dumps(item, ensure_ascii=False))
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
        tmp.replace(path)
    except Exception as e:
        _cli_debug(f"_compact_transcript_images write failed: {e}")
        return False
    _cli_debug(
        f"_compact_transcript_images: evicted {len(image_refs) - keep} stale "
        f"screenshots (kept {keep}) from session {session_id}"
    )
    return True


# Behavioral-loop guard. A bloated browser context can degrade the model into
# re-issuing the SAME tool call (e.g. "open manager.line.biz") many times in a
# row. The CLI keeps "succeeding" on each step, so is_error never fires and the
# error-driven recovery (parse-error / thinking-desync) cannot catch it — the
# turn just loops for minutes. We detect N consecutive identical tool calls and
# route the turn through the same recovery as a poison (stop + reseed from DB,
# which sheds the heavy screenshot transcript that drove the loop).
# Set DAN_LOOP_GUARD_THRESHOLD=0 to disable.
_LOOP_GUARD_THRESHOLD = int(os.getenv("DAN_LOOP_GUARD_THRESHOLD", "8"))

# Text-repetition guard. A bloated/degraded context can also collapse the model
# into emitting the SAME output LINE over and over ("court — proceeding:" x500),
# leaking English and bleeding unrelated context. Unlike a tool-call loop this
# never raises is_error and the tool-loop guard above does not see it (no tool
# call), so it streams garbage to the UI until the idle timeout — and because the
# turn never finalizes, the spam is never persisted (only ever lives in the
# stream). We detect N consecutive identical non-blank output lines and route the
# turn through the SAME recovery as a behavioral loop (interrupt → friendly
# result → stop + reseed from DB). The detected sample is logged so the otherwise
# unpersistable repetition is finally captured. Set 0 to disable.
_TEXT_LOOP_GUARD_THRESHOLD = int(os.getenv("DAN_TEXT_LOOP_GUARD_THRESHOLD", "12"))

# 閲覧系（読み取り専用）のブラウザ操作。長いLPを順に確認するときに同じ
# screenshot / scroll を何度も繰り返すのは正当な作業なので、ループ判定から除外する。
# 状態を変える操作（open / click / type / select / back）は引き続き監視対象。
_LOOP_EXEMPT_BROWSER_ACTIONS = {
    "screenshot",
    "scroll",
    "get_interactive_elements",
    "get_state",
    "get_elements",
}


def _is_loop_exempt(name: str, tool_input: Optional[Dict[str, Any]]) -> bool:
    """確認用の繰り返しが正当なツール呼び出しか（=ループ判定から外すべきか）。

    実際のツール名は `mcp__dan-tools__browser` のように MCP 接頭辞が付くため、
    完全一致ではなく部分一致（"browser" in name）で判定する。
    （`_format_tool_label` も同じ規約を使っている）
    """
    n = (name or "").lower()
    # browser 系（mcp__dan-tools__browser / browser / browser_screenshot 等）。
    # action（screenshot / scroll …）で閲覧系かどうかを判定する。
    if "browser" in n:
        action = ""
        if isinstance(tool_input, dict):
            action = str(tool_input.get("action", "")).lower()
        if action:
            return action in _LOOP_EXEMPT_BROWSER_ACTIONS
        # action が取れないレガシー browser_screenshot 等は名前で判定
        return any(a in n for a in _LOOP_EXEMPT_BROWSER_ACTIONS)
    return False


def _tool_call_signature(name: str, tool_input: Optional[Dict[str, Any]]) -> str:
    """Stable signature for a tool call, used to spot consecutive repeats.

    Same tool name + same input → same signature, so a verbatim-repeated
    "open <url>" / "click @e5" collapses to one repeating signature.
    """
    try:
        payload = json.dumps(tool_input or {}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        payload = str(tool_input)
    return f"{name}|{payload}"


class _LoopGuard:
    """Counts consecutive identical tool-call signatures within a turn.

    ``record(sig)`` returns True once the same signature has been seen
    ``threshold`` times in a row. A threshold <= 0 disables the guard (record
    always returns False). ``reset()`` clears the run at each new turn.
    """

    def __init__(self, threshold: int):
        self.threshold = threshold
        self._last_sig: Optional[str] = None
        self._count = 0

    def reset(self) -> None:
        self._last_sig = None
        self._count = 0

    def record(self, sig: str) -> bool:
        if self.threshold <= 0:
            return False
        if sig == self._last_sig:
            self._count += 1
        else:
            self._last_sig = sig
            self._count = 1
        return self._count >= self.threshold


class _TextLoopGuard:
    """Detects degenerate repetition in streamed output text within a turn.

    Streamed assistant text arrives in fragments; ``record(text)`` accumulates
    them, splits on newlines, and tracks the last ``window`` substantive lines.
    It returns True once ANY single line has appeared ``threshold`` times within
    that window. Counting over a window (not just strictly consecutive) catches
    BOTH a line repeated back-to-back AND a small set of lines cycling — e.g.
    ``court 停止。`` interleaved with ``court — proceeding:`` / ``ok run:`` /
    ``Now executing:`` — which a consecutive-only check misses.

    Blank lines and trivial/separator-only lines (< 3 chars or no alphanumeric,
    e.g. '---', '| --- |') are ignored so legit rules don't trip it. CJK counts
    as alphanumeric, so Japanese repeated lines are still caught. ``threshold``
    <= 0 disables. ``sample`` holds the offending line for logging. The sink also
    calls ``reset()`` on every tool_use (a real action = genuine progress), so
    only tool-less text spam accumulates. ``reset()`` also clears the run at each
    new turn.
    """

    def __init__(self, threshold: int, window: int = 40):
        self.threshold = threshold
        self.window = max(window, threshold)
        self._buf = ""
        self._win: list = []
        self._counts: Dict[str, int] = {}
        self._sample = ""

    def reset(self) -> None:
        self._buf = ""
        self._win = []
        self._counts = {}
        self._sample = ""

    def record(self, text: str) -> bool:
        if self.threshold <= 0 or not text:
            return False
        self._buf += text
        # Bound the buffer: only the trailing incomplete line matters.
        if len(self._buf) > 8192:
            self._buf = self._buf[-8192:]
        fired = False
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            s = line.strip()
            if not s or len(s) < 3 or not any(ch.isalnum() for ch in s):
                # blank / trivial / separator-only line: ignore (don't count) so
                # legit horizontal rules / table rules never trip the guard.
                continue
            self._win.append(s)
            self._counts[s] = self._counts.get(s, 0) + 1
            if len(self._win) > self.window:
                old = self._win.pop(0)
                self._counts[old] -= 1
                if self._counts[old] <= 0:
                    del self._counts[old]
            if self._counts[s] >= self.threshold:
                self._sample = s
                fired = True
                break
        return fired

    @property
    def sample(self) -> str:
        return self._sample


def _is_disconnect_error(err: Exception) -> bool:
    """Detect transient Supabase/httpx disconnect errors worth retrying once."""
    msg = str(err).lower()
    return (
        "server disconnected" in msg
        or "remotedisconnected" in msg
        or "connection reset" in msg
        or "connection aborted" in msg
        or "read timeout" in msg
        or "connection broken" in msg
    )


def _fresh_supabase_client():
    """Rebuild the Supabase client to recover from a stale/disconnected session."""
    from app.services import supabase_client as sbmod
    try:
        sbmod._supabase_client = None  # type: ignore[attr-defined]
    except Exception:
        pass
    return sbmod.get_supabase_client().client


def _is_duplicate_key_error(err: Exception) -> bool:
    """PostgREST/Postgres unique-violation (23505) — the row already exists.

    Used by the disconnect-retry paths: when the first INSERT reached the
    server but the response was lost ("Server disconnected"), the retry hits
    the client-assigned primary key and must be treated as *already saved*,
    not as a failure and never as a second row (2026-08-26 二重表示の真因).
    """
    msg = str(err)
    code = getattr(err, "code", None)
    if code is None and getattr(err, "args", None):
        a = err.args[0]
        if isinstance(a, dict):
            code = a.get("code")
    return code == "23505" or "23505" in msg or "duplicate key" in msg.lower()


def _save_execution_event_sync(
    room_id: str,
    event_type: str,
    project_id: Optional[str] = None,
    run_id: Optional[str] = None,
    turn_id: Optional[str] = None,
    tool_name: Optional[str] = None,
    tool_label: Optional[str] = None,
    content: Optional[str] = None,
    tool_input: Optional[dict] = None,
    kind: Optional[str] = None,
):
    """CLIスレッドからDB直接保存（sync）。disconnect時は1度だけ再接続リトライ。

    tool_use は、チャットの作業中の1行（「お店のページを見ています」）を metadata.activity に添える
    （app/agent/activity_line.py。空なら画面は前の1行のまま）。ダン自身が書いた言葉（progress の doing・コマンドに
    添えた日本語の説明）なら activity_kind="dan"、終わった段取りの文（progress の done）は metadata.done（2026-10-25）。
    kind="thinking" は、モデルの思考の日本語の要約（reasoning として保存し、metadata.kind で返事の文と分ける。
    画面は作業中の1行と、押すと開く作業の一覧にだけ使う。2026-10-24）。"""
    from app.services.execution_events import normalize_event_type
    from app.services.supabase_client import get_supabase_client
    from app.agent.reply_text import is_silent_reply

    if event_type == "reasoning" and is_silent_reply(content):
        return   # 「伝えることは無い」の印は、作業の記録（作業中の1行・押して開く一覧）にも残さない（app/agent/reply_text.py）

    # Heartbeat the run so an active turn never looks stale to the sweeper.
    _heartbeat_run_sync(run_id)

    normalized_type, original_type = normalize_event_type(event_type)
    metadata = {}
    if original_type is not None and original_type != normalized_type:
        metadata["original_event_type"] = original_type
    if turn_id:
        metadata["turn_id"] = turn_id
    if kind:
        metadata["kind"] = kind
    if normalized_type == "tool_use" and tool_name:
        try:
            from app.agent.activity_line import activity_phrase, done_note, own_activity
            args = tool_input or {}
            name = tool_name.split('__')[-1]
            if name == 'parallel_work' and args.get('action') == 'start' and isinstance(args.get('task'), str):
                metadata['handoff'] = args['task']
            if name in ('Skill', 'check_skill'):
                skill = args.get('skill_name') or args.get('name') or args.get('skill')
                if isinstance(skill, str) and re.fullmatch(r'[a-zA-Z0-9_-]+', skill):
                    metadata['skill_requested'] = 'skill/' + skill
            elif name in ('read_file', 'Read'):
                path = str(args.get('path') or args.get('file_path') or '').replace(chr(92), '/')
                match = re.search(r'(?:^|/)\.claude/skills/([A-Za-z0-9_/-]+)\.md$', path)
                if match:
                    metadata['skill_requested'] = 'skill/' + match[1].removesuffix('/SKILL')
            own = own_activity(tool_name, tool_input)
            metadata["activity"] = own or activity_phrase(tool_name, tool_input)
            if own:
                # Dan's own words for the step: the screens keep them over the per-tool words that follow
                metadata["activity_kind"] = "dan"
            done = done_note(tool_name, tool_input)
            if done:
                metadata["done"] = done
        except Exception:
            pass
    row = {
        # Client-side id makes the disconnect retry idempotent (PK conflict
        # instead of a second row).
        "id": str(uuid.uuid4()),
        "room_id": room_id,
        "run_id": run_id,
        "turn_id": turn_id,
        "event_type": normalized_type,
        "tool_name": tool_name,
        "tool_label": tool_label,
        "content": content,
        "metadata": metadata,
    }
    if project_id:
        row["project_id"] = project_id

    for attempt in (1, 2):
        try:
            sb = get_supabase_client().client if attempt == 1 else _fresh_supabase_client()
            sb.table("execution_events").insert(row).execute()
            return
        except Exception as e:
            if attempt == 1 and _is_disconnect_error(e):
                _cli_debug(f"_save_execution_event_sync disconnect, retrying: {e}")
                continue
            if attempt == 2 and _is_duplicate_key_error(e):
                _cli_debug("_save_execution_event_sync: first attempt had landed (dup key on retry) — ok")
                return
            _cli_debug(f"_save_execution_event_sync failed: {e}")
            return



def _save_thinking_event(room_id: str, project_id: Optional[str], run_id: Optional[str], turn_id: Optional[str], text: Any) -> None:
    """Keep a thinking summary for the chat's work line when it is in Japanese (activity_line.thinking_text).
    Every backend calls this with its thinking / reasoning text; nothing is saved for empty or English text."""
    if not project_id:
        return
    try:
        from app.agent.activity_line import thinking_text
        shown = thinking_text(text)
    except Exception:
        return
    if shown:
        _save_execution_event_sync(room_id, "reasoning", project_id=project_id, run_id=run_id, turn_id=turn_id, content=shown, kind="thinking")

def _update_run_sync(
    run_id: Optional[str],
    *,
    state: Optional[str] = None,
    claude_session_id: Optional[str] = None,
):
    """Best-effort sync update for the current agent run."""
    if not run_id:
        return
    try:
        from app.services.supabase_client import get_supabase_client

        updates = {}
        if state is not None:
            updates["state"] = state
        if claude_session_id is not None:
            updates["claude_session_id"] = claude_session_id
        if not updates:
            return

        updates["updated_at"] = datetime.now(timezone.utc).isoformat()
        sb = get_supabase_client().client
        written = sb.table("agent_runs").update(updates).eq("id", run_id).execute().data or []
        if state is not None:
            from app.services.run_service import announce
            for row in written:
                announce(row)   # the room's screens clear "Dan is working" now, not at their next reload
    except Exception as e:
        _cli_debug(f"_update_run_sync failed: {e}")


_RUN_HEARTBEAT_AT: dict[str, float] = {}
_RUN_HEARTBEAT_INTERVAL = 15.0  # seconds; updated_at shows the run moving (run_reconciler looks only at quiet runs)


def _heartbeat_run_sync(run_id: Optional[str]) -> None:
    """Bump the run's updated_at so an active turn isn't mistaken for a zombie.

    Called on every execution event (throttled). A quiet run is only a candidate:
    the Core's run_reconciler closes it only when no live work is behind it (a
    missing heartbeat alone closed live turns, 2026-09-28). Best-effort.
    """
    if not run_id:
        return
    now = time.monotonic()
    if now - _RUN_HEARTBEAT_AT.get(run_id, 0.0) < _RUN_HEARTBEAT_INTERVAL:
        return
    _RUN_HEARTBEAT_AT[run_id] = now
    try:
        from app.services.supabase_client import get_supabase_client

        sb = get_supabase_client().client
        sb.table("agent_runs").update(
            {"updated_at": datetime.now(timezone.utc).isoformat()}
        ).eq("id", run_id).execute()
    except Exception as e:  # noqa: BLE001 - heartbeat must never break the turn
        _cli_debug(f"_heartbeat_run_sync failed: {e}")


def _start_run_heartbeat(run_id: Optional[str]) -> threading.Event:
    """ターン実行中、発話が無くても run の updated_at を打ち続ける心拍スレッド。

    心拍は従来 execution_events の保存時にしか打たれず、発話のない長いツール実行
    （90秒超のスクリプト等）の間に run_service.get_current_run の stale sweep が
    実行中の run を failed に誤判定し、ライブ表示が消えていた（current-run は
    フロントから2秒間隔でポーリングされるので必ず踏む）。イベントの有無に
    依存しない心拍で「本当に死んだ run」だけが掃除されるようにする。

    Returns: stop用 Event（set() で停止）。run_id が無ければ何もしない。
    """
    stop = threading.Event()
    if not run_id:
        return stop

    def _beat() -> None:
        while not stop.wait(_RUN_HEARTBEAT_INTERVAL):
            _heartbeat_run_sync(run_id)

    threading.Thread(target=_beat, daemon=True).start()
    return stop


def _tool_detail(inp, limit: int = 4000) -> str:
    """Readable detail of a tool call's input for the expandable tool row.
    Picks the most useful field (command / file content / edit text / query),
    falling back to compact JSON, and caps the size so ai_context stays small.
    """
    if not inp:
        return ""
    if not isinstance(inp, dict):
        return str(inp)[:limit]
    if isinstance(inp.get("old_string"), str) and isinstance(inp.get("new_string"), str):
        # an edit: what changed, as diff lines (the app colours - red and + green)
        import difflib
        lines = [l for l in difflib.unified_diff(inp["old_string"].splitlines(), inp["new_string"].splitlines(), lineterm="", n=1)
                 if not l.startswith(("---", "+++"))]
        if lines:
            return "\n".join(lines)[:limit]
    for key in ("command", "content", "new_string", "code", "query", "prompt", "pattern"):
        v = inp.get(key)
        if isinstance(v, str) and v.strip():
            return v[:limit]
    try:
        s = json.dumps(inp, ensure_ascii=False)
    except Exception:
        s = str(inp)
    return s[:limit]


_DECL_CHECK_MARK = "[宣言未登録の自動確認]"
_DECL_WATCH_TOOLS = {"watch", "schedule_followup"}


def _check_unregistered_declaration(sb, room_id: str, content: str, blocks: list) -> None:
    """嘘宣言の決定論的チェッカー: 返答本文に「見張りを入れておきます」等の
    宣言パターンがあるのに、そのターンで watch / schedule_followup が一度も
    呼ばれていない場合、60秒後の矯正起床を機械が登録する（登録し忘れたまま
    眠ることを構造的に不可能にする）。

    判断はダンに残す設計: 機械は「宣言文字列あり×登録ツール呼び出しなし」という
    事実の照合しかしない。起こされたダンが登録するか、不要なら WATCH_NO_CHANGE
    で黙って終わる（無言化が誤検知の安全弁になる）。
    実例: 2026-08-26夜「明日の朝10時に聞く見張りを入れておきます」と宣言したのに
    未登録で、翌朝何も起きなかった（財布紛失ルーム）。
    """
    import re as _re
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    try:
        text = content or ""
        matched = None
        # P1: 「見張り/リマインド/続報/予約 を入れ・登録し ます/ました」系（完了主張の嘘も拾う）
        m = _re.search(
            r"(見張り|リマインド|続報|フォローアップ)[^\n。]{0,12}(入れ|登録|立て|設定|予約)(て|して)?(おき|し)?ま(す|した)",
            text,
        )
        if m:
            matched = m.group(0)
        else:
            # P2: 文単位判定 — 同一文内に「未来時刻マーカー」と「約束動詞（非過去）」が
            # 両方あれば宣言とみなす。時刻と動詞の間に長い目的語が挟まっても拾える
            # （固定距離窓は「10時にEpic Gamesの二段階認証が有効のままかを確認します」
            # を取りこぼした実測があるため撤廃）。
            future_re = _re.compile(
                r"明日|今夜|今晩|後で|あとで|のちほど|後ほど|[0-9０-９]{1,3}\s*(分後|時間後)|[0-9０-９]{1,2}\s*時(半|[0-9０-９]{1,2}分)?\s*(に|頃|過ぎ)"
            )
            verb_re = _re.compile(
                r"(確認|チェック|聞き|見に行き|様子を見|報告|連絡)(し|しに行き|に行き)?ます"
            )
            for sent in _re.split(r"[。\n]", text):
                if future_re.search(sent) and verb_re.search(sent):
                    matched = sent.strip()[:60]
                    break
        if not matched:
            return
        tool_names = {b.get("name", "") for b in (blocks or []) if b.get("type") == "tool"}
        if tool_names & _DECL_WATCH_TOOLS:
            return  # 宣言と同一ターンで登録済み＝正常
        from app.services.followups import TABLE as _FU_TABLE, create_watch as _create_watch
        # ループ天井: 同じ部屋への矯正起床は24時間に3回まで
        day_ago = (_dt.now(_tz.utc) - _td(hours=24)).isoformat()
        recent = (
            sb.table(_FU_TABLE).select("note")
            .eq("room_id", room_id).gte("created_at", day_ago).execute().data or []
        )
        if sum(1 for r in recent if _DECL_CHECK_MARK in (r.get("note") or "")) >= 3:
            _cli_debug("decl-check: 24h corrective cap reached, skipping")
            return
        member = (
            sb.table("chat_room_members").select("user_id")
            .eq("room_id", room_id).limit(1).execute().data
        )
        uid = member[0]["user_id"] if member else None
        note = (
            f"{_DECL_CHECK_MARK} あなたは直前の返答で「{matched}」と宣言したが、"
            "そのターンで watch / schedule_followup による登録が確認できなかった。"
            "宣言を守るため、今すぐ watch(action=\"create\") で宣言どおりの時刻・内容の"
            "見張り・予約を登録すること。既に別の形で登録済み、または実は登録不要だと"
            "判断できる場合は、本文を正確に「WATCH_NO_CHANGE」とだけ書いて終わること。"
            "登録した場合も改めてユーザーへ報告し直す必要はない（登録の宣言は済んでいる）。"
            "本文は「WATCH_NO_CHANGE」のみとし、見張り登録のツール呼び出しだけを行うこと。"
        )
        res = _create_watch(room_id, uid, "at", note, delay_seconds=60)
        _cli_debug(f"decl-check: promise without registration -> corrective watch {res.get('id')} ({matched[:30]!r})")
    except Exception as e:  # noqa: BLE001
        _cli_debug(f"decl-check failed (non-fatal): {e}")


# A reply to a message the user withdrew by cancelling (Dan had not read it) is not kept, whichever path the turn took.
# The turn's input is noted when it starts; a cancel notes the withdrawn words; the save checks both.
_turn_inputs: Dict[str, tuple] = {}     # room -> (the turn's user input, when it started)
_withdrawn_words: Dict[str, list] = {}  # room -> [(words, when withdrawn)]


def note_turn_input(room_id: str, content: str) -> None:
    _turn_inputs[room_id] = (content or "", time.time())


def note_withdrawn(room_id: str, texts) -> None:
    now = time.time()
    kept = [(w, t) for w, t in _withdrawn_words.get(room_id, []) if now - t < 600]
    def words(text):   # the first line of what was written (attachment markers are worded differently in the turn's input)
        lines = [l.strip() for l in (text or "").splitlines() if l.strip() and not l.strip().startswith("[添付")]
        return lines[0][:60] if lines else ""
    _withdrawn_words[room_id] = kept + [(words(x), now) for x in texts if words(x)]


def _last_message_sender(room_id: str) -> Optional[str]:
    """部屋の最後の発言の送り手（human / ai / system）。読めなければ None（その時は👍をそのまま保存する）。"""
    try:
        from app.services.supabase_client import get_supabase_client
        rows = (get_supabase_client().client.table("chat_messages").select("sender_type")
                .eq("room_id", room_id).order("created_at", desc=True).limit(1).execute().data or [])
        return rows[0].get("sender_type") if rows else None
    except Exception as e:
        _cli_debug(f"[REPLY] last sender lookup failed (room {room_id[:8]}): {e}")
        return None


def _answers_withdrawn(room_id: str) -> bool:
    content, started = _turn_inputs.get(room_id, ("", 0.0))
    return any(words and words in content and at >= started for words, at in _withdrawn_words.get(room_id, []))


def _just_before_iso(iso: str) -> Optional[str]:
    """ISO 時刻の 1 ミリ秒前を返す（並び順で「その直前」に置くため）。読めなければ None。"""
    import re
    from datetime import timedelta
    try:
        raw = (iso or "").strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        # DB（PostgREST）は秒の小数の末尾の 0 を省いて返す（例 16.1801）。Python 3.10 の fromisoformat は
        # 小数が 3 桁か 6 桁でないと読めないので 6 桁にそろえる（2026-10-13: ここで読めず、追い連絡の
        # 直前に置く目印が効かずに予備の置き方へ落ちていた）。
        raw = re.sub(r"\.(\d{1,6})(?=[+\-]|$)", lambda m: "." + m.group(1).ljust(6, "0"), raw, count=1)
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt - timedelta(milliseconds=1)).isoformat()
    except Exception:
        return None


def _tidy_room_browser(room_id: str) -> None:
    """ターンが答えで終わった: 部屋のブラウザは操作していたタブだけ残し、窓を画面の外へ戻す（browser_lifecycle）。
    2026-10-16: 使い終わったタブと窓が本人の画面に残り続け、見ていない動画のタブが CPU を使っていた。"""
    def run():
        try:
            from app.services.browser_lifecycle import tidy_after_turn
            tidy_after_turn(room_id)
        except Exception as exc:
            _cli_debug(f"[BROWSER] tidy after the turn failed (room {room_id[:8]}): {exc}")

    threading.Thread(target=run, daemon=True, name=f"browser-tidy-{room_id[:8]}").start()


def _show_draft_cards(sb: Any, room_id: str, proposal_ids: list) -> None:
    """返事の文に印だけ書かれた送信案を、カードの行として部屋に出す。まだ送っていない案だけ。
    本人の最後の発言より後に同じカードが出ていれば、重ねて出さない。"""
    from app.services.room_log import append as append_room_log
    try:
        pending = {
            row["id"] for row in (
                sb.table("dan_proposals").select("id,status").in_("id", proposal_ids).execute().data or []
            ) if row.get("status") == "pending"
        }
        recent = (
            sb.table("chat_messages").select("sender_type,content").eq("room_id", room_id)
            .order("created_at", desc=True).limit(30).execute().data or []
        )
        shown = set()
        for row in recent:
            if row.get("sender_type") in ("human", "user"):
                break
            shown.add((row.get("content") or "").strip())
        for pid in proposal_ids:
            line = f"[送信案: {pid}]"
            if pid in pending and line not in shown:
                append_room_log(room_id, line, sender_type="ai", sender_id=None)
    except Exception as e:  # noqa: BLE001
        _cli_debug(f"[REPLY] draft cards not shown (room {room_id[:8]}): {e}")


def _save_ai_message_sync(
    room_id: str,
    content: str,
    reasoning_steps: Optional[list] = None,
    reasoning_full: Optional[list] = None,
    blocks: Optional[list] = None,
    created_at: Optional[str] = None,
    turn_id: Optional[str] = None,
    ends_turn: bool = False,
    run_id: Optional[str] = None,
) -> Any:
    """CLIスレッドからAI応答をchat_messagesに直接保存（sync）。disconnect時は1度だけリトライ。

    成功時は保存された行のメッセージID(str)を返す（idが取れない場合はTrue）。失敗=False。
    IDはSSEの ai_message イベントでフロントに渡し、ポーリング取得行とキャッシュ上で
    同一視させるために使う（合成IDだと同じ回答が二重表示される）。

    created_at: 明示指定時はその時刻で保存（既定はDBの now()）。ストリーミング経路が
    「ターン開始時刻」を渡すために使う。保存=ターン終了時刻だと、追い連絡で割り込まれた
    ターンの回答が追い連絡より後ろにずれて時系列が崩れるのを防ぐ。
    """
    from app.services.supabase_client import get_supabase_client
    from app.services.chat_service import record_message_delivery_sync
    from app.services.artifact_url_guard import sanitize_artifact_public_urls
    from app.services.cancellation import CancellationRegistry

    if CancellationRegistry.is_run_cancelled(room_id, run_id):
        return False

    if _answers_withdrawn(room_id):
        _cli_debug(f"[CANCEL] reply not saved: the message it answers was withdrawn (room {room_id[:8]})")
        return False
    from app.agent.reply_text import is_silent_reply
    if is_silent_reply(content):
        # 「伝えることは無い」の返事（app/agent/reply_text.py）。保存も通知もしない。どのモデルの経路もここを通る。
        if ends_turn:
            turn_flow.turn_answered(room_id)
        _cli_debug(f"[REPLY] silent reply not saved (room {room_id[:8]})")
        return False
    from app.agent.reply_text import is_reaction, is_stray_reaction
    if is_reaction(content) and is_stray_reaction(content, _last_message_sender(room_id)):
        # 本人の発言に答えていない番の👍（裏の知らせで起こされた番）。押す先が無く、ダン自身の発言に付いて見えるので保存しない。
        if ends_turn:
            turn_flow.turn_answered(room_id)
        _cli_debug(f"[REPLY] reaction with no owner message to react to, not saved (room {room_id[:8]})")
        return False
    content = sanitize_artifact_public_urls(content)
    # 返事の文に混ざった送信案の印は文から外し、保存の後にカードだけの行として出す（message_media.split_draft_cards）。
    from app.services.message_media import split_draft_cards
    prose, draft_cards = split_draft_cards(content)
    if draft_cards and prose:
        content = prose
    else:
        draft_cards = []   # 印だけの返事は、そのままカードになる
    if blocks:
        from app.services.message_media import portable   # the phone draws from blocks, not from content
        blocks = [
            {**b, "text": portable(sanitize_artifact_public_urls(split_draft_cards(b.get("text", ""))[0]))}
            if isinstance(b, dict) and b.get("type") == "text"
            else b
            for b in blocks
        ]

    # この保存がターンの最後の答えなら、保存の前に部屋を「作業していない」にし、答えと同じ知らせで画面に
    # 伝える。画面は答えを出すのと同時に作業中の表示を止める（2026-10-14: 答えの後に1〜4秒残っていた）。
    turn_end = {"run_id": run_id, "at": turn_flow.turn_answered(room_id)} if ends_turn else None
    if ends_turn:
        _tidy_room_browser(room_id)

    ai_context: Optional[dict] = None
    if reasoning_steps:
        ai_context = {"reasoning_steps": reasoning_steps}
        if reasoning_full:
            ai_context["reasoning_full"] = reasoning_full
    # 時系列ブロック（text/tool を順序保持）。フロントのインライン時系列描画用。
    if blocks:
        ai_context = ai_context or {}
        ai_context["blocks"] = blocks
    if turn_id:
        ai_context = ai_context or {}
        ai_context["turn_id"] = turn_id
    # Client-assigned primary key. The disconnect retry below re-sends the
    # same payload; if attempt 1 actually landed (response lost), attempt 2
    # now fails with 23505 instead of inserting an identical second row.
    msg_id_local = str(uuid.uuid4())
    from app.services.message_media import normalize
    content = normalize(content)   # files Dan names show on the owner's screen (message_media)
    insert_data = {
        "id": msg_id_local,
        "room_id": room_id,
        "sender_id": None,
        "sender_type": "ai",
        "content": content,
    }
    if created_at:
        insert_data["created_at"] = created_at
    if ai_context:
        insert_data["ai_context"] = ai_context

    for attempt in (1, 2):
        try:
            sb = get_supabase_client().client if attempt == 1 else _fresh_supabase_client()
            result = sb.table("chat_messages").insert(insert_data).execute()
            if result.data:
                msg_id = result.data[0].get("id")
                # Bump unread for room members so the sidebar/mobile show an
                # indicator. This is the same bookkeeping ChatService.send_*
                # does via _record_message_delivery; without it, AI replies
                # stay invisible as "unread" because we bypass the service.
                # 押し込み同期（ワーカースレッドから呼ぶ。購読者のループへ threadsafe に渡る）
                try:
                    from app.services.room_feed import publish_message
                    publish_message(room_id, {**result.data[0], "sender_name": "ダン"}, turn_end=turn_end)
                except Exception:  # noqa: BLE001
                    pass
                record_message_delivery_sync(sb, room_id, msg_id, content=content)
                # 嘘宣言チェッカー: blocks が渡された保存（＝ターン確定の本文）のみ対象。
                if blocks is not None:
                    _check_unregistered_declaration(sb, room_id, content, blocks)
                if draft_cards:
                    _show_draft_cards(sb, room_id, draft_cards)
                _cli_debug(
                    f"_save_ai_message_sync OK (attempt {attempt}): msg_id={msg_id or '?'}"
                )
                return msg_id or True
            _cli_debug(f"_save_ai_message_sync: insert returned no data (attempt {attempt})")
            if attempt == 2:
                return False
        except Exception as e:
            if attempt == 1 and _is_disconnect_error(e):
                _cli_debug(f"_save_ai_message_sync disconnect, retrying: {e}")
                continue
            if attempt == 2 and _is_duplicate_key_error(e):
                # Attempt 1 reached the server; the row exists under our id.
                _cli_debug(f"_save_ai_message_sync: first attempt had landed (dup key on retry): msg_id={msg_id_local}")
                try:
                    record_message_delivery_sync(sb, room_id, msg_id_local, content=content)
                except Exception:
                    pass
                return msg_id_local
            _cli_debug(f"_save_ai_message_sync failed (attempt {attempt}): {e}")
            return False
    return False


def _build_runtime_contract_section() -> str:
    """Build runtime contract for CLI chat from one versioned template file."""
    from app.agent.v2.tools import (
        SkillRegistry,
        get_all_skill_tools,
    )
    from app.agent.runtime_contract import render_runtime_contract

    cli_builtin_tools = ["read_file", "write_file", "edit_file", "bash", "glob", "grep"]
    mcp_tools = get_all_skill_tools()
    mcp_tool_names = [tool.get("name", "") for tool in mcp_tools if tool.get("name")]
    hidden_skills = {"self-dev"}
    skill_entries = sorted(
        [
            f"{skill.name}: {skill.description}"
            for skill in SkillRegistry.list_all()
            if skill.name not in hidden_skills
        ],
    )

    return render_runtime_contract(
        cli_builtin_tools=cli_builtin_tools,
        mcp_tools=mcp_tool_names,
        available_skills=skill_entries,
        logger=logger,
    )


def _build_language_alignment_section(latest_user_message: str = "", user_messages: str = "") -> str:
    """Reply in the user's language, judged by Dan from the conversation. A character count used to decide it: a kanji-only
    message such as 「今作業中？」 was taken for Chinese and the whole turn came out in Chinese (2026-10-04)."""
    return (
        "## Language\n\n"
        "Write everything the user sees (your reply) in the language the user "
        "normally speaks with you. If a message is clearly written in a different language, answer that message in its "
        "language. A short message (kanji only, \"OK\", a URL) is not a change of language."
    )


def _build_system_prompt(
    title: str,
    description: str,
    status: str,
    user_messages: str = "",
    latest_user_message: str = "",
    room_id: str = "",
    user_id: str = "",
    include_room_role: bool = True,
    answer_shapes: bool = False,
) -> str:
    """
    Build CLI system prompt.

    answer_shapes: add the answer-shapes section (```openui-lang parts) — only for turns whose reply is
    drawn by the room's chat screen (process_message_cli callers that pass answer_shapes=True). Voice
    (dan_core.shared), the editor (editor_runtime), the external window (collab) and every other caller
    leave it off: those surfaces cannot draw a part or answer one.

    Base identity is minimal — domain-specific behavior is loaded via
    check_skill (e.g. project skill) at runtime.
    """
    from app.agent.bootstrap_context import (
        get_core_prompt, load_all_bootstrap_files, load_active_plan,
        load_artifact_descriptions, load_artifact_publish_state,
    )

    parts = []

    parts.append(get_core_prompt())

    if room_id and user_id and include_room_role:
        try:
            from app.services.command_center import room_instructions
            role = room_instructions(room_id, user_id)
            if role:
                parts.append(role)
        except Exception:
            logger.warning('Could not load command-center role', exc_info=True)

    # Shared memory/rules context used across chat turns.
    bootstrap = load_all_bootstrap_files()
    if bootstrap:
        parts.append(bootstrap)

    # 保存済み個人情報のマスク一覧（実値は出さない）。
    # 「一度教われば二度と聞かない」を実現するため毎ターン注入する。値は固定的なので
    # プロンプトキャッシュが効き、レイテンシへの影響は無視できる。
    if user_id:
        try:
            from app.services.personal_info_service import build_personal_info_prompt_section
            pinfo_section = build_personal_info_prompt_section(user_id)
            if pinfo_section:
                parts.append(pinfo_section)
        except Exception:
            pass

    # Runtime contract: tool/skill visibility and behavior policy.
    parts.append(_build_runtime_contract_section())
    parts.append(_build_language_alignment_section(latest_user_message, user_messages))
    parts.append(
        "## Room State Rule\n\n"
        "- Treat `<room_state>` and `<conversation_so_far>` as DAN's authoritative "
        "DB-backed state for the current room.\n"
        "- Claude CLI transcripts are only a resumable cache. If they are missing, "
        "stale, reset, or contradictory, prefer the room-specific DB context.\n"
        "- For underspecified follow-ups such as continue/resume/where were we, "
        "infer the active task from the room DB context before asking the user. "
        "Do not fall back to global Claude history."
    )

    # Project context is appended only when project metadata exists.
    # NOTE: title is intentionally excluded to prevent the LLM from
    #       mistaking an auto-generated title for the current task
    #       after context compaction.
    if (description or "").strip():
        parts.append(_CLI_PROJECT_TEMPLATE.format(
            description=description,
            status=status,
        ))

    # Artifact descriptions — injected before plan for context.
    if room_id:
        from app.services.gdoc_events import room_context as gdoc_room_context
        document_history = gdoc_room_context(room_id)
        if document_history:
            parts.append(document_history)

    artifact_desc = load_artifact_descriptions(room_id=room_id)
    if artifact_desc:
        parts.append(artifact_desc)

    # Publish state of this room's artifacts so Dan knows what is already live
    # (and stops asking "shall I publish?" for already-published sites).
    artifact_state = load_artifact_publish_state(room_id=room_id)
    if artifact_state:
        parts.append(artifact_state)

    # Approved plan injection is experimental. Keep it switchable so we can
    # compare observer-backed memory against a lean Codex-like runtime.
    if _env_flag("DAN_PLAN_INJECTION_ENABLED", False):
        active_plan = load_active_plan(room_id=room_id)
        if active_plan:
            parts.append(active_plan)

    # Keep placement knowledge contextual, not a mandatory production itinerary.
    parts.append(
        "## Deliverables\n"
        "For editable websites, read D:/done/.claude/skills/build/SKILL.md. "
        "Keep one site under one artifacts/<slug> with nested routes, stable edit IDs "
        "and artifact-specific identity. Other deliverables do not need the build skill. "
        "Use the registered artifact URL and verify the actual publication state. "
        "Dan infrastructure and user deliverables are separate scopes. "
        "For changes to Dan itself, read D:/done/AGENTS.md."
    )
    parts[-1] = _localize_paths(parts[-1])
    parts.append(_ABSOLUTE_RULES)
    # Answer shapes (table / choice buttons / input / steps / chart as ```openui-lang blocks).
    # Generated from the frontend part definitions; the same text on every backend (Claude / Codex),
    # the same condition (answer_shapes) for both.
    shapes = _chat_shapes.chat_shapes_section() if answer_shapes else ""
    if shapes:
        parts.append(shapes)
    parts.append(_BROWSER_AUTH_RULES)
    parts.append(
        "## ブラウザの速度と検証\n"
        "操作結果には画面と要素一覧が既に含まれる。新しい変化を確認する理由がない限り、直後に同じ画面のスクリーンショットを取り直さない。"
        "確認済みの独立した通常入力欄はbrowserのfill_formでまとめ、返された全項目の検証結果を確認する。"
        "依存する入力欄・認証・送信は個別に扱う。実DOMで結果条件が分かるclick/typeにはexpectを指定する。"
        "クリック診断が返ったらreasonとnext_actionを読み、覆っている要素を確認する。座標操作で盲目的に強行しない。"
        "dispatchedが不明なら操作済みの可能性がある。再送信せず画面やwait_forで結果を確認する。"
        "観測済みの候補と結果条件で進められる複数段階はbrowser_plan(expected_url,steps)にまとめる。"
        "候補が複数ならJevが意味照合するが、目的・入力値・許可・最終品質は自分で判断する。"
        "新しい判断が必要な地点で手順を区切る。needs_agentが返ったらcompletedを読み、済んだ操作を繰り返さない。"
        "DOMで成否を判定できる通常操作はobservation=domを選べる。外観・画像・canvasの判断と最終視覚検品は画像を使う。"
        "open_targetで目的ページ固有の表示条件が既知ならreadyを指定すると約6秒の固定猶予を条件待機に置き換えられる。"
        "ready成立だけでログイン成功とは断定せず、認証状態はページの証拠で確認する。"
        "browser_flowが利用可能なら、観測済み候補の間で各画面の状態から次の通常移動を選ぶ小さな目標を任せられる。"
        "各段階の条件が画面の特定箇所に表示される場合は、観測したinstruction_selectorを指定して照合対象を明確にする。"
        "goalと実DOMのuntil条件を指定し、認証・確定操作・未知の候補は自分へ戻す。既知の単一路線にJevを追加しない。"
    )

    return "\n\n".join(parts)
_CLI_PROJECT_TEMPLATE = """## プロジェクト

- 説明: {description}
- ステータス: {status}

### 着手ルール
- 依頼と既存の承認の範囲で実装を進める。新たな範囲変更や未承認の外部行為だけ確認する
- 軽微な質問・調査・修正は事前承認不要、即実行
- 提案書 HTML や提案動画はユーザーが「提案書作って」「提案動画作って」と明示要求した時だけ作る (それ以外はチャット右ペインのライブプレビューで直接成果物を作って会話しながら詰める)"""

_ABSOLUTE_RULES = '## Dan tool conventions\n- Complete the active request after answering side questions. Interpret brief approval in the context of the action already proposed.\n- Store durable user facts with remember_personal_info; retrieve existing values with get_personal_info only when needed. Credentials use save_credentials/get_credentials.\n- For external message drafts use compose_message(action="propose"). If the user has already said in the conversation to send it (the wording agreed or left to you), propose with approved=true (no card is shown) and send in the same turn; otherwise the card lets the user check it. When sending is authorized use action="send" with proposal_id so the user\'s latest edited text is sent. For messages already sent by another route, mark their record with action="mark_sent" to prevent duplicate sending.\n- Shared external conversations use collab_thread(action="create"); replies use compose_message(channel="collab"). Creating a room does not itself authorize contacting people.\n- Future work needs a successful watch registration (at/delay_seconds, interval_seconds or mail_from). Cancel obsolete watches. A running background job or immediate user reply does not need a watch. Never promise post-turn work without an execution mechanism.\n- Move a separate topic with split_to_new_room only when useful and consistent with the user\'s intent; carry the task context in handoff.\n- When the user\'s message is only thanks or a short acknowledgement of your report, with no new information, opinion, evaluation or idea, reply with exactly "👍" and nothing else: it shows as a reaction stamp, with no notification or unread mark. A message that gives feedback, an impression, an evaluation, room for improvement or a hint of the next step is part of the conversation even without a question: reply normally. A short "OK"/"うん"/"いいよ" right after you asked for approval or a choice is approval: start the work instead of 👍. When unsure, reply normally. Work you already promised still gets done after a 👍.\n- While a turn runs, the user\'s chat shows a few lines about the work instead of your tool calls; they say what you are doing only when you write them with progress. When a turn will take three or more tools, call progress with doing before the first of them; each time a step ends, call it with done = what you did and what you found, together with the next doing (Japanese です/ます sentences as the tool describes). Call it at the turns of the work, not after every tool, and not for a one- or two-tool answer. The description you give a command is shown the same way: write it in the user\'s language as what you are doing now (「サーバーの記録を探しています」).\n'


_BROWSER_AUTH_RULES = "## Browser sessions\nUse Dan's browser tool for interactive work and authentication. Begin at the actual target with open_target, reuse authenticated sessions, and never open the room's profile from a separate Playwright process.\nBefore a human handoff, call hold and check success. Preserve the current page during verification; release the hold after completion. session_status checks liveness. Do not close the browser simply because the turn ends.\nFor authentication operations, read D:/done/docs/current/dan-browser-auth.md as needed. Reuse provided codes and stored credentials; never log secrets. Do not change account security settings as a side effect of logging in.\n"


def _get_encryption_key() -> str:
    """Settings（.env）からENCRYPTION_KEYを取得"""
    try:
        from app.config import Settings
        return Settings().ENCRYPTION_KEY or ""
    except Exception:
        return ""


def _build_mcp_config(room_id: str, user_id: str, credentials: Optional[Dict] = None) -> str:
    """MCP設定ファイルをセッション固有のパスに書き出して返す"""
    mcp_json = {
        "mcpServers": {
            "dan-tools": {
                # By path, as codex_runner does: `python` is not on every Core's PATH (2026-10-31〜11-06 this
                # failed to start in every Claude room, so chat Dan had no tools and no parallel work).
                "command": sys.executable,
                "args": [str(PROJECT_ROOT / "app" / "mcp_server.py")],
                # ダンの道具は最初から読み込む。後回し(ToolSearch)だと、ブラウザを使うターンの
                # 83%が「道具の定義を取りに行くだけの往復」(約4秒)から始まっていた。
                "alwaysLoad": True,
                "env": {
                    "DAN_USER_ID": user_id,
                    "DAN_SESSION_ID": room_id,
                    "DAN_CORE_PORT": os.environ.get("DAN_CORE_PORT", "9000"),
                    "DAN_CREDENTIALS": json.dumps(credentials or {}),
                    "DAN_IS_PLANNING": "",
                    "ENCRYPTION_KEY": os.environ.get("ENCRYPTION_KEY", "") or _get_encryption_key(),
                },
            }
        }
    }
    mcp_config_dir = PROJECT_ROOT / ".claude"
    mcp_config_dir.mkdir(parents=True, exist_ok=True)
    # セッションごとに個別ファイル（並行実行時の上書き競合を防止）
    safe_name = room_id.replace("/", "_").replace("\\", "_")
    mcp_config_path = mcp_config_dir / f"mcp_{safe_name}.json"
    mcp_config_path.write_text(json.dumps(mcp_json, indent=2), encoding="utf-8")
    return str(mcp_config_path)


def _cleanup_mcp_config(room_id: str):
    """セッション終了後にMCP設定ファイルを削除する"""
    safe_name = room_id.replace("/", "_").replace("\\", "_")
    config_path = PROJECT_ROOT / ".claude" / f"mcp_{safe_name}.json"
    try:
        config_path.unlink(missing_ok=True)
    except Exception:
        pass


async def attach_timeline_tools(room_id: str, mcp_config_path: str, system_prompt: str,
                                timeline_refs: Optional[List[Dict[str, Any]]] = None,
                                actor: Optional[Dict[str, Any]] = None):
    """Give this turn (or a parallel job of the room) the timeline MCP on a live-updating draft of the room's work.

    Used by the room's own turns and by parallel jobs started in a work room (エディターのピン・ペンの指示,
    app/services/editor_instructions.py) so every Dan of the room edits the timeline the same way.
    Returns (system_prompt, draft or None)."""
    timeline_draft: Optional[Dict[str, Any]] = None
    if not timeline_refs:
        # 作品の部屋（エディターの中の「ダンと制作」）は、どの経路の番（声・見張り・続きの仕事）でもその作品を直せる
        try:
            from app.services.editor_rooms import room_info as _editor_room_info
            _info = await asyncio.to_thread(_editor_room_info, room_id)
            if _info and _info.get("content_id"):
                timeline_refs = [{"content_id": _info["content_id"], "room_id": _info["asset_room_id"]}]
        except Exception:  # noqa: BLE001
            pass
    if timeline_refs:
        # A chat mention supplies an explicit creative artifact.  Give the same
        # normal Dan session a draft-only timeline MCP; its other capabilities
        # remain unchanged and the live sequence is still CAS-protected.
        ref = timeline_refs[0]
        content_id = str(ref.get("content_id") or "")
        if content_id:
            try:
                from app.services import timeline_draft as _timeline_draft
                from app.services.editor_rooms import asset_room as _asset_room
                # 制作の部屋では素材と作品は本体の部屋の物（app/services/editor_rooms.py）
                asset_room_id = str(ref.get("room_id") or "") or _asset_room(room_id)
                # 作ったばかりの作品（中身がまだ空）にも道具を渡す: 空のタイムラインを先に置く
                _timeline_draft.ensure_sequence(asset_room_id, content_id)
                timeline_draft = _timeline_draft.create_draft(
                    asset_room_id, content_id, job_id=f"chat_{uuid.uuid4().hex[:12]}"
                )
                # 道具1回ごとに本番へ出し、開いているエディターに手の動きで見せる（2026-11-12 本人
                # 「喋りながら動画が出来ていく」）。本人の手の編集とぶつかったら上書きせず止まる（CAS）。
                timeline_draft["live_updates"] = True
                # 誰の手の編集か（クリップごとの「最後に動かした人」に出る。app/services/timeline_authors.py）
                timeline_draft["actor"] = actor or {"kind": "dan", "label": "ダン（会話）",
                                                    "job_id": timeline_draft["job_id"]}
                _timeline_draft.save_draft(timeline_draft)
                cfg = json.loads(Path(mcp_config_path).read_text(encoding="utf-8"))
                cfg.setdefault("mcpServers", {})["timeline"] = {
                    "command": sys.executable,
                    "args": [str(PROJECT_ROOT / "app" / "timeline_mcp_server.py")],
                    "env": {
                        "DAN_ROOM_ID": asset_room_id,
                        "DAN_DRAFT_ID": timeline_draft["draft_id"],
                        "DAN_JOB_ID": timeline_draft["job_id"],
                        "DAN_CONTENT_ID": content_id,
                        "PYTHONIOENCODING": "utf-8",
                    },
                }
                Path(mcp_config_path).write_text(json.dumps(cfg), encoding="utf-8")
                title = str(ref.get("title") or content_id)
                system_prompt += (
                    "\n\n## Mentioned timeline\n"
                    f"The user explicitly mentioned the production timeline '{title}' (content_id={content_id}). "
                    "Use mcp__timeline__* to inspect, edit, or export it. Each successful mutating tool call is "
                    "validated and published at once, so the owner watches the timeline change in the open editor; "
                    "build and edit the video ON this timeline (clips that point at source ranges), never by rendering "
                    "a cut file yourself and attaching it. Export a file only when the owner asks or for delivery. "
                    "For a rough cut with many ranges from one recording use append_clips (it lays them out in "
                    "visible one-minute steps). "
                    "Lanes are layers (video/audio only); blur and highlight frames are region clips "
                    "(add_region / set_region); change what the user asked for and adjust the neighbouring clips so the result still connects (timing, length, position, look, flow), leaving unrelated scenes alone; check with render_frame, including the frames just before and after each cut you touched."
                )
                try:
                    from app.services import timeline_live as _tl
                    _ctx = _tl.context_text(asset_room_id, content_id)
                    if _ctx:
                        system_prompt += "\n\n" + _ctx
                except Exception:  # noqa: BLE001
                    pass
                try:
                    from app.services.editor_instructions import room_work_text
                    _work = await asyncio.to_thread(room_work_text, room_id)
                    if _work:
                        system_prompt += "\n\n" + _work
                except Exception:  # noqa: BLE001
                    pass
            except Exception as exc:  # noqa: BLE001
                logger.warning("timeline mention setup failed: %s", exc)
                timeline_draft = None
    return system_prompt, timeline_draft


def _commit_mentioned_timeline_draft(room_id: str, draft: Optional[Dict[str, Any]]) -> Optional[str]:
    """Commit the timeline draft attached to one normal chat turn, if changed."""
    if not draft:
        return None
    # 制作の部屋（エディターの中の「ダンと制作」）の下書きは本体の部屋の素材と作品にある
    room_id = str(draft.get("room_id") or room_id)
    try:
        from app.services import timeline_commands as _timeline_commands
        from app.services import timeline_draft as _timeline_draft
        from app.services.timeline_agent import _read_assets_file

        latest = _timeline_draft.load_draft(room_id, draft["draft_id"])
        if not latest.get("log"):
            return None
        assets = {str(a.get("id")): a for a in _read_assets_file(_timeline_draft._room_dir(room_id))}
        baseline = set(latest.get("baseline_problems") or [])

        def validate(sequence: Dict[str, Any], _unused_room: str) -> List[str]:
            return [p for p in _timeline_commands.validate_sequence(
                sequence, assets, asset_dir=str(_timeline_draft._room_dir(room_id))
            ) if p not in baseline]

        result = _timeline_draft.commit_draft(room_id, draft["draft_id"], validate)
        if result.get("ok"):
            return "タイムラインの変更を検証して反映しました。"
        if result.get("conflict"):
            return "タイムラインは作業中に更新されたため、今回の変更は反映しませんでした。"
        return "タイムラインの変更は検証に通らなかったため、反映しませんでした: " + "; ".join(result.get("problems") or [])
    except Exception as exc:  # noqa: BLE001
        logger.exception("mentioned timeline draft finalization failed")
        return f"タイムライン変更の確定に失敗しました: {exc}"


def _cli_debug(msg: str):
    """CLI thread用ファイルデバッグログ（日付+room_id自動付与）"""
    from datetime import datetime
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    room_id = getattr(_thread_local, "room_id", "")
    prefix = f"[{ts}]"
    if room_id:
        prefix = f"[{ts}] [{room_id[:8]}]"
    with open(PROJECT_ROOT / "cli_runner_debug.log", "a", encoding="utf-8") as f:
        f.write(f"{prefix} {msg}\n")
        f.flush()


_CLAUDE_EXPIRED = "Failed to authenticate: OAuth session expired and could not be refreshed"
_CLAUDE_AUTH_NOTICE = "Claudeの認証で作業が止まりました。"


def _claude_auth_failure(event):
    """Classify provider diagnostics before they become room text or execution events."""
    error = event.get("error")
    if error == "authentication_failed":
        return True
    if isinstance(error, dict):
        if error.get("type") == "authentication_error" or error.get("message") == _CLAUDE_EXPIRED:
            return True
    if event.get("type") == "assistant":
        message = event.get("message") or {}
        return (message.get("model") == "<synthetic>" and
                any(b.get("text") == _CLAUDE_EXPIRED for b in message.get("content", [])))
    return bool(event.get("is_error") and
                (_CLAUDE_EXPIRED in (event.get("errors") or []) or
                 (event.get("result") or event.get("result_text") or "").strip() == _CLAUDE_EXPIRED))


def _room_claude_env():
    from app.core.generations import TOKEN_FILE

    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "ANTHROPIC_API_KEY")}
    try:
        saved = TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        saved = ""
    if saved:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = saved
    return env


def _report_claude_auth_failure(run_id, emit):
    _update_run_sync(run_id, state="failed")
    emit({"type": "error", "code": "claude_auth", "message": _CLAUDE_AUTH_NOTICE})


def _classify_content_blocks(blocks: list) -> list[Dict[str, Any]]:
    """
    assistantメッセージのcontent blocksを分類する。

    Returns:
        list of events: {"type": "tool_use"|"reasoning"|"text", ...}
    """
    events = []

    for block in blocks:
        block_type = block.get("type", "")

        if block_type == "tool_use":
            events.append({
                "type": "tool_use",
                "id": block.get("id", ""),
                "name": block.get("name", ""),
                "input": block.get("input", {}),
            })
        elif block_type == "thinking":
            events.append({
                "type": "reasoning",
                "text": block.get("thinking", ""),
            })
        elif block_type == "text":
            text = block.get("text", "")
            if text.strip():
                # tool_useと同居していてもtextとして扱う
                # coordinatorがresultイベントを最優先するので、途中テキストが混じっても問題ない
                events.append({
                    "type": "text",
                    "text": text,
                })
        elif block_type == "server_tool_use":
            # web_search等のサーバー側ツール
            events.append({
                "type": "tool_use",
                "name": block.get("name", "server_tool"),
                "input": block.get("input", {}),
            })

    return events


def _resolve_claude_cli() -> tuple[Optional[str], Optional[str]]:
    """
    Claude CLI の実行パスを解決する。

    Windows では claude.CMD (バッチファイル) 経由だと引数内の日本語や
    特殊文字が壊れるため、node + cli.js を直接呼び出す。

    Returns:
        (executable, cli_js) - cli_js は .CMD 回避時のみ設定、それ以外は None
    """
    claude_path = shutil.which("claude")
    if not claude_path:
        return None, None

    # .CMD ファイルの場合: node + cli.js で直接実行
    if claude_path.lower().endswith(".cmd"):
        node_path = shutil.which("node")
        npm_dir = os.path.dirname(claude_path)
        cli_js = os.path.join(
            npm_dir, "node_modules", "@anthropic-ai", "claude-code", "cli.js"
        )
        if node_path and os.path.exists(cli_js):
            return node_path, cli_js
        # cli.js が見つからなければ .CMD をそのまま使う（フォールバック）
        return claude_path, None

    # .exe やその他: そのまま使う
    return claude_path, None


def _notify_achievement_poller() -> None:
    """ターン完了を「今日やったこと」ポーラーに知らせて判定を前倒しする (失敗は無視)。"""
    try:
        from app.services.achievement_poller import notify_activity
        notify_activity()
    except Exception:
        pass


def run_oneshot_cli(
    prompt: str,
    model: str = "haiku",
    timeout: int = 60,
    cwd: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
) -> Optional[str]:
    from app.agent.subscription_text import generate
    return generate(prompt, model, timeout, cwd, _run_claude_oneshot, reasoning_effort)


def _run_claude_oneshot(
    prompt: str,
    model: str = "haiku",
    timeout: int = 60,
    cwd: Optional[str] = None,
) -> Optional[str]:
    """Claude CLI を1回だけ起動して短いテキストを生成する軽量ワンショット。

    タイトル/アイコン等の用途。Max 定額プランで動かすため ANTHROPIC_API_KEY を
    env から外して呼ぶ（従量課金を発生させない）。セッション・MCP・カスタム
    システムプロンプトは使わない純粋なテキスト生成。

    同期関数。async から呼ぶ場合は `await asyncio.to_thread(run_oneshot_cli, ...)`。

    Returns:
        生成テキスト（strip 済み）。CLI未検出・タイムアウト・異常終了時は None。
    """
    claude_cmd, cli_js = _resolve_claude_cli()
    if not claude_cmd:
        logger.warning("run_oneshot_cli: claude CLI が見つかりません")
        return None

    cmd = [claude_cmd, cli_js] if cli_js else [claude_cmd]
    # Windows のコマンドライン上限 (約32K) を超える長いプロンプトは stdin で渡す
    # (`claude -p` は引数が無ければ stdin をプロンプトとして読む)。
    use_stdin = len(prompt) > 16000
    cmd.extend(["-p"] if use_stdin else ["-p", prompt])
    cmd.extend([
        "--output-format", "text",
        "--model", model,
        "--dangerously-skip-permissions",
    ])

    # ANTHROPIC_API_KEY を外して Max 定額を強制 / CLAUDECODE で再帰起動防止
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "ANTHROPIC_API_KEY")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["NO_COLOR"] = "1"

    # CLAUDE.md / プロジェクトフック / MCP を巻き込まないよう空の中立 cwd で実行
    run_cwd = cwd or str(_ONESHOT_CWD)

    try:
        proc = subprocess.run(
            cmd,
            input=prompt if use_stdin else "",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=run_cwd,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        logger.warning("run_oneshot_cli: %ss でタイムアウト", timeout)
        return None
    except Exception as e:
        logger.warning("run_oneshot_cli: 起動失敗: %s", e)
        return None

    from app.agent.subscription_text import UsageLimitError
    output = (proc.stdout or "") + (proc.stderr or "")
    event = {"type": "error", "text": output} if proc.returncode else {"text": proc.stdout or ""}
    if _failover.exhausted(event):
        raise UsageLimitError((proc.stdout or "") + (proc.stderr or ""))
    if proc.returncode != 0:
        logger.warning(
            "run_oneshot_cli: exit=%s stderr=%s",
            proc.returncode, (proc.stderr or "")[:300],
        )
        return None

    return (proc.stdout or "").strip() or None


from app.agent import codex_runner as _codex
from app.agent import cli_record as _cli_record
from app.agent import chat_shapes as _chat_shapes
from app.agent import turn_flow
from app.agent import provider_failover as _failover

# Claude CLI models + Codex CLI (ChatGPT sign-in) models, read live from what the providers offer now
# (app/agent/model_catalog.py), so a newly released model shows up without a code change.
# The model decides the backend: ``gpt-*`` → codex_runner, everything else → this file's Claude path.
from app.agent import model_catalog as _model_catalog

_ALLOWED_CLI_MODELS = _model_catalog.AllowedModels()

# Selectable models for the room model switcher (UI order). Read fresh each time it is used.
CLI_MODEL_OPTIONS = _model_catalog.LiveOptions()
# room_id → 保存済みの選択。モデル変更APIで必ず無効化する。
_room_model_cache: Dict[str, str] = {}
# room_id → 保存済みの相談先（projects.metadata.advisor）。モデルと同じ問い合わせで一緒に読む。
_room_advisor_cache: Dict[str, str] = {}


def invalidate_room_model_cache(room_id: Optional[str] = None) -> None:
    """Forget the cached per-room model (called by the model-switch API so the
    NEXT turn picks up the new backend without a core restart)."""
    if room_id is None:
        _room_model_cache.clear()
        _room_advisor_cache.clear()
    else:
        _room_model_cache.pop(room_id, None)
        _room_advisor_cache.pop(room_id, None)


def resolve_room_backend(room_id: Optional[str] = None) -> tuple[str, str]:
    """(model, backend) the next turn of this room will run on."""
    model = _resolve_cli_model(room_id)
    return model, _codex.backend_for_model(model)


def _dotenv_cli_model() -> str:
    """プロジェクト .env の DAN_CLI_MODEL を読む（プロセス環境に無い時の既定）。

    watchdog 経由の自動再起動はユーザー環境変数を引き継がないため、
    .env を正とする (DAN_STREAMING_INPUT と同じ理由)。毎ターン1回の小さな
    ファイル読みなのでキャッシュしない (= 再起動なしで切替が効く)。
    """
    try:
        env_path = Path(__file__).resolve().parents[2] / ".env"
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DAN_CLI_MODEL="):
                return line.split("=", 1)[1].strip().strip('"').strip("'").lower()
    except Exception:
        pass
    return ""


def _dotenv_value(name: str) -> str:
    """プロジェクト .env の任意のキーを読む（_dotenv_cli_model と同じ理由で毎回読む）。無ければ ""。"""
    try:
        env_path = Path(__file__).resolve().parents[2] / ".env"
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# 長い会話を要約せずに短くする（services/claude-plugins/dan-compact）
#
# Claude Code の compact（要約）を、Jev が「もう要らない」と判断した道具の呼び出しと
# 結果だけを捨てた元の会話で置き換える function-hook プラグイン。発言の文章は変えない。
# `--plugin-dir` で起動ごとに渡すだけ（claude plugin install / settings.json は触らない）。
# 付けるのは DAN_COMPACT_JEV が "0" でなく、資格情報サービスから TypeSafe の鍵が取れた時だけ。
# 取れなければ何も付けない＝今までどおり組み込み要約。
# ---------------------------------------------------------------------------
_DAN_COMPACT_PLUGIN_DIR = PROJECT_ROOT / "services" / "claude-plugins" / "dan-compact"
_DAN_COMPACT_ENV_PASSTHROUGH = (
    "DAN_COMPACT_KEEP_THRESHOLD",
    "DAN_COMPACT_MONTHLY_CAP_JPY",
    "DAN_COMPACT_LEDGER_PATH",
    "DAN_COMPACT_AT_PERCENT",
    "DAN_COMPACT_MIN_REDUCTION",
    "DAN_COMPACT_PRESERVE_RECENT",
    "DAN_COMPACT_JPY_PER_MTOKEN",
)
_TYPESAFE_KEY_CACHE_OK_SECONDS = 600.0
_TYPESAFE_KEY_CACHE_MISS_SECONDS = 60.0
_typesafe_key_cache: dict[str, tuple[float, Optional[str]]] = {}
_typesafe_key_cache_lock = threading.Lock()


def _dan_compact_enabled() -> bool:
    """DAN_COMPACT_JEV（既定 "1"）。プロセス環境 → .env の順。"0"/"false"/"no"/"off" で無効。"""
    raw = os.environ.get("DAN_COMPACT_JEV")
    if raw is None or raw.strip() == "":
        raw = _dotenv_value("DAN_COMPACT_JEV")
    if raw is None or raw.strip() == "":
        return True
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _typesafe_api_key_sync(user_id: Optional[str]) -> Optional[str]:
    """資格情報サービスから TypeSafe の鍵を同期的に取る（jev_decisions.py と同じ名前・同じ判定）。

    同期スレッド（_run_cli_in_thread）からも、イベントループ上の経路からも呼べるように、
    ループが動いているスレッドでは別スレッドで asyncio.run する。値はプロセス内で短時間
    キャッシュし、ログ・ファイルには出さない。取れなければ None。
    """
    if not user_id:
        return None
    now = time.monotonic()
    with _typesafe_key_cache_lock:
        cached = _typesafe_key_cache.get(user_id)
        if cached and now < cached[0]:
            return cached[1]

    def read() -> Optional[str]:
        async def lookup() -> Optional[str]:
            from app.services.credentials_service import get_credentials_service
            service = get_credentials_service()
            for name in ("typesafe", "typesafe_jev"):
                value = await service.get_credential(user_id, name)
                if value and value.get("credential_type") == "api_key" and value.get("password"):
                    return value["password"]
            return None
        try:
            return asyncio.run(lookup())
        except Exception as e:  # noqa: BLE001
            _cli_debug(f"[COMPACT] TypeSafe key lookup failed: {type(e).__name__}")
            return None

    key: Optional[str] = None
    try:
        asyncio.get_running_loop()
        loop_here = True
    except RuntimeError:
        loop_here = False
    if loop_here:
        holder: dict[str, Optional[str]] = {}
        t = threading.Thread(target=lambda: holder.__setitem__("key", read()), daemon=True)
        t.start()
        t.join(timeout=15)
        key = holder.get("key")
    else:
        key = read()

    ttl = _TYPESAFE_KEY_CACHE_OK_SECONDS if key else _TYPESAFE_KEY_CACHE_MISS_SECONDS
    with _typesafe_key_cache_lock:
        if len(_typesafe_key_cache) >= 128:
            _typesafe_key_cache.pop(next(iter(_typesafe_key_cache)))
        _typesafe_key_cache[user_id] = (time.monotonic() + ttl, key)
    return key


def _dan_compact_launch(user_id: Optional[str], *, log: bool = True) -> tuple[list[str], dict[str, str]]:
    """Jev 短縮プラグインを付ける時の追加 argv と env。付けない時は ([], {})。

    他の起動オプション・環境変数は変えない（追加だけ）。鍵は env にだけ入れ、ログに出さない。
    log=False は、新しいプロセスを起こさないターンで build_cmd / env を揃えるためだけに呼ぶ時
    （ストリーミング経路の再利用ターン）。判定は同じで、デバッグログだけ出さない。
    """
    debug = _cli_debug if log else (lambda _msg: None)
    if not _dan_compact_enabled():
        debug("[COMPACT] jev plugin off (DAN_COMPACT_JEV=0)")
        return [], {}
    manifest = _DAN_COMPACT_PLUGIN_DIR / ".claude-plugin" / "plugin.json"
    library = _DAN_COMPACT_PLUGIN_DIR / "node_modules" / "fast-jev-compaction" / "dist" / "compact.js"
    if not manifest.exists() or not library.exists():
        debug(f"[COMPACT] jev plugin not attached: plugin files missing under {_DAN_COMPACT_PLUGIN_DIR}")
        return [], {}
    key = _typesafe_api_key_sync(user_id)
    if not key:
        debug("[COMPACT] jev plugin not attached: no TypeSafe key for this user")
        return [], {}
    extra_env: dict[str, str] = {
        "CLAUDE_CODE_ENABLE_FUNCTION_HOOKS": "1",
        "TYPESAFE_API_KEY": key,
    }
    for name in _DAN_COMPACT_ENV_PASSTHROUGH:
        if name in os.environ and os.environ[name].strip():
            continue  # 子プロセスは os.environ のコピーを受け取るので、そのまま届く
        val = _dotenv_value(name)
        if val:
            extra_env[name] = val
    if not (os.environ.get("DAN_COMPACT_LEDGER_PATH") or extra_env.get("DAN_COMPACT_LEDGER_PATH")):
        extra_env["DAN_COMPACT_LEDGER_PATH"] = str(
            Path.home() / ".dan" / "workspace" / "memory" / ".compact_jev_ledger.json"
        )
    shown = {k: v for k, v in extra_env.items() if k != "TYPESAFE_API_KEY"}
    debug(f"[COMPACT] jev plugin attached: --plugin-dir {_DAN_COMPACT_PLUGIN_DIR} env={shown}")
    return ["--plugin-dir", str(_DAN_COMPACT_PLUGIN_DIR)], extra_env


def _streaming_session_is_fresh(existing, cli_model: Optional[str]) -> bool:
    """このターンが新しい CLI プロセスを起こすことになるか。

    無い／死んでいる、に加えて「生きているがモデルが違う」も True。get_or_create_session は
    モデルが違えば生きているセッションでも stop → 新プロセスを起こすので、その起き直しにも
    起動時だけ決める引数（dan-compact の --plugin-dir と env）と DB reseed が付くようにする。
    """
    if existing is None or not existing.is_alive():
        return True
    return getattr(existing, "model", None) != cli_model


def _sync_compaction_for_session(session_id: Optional[str], room_id: str = "") -> int:
    """ターンが閉じた後に、今のセッションの transcript 1 ファイルだけから短縮の記録
    （組み込み要約 / Jev 短縮）を memory に写す。

    ~/.claude/projects の全走査（実測 5,545 ファイルで約 15 秒）はここでは決して呼ばない。
    失敗しても握って 0 を返す（呼び出し元は sentinel 送出後なので、ターンの締めも結果も壊れない）。
    """
    try:
        path = _session_transcript_path(session_id) if session_id else None
        if path is None:
            return 0
        from app.services.compaction_sync import sync_compaction_summaries
        t0 = time.perf_counter()
        synced = sync_compaction_summaries(paths=[path])
        if synced:
            _cli_debug(
                f"[STREAMING] compaction sync: mirrored {synced} from {path.name} "
                f"in {(time.perf_counter() - t0) * 1000:.0f}ms (room {room_id[:8]})"
            )
        return synced
    except Exception as e:  # noqa: BLE001
        _cli_debug(f"[STREAMING] compaction sync skipped (non-fatal): {type(e).__name__}: {e}")
        return 0


def _apply_fable_quota_guard(model: str) -> str:
    """Fable 専用週次枠が閾値超なら opus に退避する (usage_guard 参照)。"""
    if model != "fable":
        return model
    try:
        from app.agent.usage_guard import fable_quota_exhausted
        if fable_quota_exhausted():
            return "opus"
    except Exception as e:  # noqa: BLE001
        logger.debug("fable quota guard failed (keeping fable): %s", e)
    return model


def _resolve_cli_model(room_id: Optional[str] = None) -> str:
    """CLI を起動するモデル名を解決する。

    解決順（上が優先）:
      1. ルーム単位の選択（projects.metadata.model を room_id で引く）
      2. `DAN_CLI_MODEL` 環境変数 → 無ければプロジェクト .env の同名キー
         （全ルーム一括切替用）
      3. "opus"（デフォルト）

    明示的なルーム選択を使用量によって別モデルに置き換えない。
    使用量ガードはルーム選択がない場合の既定モデルにだけ適用する。

    許可リスト外の値は無視して次の手段にフォールバックする（--model への
    不正な引数混入を防ぐ安全弁）。
    """
    model = _model_catalog.current(_resolve_cli_model_raw(room_id))
    if room_id and _model_catalog.current(_room_model_cache.get(room_id)) == model:
        return model
    return _apply_fable_quota_guard(model)


def _resolve_cli_advisor(room_id: Optional[str], model: str) -> Optional[str]:
    """この部屋の Claude Code に付ける相談先（--advisor）。無ければ None。

    projects.metadata.advisor（例 "fable"）を _resolve_cli_model と同じ問い合わせで読んだ控えから引く。
    普段は model（例 opus）で動き、難しい判断の所だけ Claude Code 自身が相談先のモデルに相談する
    （Claude Code の server-side advisor tool。相談先は本体以上の強さのモデルでないと使われない）。
    Codex の部屋・本体と同じモデル・Fable の週の枠が閾値を超えた時は付けない。
    """
    if not room_id:
        return None
    adv = _model_catalog.current(_room_advisor_cache.get(room_id) or "")
    if not adv or adv not in _ALLOWED_CLI_MODELS or _codex.is_codex_model(adv):
        return None
    if _codex.is_codex_model(model) or adv == model:
        return None
    if adv == "fable" and _apply_fable_quota_guard("fable") != "fable":
        return None
    return adv


def _session_model_key(model: str, advisor: Optional[str]) -> str:
    """常駐の会話の作り直しを決める鍵。相談先が変わった時も新しいプロセスで起こし直す。"""
    return f"{model}+advisor={advisor}" if advisor else model


def _resolve_cli_model_raw(room_id: Optional[str] = None) -> str:
    # 1. ルーム単位の選択（新チャット作成時に保存された値）
    if room_id:
        try:
            from app.services.supabase_client import get_supabase_client
            sb = get_supabase_client().client
            res = (
                sb.table("projects").select("metadata")
                .eq("room_id", room_id).limit(1).execute()
            )
            if res.data:
                meta = res.data[0].get("metadata") or {}
                if isinstance(meta, dict):
                    adv = meta.get("advisor")
                    _room_advisor_cache[room_id] = adv.strip().lower() if isinstance(adv, str) else ""
                    m = (meta.get("model") or "").strip().lower()
                    if m:
                        # A saved GPT choice must never turn into Claude just because
                        # this worker's catalog cache has not refreshed yet.
                        if m in _ALLOWED_CLI_MODELS or _codex.is_codex_model(m):
                            _room_model_cache[room_id] = m
                            return m
                        raise ValueError(f"Saved model is unavailable: {m}")
        except ValueError:
            raise
        except Exception:
            # Do not silently answer with another provider on a database failure.
            if room_id in _room_model_cache:
                return _room_model_cache[room_id]
            raise

    # 2. 環境変数 → .env による全ルーム一括切替
    env = (os.environ.get("DAN_CLI_MODEL") or "").strip().lower()
    if env in _ALLOWED_CLI_MODELS:
        return env
    dotenv = _dotenv_cli_model()
    if dotenv in _ALLOWED_CLI_MODELS:
        return dotenv

    # 3. デフォルト
    return "opus"


def _build_cli_cmd(
    claude_cmd: str,
    cli_js: Optional[str],
    mcp_config_path: str,
    system_prompt: str,
    resume_session_id: Optional[str] = None,
    fork_session: bool = False,
    model: str = "opus",
    extra_args: Optional[list[str]] = None,
    debug_file: Optional[str] = None,
    advisor: Optional[str] = None,
) -> list[str]:
    """CLIコマンドライン引数を組み立てる（extra_args は末尾に足すだけ。例: --plugin-dir）。
    debug_file は担当自身の詳しい記録（通信のやり直し・見切り・誤り）の置き場所（cli_record）。"""
    if cli_js:
        cmd = [claude_cmd, cli_js]
    else:
        cmd = [claude_cmd]

    cmd.extend([
        "-p",
        "--output-format", "stream-json",
        "--include-partial-messages",
        "--verbose",
        "--dangerously-skip-permissions",
        "--model", model,
        "--mcp-config", mcp_config_path,
        "--append-system-prompt", system_prompt,
        # headless subprocess では interactive UI が無いので以下2つは機能しない
        # → モデルが呼ばないよう無効化。質問はテキストで、計画はメッセージ本文に書く運用に寄せる。
        "--disallowedTools", "ExitPlanMode,AskUserQuestion",
        # parallel work in one room: a file is written by one piece of work at a time (work_locks)
        "--settings", _work_locks.hook_settings(),
    ])

    if resume_session_id:
        cmd.extend(["--resume", resume_session_id])
        if fork_session:
            cmd.append("--fork-session")

    if extra_args:
        cmd.extend(extra_args)

    if advisor:
        cmd.extend(["--advisor", advisor])

    if debug_file:
        cmd.extend(["--debug-file", debug_file])

    return cmd


_CLI_ARG_SYSTEM_PROMPT_LIMIT = 8000


def _prepare_cli_launch_payload(system_prompt: str, content: str) -> tuple[str, str]:
    """Avoid Windows CreateProcess argument length failures.

    Claude Code receives --append-system-prompt as a command-line argument.
    Large accumulated runtime context can exceed the Windows command line limit
    before the process starts. In that case, keep a short system prompt and move
    the full runtime context into stdin.
    """
    if len(system_prompt or "") <= _CLI_ARG_SYSTEM_PROMPT_LIMIT:
        return system_prompt, content

    short_prompt = (
        "Follow the runtime instructions included at the top of stdin. "
        "Treat <runtime_system_context> as system-level guidance, then handle "
        "the <user_request>."
    )
    expanded_content = (
        "<runtime_system_context>\n"
        f"{system_prompt}\n"
        "</runtime_system_context>\n\n"
        "<user_request>\n"
        f"{content}\n"
        "</user_request>"
    )
    return short_prompt, expanded_content


def _run_cli_process(
    cmd: list[str],
    content: str,
    env: dict,
    room_id: str,
    event_queue: thread_queue.Queue,
    user_id: Optional[str] = None,
    project_id: Optional[str] = None,
    run_id: Optional[str] = None,
    turn_id: Optional[str] = None,
    cwd: Optional[str] = None,
) -> Optional[dict]:
    """
    CLIプロセスを1回実行し、イベントをキューに送る。

    Returns:
        result データ（リトライ判定用）。プロセスが結果を返さなかった場合は None。
    """
    from app.services.cancellation import CancellationRegistry
    CancellationRegistry.check_run_cancelled_raise(room_id, run_id)
    session_id_captured = None
    final_text_parts = []
    result_data = None
    auth_failed = threading.Event()
    turn_id = turn_id or str(uuid.uuid4())
    reasoning_steps_acc = []  # DB-first: reasoning短縮ラベル蓄積
    reasoning_full_acc = []   # DB-first: reasoning全文蓄積
    # 時系列ブロック: text / tool を「起きた順」に保持し、AIメッセージの
    # ai_context.blocks として保存する。フロントはこれをインライン時系列で描画
    # （最後のテキストだけでなく途中のテキストも回答として表示する）。
    turn_blocks: list = []
    written_file_paths: list[str] = []

    # --include-partial-messages による重複を防ぐ
    # メッセージIDごとに「処理済みブロックのスナップショット」を記録
    # ブロック数だけでなく内容変更も検出するため、各ブロックのハッシュを保持する
    processed_block_snapshots: Dict[str, list] = {}
    # tool_use は ID 単位で一度だけ送信（partial でハッシュが揺れても重複しない）
    emitted_tool_use_ids: set = set()

    popen_start = time.perf_counter()
    process = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd or str(CLI_WORKSPACE),
        env=env,
        encoding="utf-8",
        errors="replace",
        creationflags=_NO_WINDOW,
    )
    latency_message = (
        "[DAN_LATENCY] room=%s popen_started=%.3fs cmd_args=%s cwd=%s"
        % (
            room_id,
            time.perf_counter() - popen_start,
            len(cmd),
            cwd or CLI_WORKSPACE,
        )
    )
    logger.info(
        "%s",
        latency_message,
    )
    _latency_debug(latency_message)

    # プロセスを追跡dictに登録（旧プロセスがあればkill）
    old_process = register_cli_process(room_id, run_id, process)
    if old_process is not None:
        _cli_debug(f"Killing orphaned process PID={old_process.pid} before registering new PID={process.pid}")
        _terminate_process(old_process)

    _cli_debug(f"CLI process started: PID={process.pid}")

    if CancellationRegistry.is_run_cancelled(room_id, run_id):
        _terminate_process(process)
        unregister_cli_process(room_id, process)
        CancellationRegistry.check_run_cancelled_raise(room_id, run_id)

    try:
        process.stdin.write(content)
        process.stdin.close()
    except Exception as e:
        _cli_debug(f"stdin write error: {e}")

    # stderrドレインスレッド: stderrを継続的に読み捨ててバッファ満杯によるデッドロックを防ぐ
    # （stderrバッファが満杯になるとプロセスがwrite()でブロックし、stdoutも止まる）
    def _drain_stderr():
        try:
            for line in process.stderr:
                line = line.strip()
                if line:
                    if line == _CLAUDE_EXPIRED:
                        auth_failed.set()
                    _cli_debug(f"CLI stderr: {line[:200]}")
                    _cli_record.stray_line(room_id, "claude", line, source="stderr")
        except Exception:
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    # Watchdog: stdout に N 秒イベントが流れなければ hang とみなし強制終了する。
    # Bash の長時間コマンド (例: npm install / Whisper / ffmpeg encode) を許容するため
    # デフォルト 10 分。tool_result が来ない間 (= 実際に hang) に発火する。
    # 元は 5 分 (300s) だったが、Whisper CPU 推論などで 5 分超えが発生したため拡張 (2026-05-10)。
    #
    # 特例: Task (サブエージェント) 呼び出し中は別 Claude Code インスタンスが
    # 裏で 10〜20 分走りうる。その間 dan 本体は沈黙するので通常閾値だと誤発火する。
    # → Task in-flight 中は閾値を 30 分に延長。
    WATCHDOG_TIMEOUT_NORMAL = 600         # seconds (10 min)
    WATCHDOG_TIMEOUT_TASK_ACTIVE = 1800   # 30 min: Task サブエージェント実行中の特例
    _last_activity = [time.time()]
    _watchdog_fired = [False]
    _task_active = [False]  # Task tool が走ってる間 True
    # プロセス終了後、stdout が EOF に達するまでの猶予。これを超えても EOF が来ない
    # 場合、孫プロセスが書き込み端を握って EOF が来ないと判断し、ブロック中の
    # reader スレッドを見捨ててメインループを抜ける。
    STDOUT_EOF_GRACE = 20   # seconds

    def _current_timeout() -> int:
        return WATCHDOG_TIMEOUT_TASK_ACTIVE if _task_active[0] else WATCHDOG_TIMEOUT_NORMAL

    def _watchdog():
        while process.poll() is None:
            time.sleep(15)
            threshold = _current_timeout()
            elapsed = time.time() - _last_activity[0]
            if elapsed > threshold:
                _watchdog_fired[0] = True
                _cli_debug(
                    f"WATCHDOG: no stdout activity for {elapsed:.0f}s "
                    f"(threshold {threshold}s, task_active={_task_active[0]}), "
                    f"killing PID={process.pid}"
                )
                try:
                    event_queue.put({
                        "type": "error",
                        "message": (
                            f"dan が {threshold//60} 分応答停止したため強制終了しました。"
                            "外部コマンド (git push の credential 待ち等) でハングした可能性があります。"
                            "もう一度メッセージを送ってください。"
                        ),
                    })
                except Exception:
                    pass
                _terminate_process(process)
                return

    watchdog_thread = threading.Thread(target=_watchdog, daemon=True)
    watchdog_thread.start()

    # stdout は専用 daemon スレッドで読み、行をキューに流す。プロセスが終了しても
    # 孫プロセス (ffmpeg / MCP / ツールのヘルパー) が stdout の書き込み端を継承した
    # まま生き残ると EOF が来ず readline() が永久ブロックする。Windows ではこの
    # 同期 read を別スレッドからキャンセルできない (fd を閉じても保留中の ReadFile は
    # 解除されない) ため、読み取り自体を隔離する。メインはキューから timeout 付きで
    # 取り出し、プロセス終了後 STDOUT_EOF_GRACE 秒新着が無ければ、ブロック中の reader を
    # 見捨てて先へ進む (reader は daemon なのでプロセス終了時に道連れで消える)。
    # これにより、本番で観測した「動画は完成したのにジョブが running のままハングする」
    # 事象を根絶する。
    _stdout_queue: "thread_queue.Queue" = thread_queue.Queue()

    def _stdout_reader():
        try:
            while True:
                raw = process.stdout.readline()
                if not raw:
                    break  # EOF
                _stdout_queue.put(raw)
        except (ValueError, OSError):
            pass
        finally:
            _stdout_queue.put(None)  # 番兵: ストリーム終了 or reader 死亡

    stdout_thread = threading.Thread(target=_stdout_reader, daemon=True)
    stdout_thread.start()

    _proc_exited_at: list = [None]
    while True:
        try:
            line = _stdout_queue.get(timeout=1.0)
        except thread_queue.Empty:
            # 新着なし。プロセスが生きている間は既存の idle watchdog が長時間ハングを
            # 監視するのでここでは抜けない。プロセスが終了済みで、終了後
            # STDOUT_EOF_GRACE 秒経っても新たな行が来ない場合のみ、孫がパイプを握って
            # EOF が来ないと判断し、ブロック中の reader を見捨ててループを抜ける。
            if process.poll() is not None:
                if _proc_exited_at[0] is None:
                    _proc_exited_at[0] = time.time()
                elif time.time() - _proc_exited_at[0] > STDOUT_EOF_GRACE:
                    _cli_debug(
                        f"stdout: PID={process.pid} exited (code={process.returncode}) but no "
                        f"EOF within {STDOUT_EOF_GRACE}s; abandoning blocked reader thread."
                    )
                    break
            continue
        if line is None:
            break  # EOF 番兵 — ストリーム正常終了
        _last_activity[0] = time.time()
        line = line.strip()
        if not line:
            continue

        # RAW stdout ログは冗長なため通常無効
        # _cli_debug(f"RAW stdout: {line[:300]}")

        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            _cli_debug(f"Non-JSON line: {line[:100]}")
            _cli_record.stray_line(room_id, "claude", line)
            continue

        msg_type = data.get("type", "")

        if msg_type == "assistant" and _claude_auth_failure(data):
            auth_failed.set()
            continue
        if msg_type == "assistant":
            message_data = data.get("message", {})
            msg_id = message_data.get("id", "unknown")
            blocks = message_data.get("content", [])
            block_types = [b.get("type", "?") for b in blocks]
            _cli_debug(f"Assistant msg_id={msg_id} blocks: {block_types} (count={len(blocks)})")

            # partial messages では同じ msg_id で徐々にブロックが増える
            # 各ブロックのハッシュを比較して、新規または変更されたブロックだけ処理する
            def _block_hash(b: dict) -> str:
                """ブロックの内容を識別するハッシュ"""
                bt = b.get("type", "")
                if bt == "text":
                    return f"text:{b.get('text', '')}"
                elif bt == "thinking":
                    return f"thinking:{b.get('thinking', '')}"
                elif bt == "tool_use":
                    return f"tool_use:{b.get('id', '')}:{b.get('name', '')}"
                elif bt == "server_tool_use":
                    return f"server_tool_use:{b.get('name', '')}"
                return f"{bt}:{str(b)[:100]}"

            current_hashes = [_block_hash(b) for b in blocks]
            prev_hashes = processed_block_snapshots.get(msg_id, [])

            # 新規ブロック: インデックスがprev範囲外のもの
            # 変更ブロック: 同じインデックスだがハッシュが異なるもの
            new_blocks = []
            for i, block in enumerate(blocks):
                if i >= len(prev_hashes):
                    # 新規追加されたブロック
                    new_blocks.append(block)
                elif current_hashes[i] != prev_hashes[i]:
                    # 内容が変更されたブロック
                    new_blocks.append(block)

            processed_block_snapshots[msg_id] = current_hashes

            if not new_blocks:
                _cli_debug(f"  No new/changed blocks (prev={len(prev_hashes)}, now={len(blocks)})")
                continue

            _cli_debug(f"  Processing {len(new_blocks)} new/changed blocks (total={len(blocks)}, prev={len(prev_hashes)})")
            classified = _classify_content_blocks(new_blocks)

            for ev in classified:
                # tool_use は ID 単位で一度だけ送信
                if ev["type"] == "tool_use":
                    tool_id = ev.get("id", "")
                    if tool_id and tool_id in emitted_tool_use_ids:
                        continue
                    if tool_id:
                        emitted_tool_use_ids.add(tool_id)
                    try:
                        from app.services.chat_artifact_registration import (
                            add_written_path,
                            written_paths_from_tool,
                        )
                        for written in written_paths_from_tool(ev.get("name", ""), ev.get("input", {})):
                            add_written_path(written_file_paths, written)
                    except Exception as e:
                        _cli_debug(f"artifact path tracking failed: {e}")
                    # Task 系ツールが呼ばれている間は watchdog 閾値を延長
                    # Task 以外のツールに切り替わったらサブエージェント完了扱いでリセット
                    tool_name = ev.get("name", "")
                    task_tools = ("Task", "TaskCreate", "TaskOutput", "TaskGet", "TaskList", "TaskUpdate", "TaskStop")
                    if tool_name in task_tools:
                        _task_active[0] = True
                    else:
                        _task_active[0] = False
                _cli_debug(f"  Event: type={ev['type']}, name={ev.get('name', '')}, text_len={len(ev.get('text', ''))}")
                if ev["type"] == "tool_use":
                    _mark_interim(final_text_parts)
                silent_text = ev["type"] == "text" and _is_silent_text(ev.get("text"))
                if ev["type"] == "text":
                    final_text_parts.append(ev["text"])
                    if ev.get("text", "").strip() and not silent_text:
                        turn_blocks.append({"type": "text", "text": ev["text"]})
                if not silent_text:   # 印だけの文は画面へ流さない（返事の決め手としては final_text_parts に残す）
                    event_queue.put(ev)

                # DB-first: CLIスレッドから直接DB保存（SSE断線対策）
                if project_id:
                    if ev["type"] == "tool_use":
                        from app.api.project_routes import _format_tool_label
                        tool_label = _format_tool_label(ev.get("name", ""), ev.get("input", {}))
                        _save_execution_event_sync(
                            room_id, "tool_use", project_id=project_id, run_id=run_id,
                            turn_id=turn_id,
                            tool_name=ev.get("name", ""),
                            tool_label=tool_label,
                            tool_input=ev.get("input", {}),
                        )
                        reasoning_steps_acc.append(f"🔧 {tool_label}")
                        turn_blocks.append({
                            "type": "tool",
                            "name": ev.get("name", ""),
                            "label": tool_label,
                            "detail": _tool_detail(ev.get("input", {})),
                        })
                    elif ev["type"] == "reasoning" and ev.get("text", "").strip():
                        # 思考は返事の文として出さない。日本語の要約だけ、作業中の1行用に kind=thinking で残す
                        # （英語の思考は残さない。app/agent/activity_line.py thinking_text）
                        reasoning_full_acc.append(ev.get("text", ""))
                        _save_thinking_event(room_id, project_id, run_id, turn_id, ev.get("text", ""))
                    elif ev["type"] == "text":
                        # テキスト出力（日本語の独り言）はプロセスモニターに表示
                        text_preview = ev.get("text", "").strip()
                        if text_preview and len(text_preview) > 10:
                            _save_execution_event_sync(
                                room_id, "reasoning", project_id=project_id, run_id=run_id,
                                turn_id=turn_id,
                                content=text_preview,
                            )
                            reasoning_steps_acc.append(text_preview)
                            reasoning_full_acc.append(text_preview)

        elif msg_type == "result":
            session_id_captured = data.get("session_id")
            cost_usd = data.get("cost_usd", 0)
            duration_ms = data.get("duration_ms", 0)
            num_turns = data.get("num_turns", 0)
            is_error = data.get("is_error", False)
            result_text = data.get("result", "")
            errors = data.get("errors", [])

            result_data = {
                "session_id": session_id_captured,
                "is_error": is_error,
                "num_turns": num_turns,
                "errors": errors,
                "result_text": result_text,
                "final_text_parts": final_text_parts,
                "cost": cost_usd,
                "duration_ms": duration_ms,
                "reasoning_steps": reasoning_steps_acc,
                "reasoning_full": reasoning_full_acc,
                "turn_blocks": turn_blocks,
                "written_file_paths": list(written_file_paths),
            }

            _cli_debug(
                f"ResultMessage: cost={cost_usd}, turns={num_turns}, "
                f"error={is_error}, text_len={len(result_text or '')}, "
                f"errors={errors}, result_text={result_text[:300] if result_text else '(empty)'}"
            )

        elif msg_type == "error":
            error_msg = data.get("error", {})
            error_text = error_msg.get("message", str(error_msg)) if isinstance(error_msg, dict) else str(error_msg)
            _cli_debug(f"CLI error event: {error_text[:200]}")
            if _claude_auth_failure(data) or error_text == _CLAUDE_EXPIRED:
                auth_failed.set()
            else:
                event_queue.put({"type": "error", "message": error_text})

        elif msg_type == "system":
            session_id_captured = data.get("session_id", session_id_captured)
            # セッションIDを即座にDBへ保存（プロセス強制終了時にresultが来なくても--resumeできるように）
            if session_id_captured:
                _save_session(room_id, session_id_captured)
                _update_run_sync(run_id, claude_session_id=session_id_captured)
            _cli_debug(f"System message: session_id={session_id_captured}")

    # プロセスを追跡dictから削除（自分のプロセスだけ。新プロセスが既に登録されている場合は触らない）
    unregister_cli_process(room_id, process)

    return_code = process.wait(timeout=30)
    _cli_debug(f"CLI process exited with code {return_code}")

    if return_code != 0:
        stderr_thread.join(timeout=1)
    if auth_failed.is_set() and (not result_data or result_data.get("is_error")):
        return {**(result_data or {}), "is_error": True, "error": "authentication_failed"}
    if return_code != 0 and result_data is None:
        # stderrはドレインスレッドが読んでいるので、ここではログのみ
        event_queue.put({"type": "error", "message": f"CLI exited with code {return_code}"})

    return result_data


def _should_retry_without_resume(result_data: Optional[dict], used_resume: bool) -> bool:
    """resumeを使った実行が失敗し、フレッシュセッションでリトライすべきかを判定する。

    セッションIDを消してリトライするのは「セッション自体が見つからない」場合のみ。
    ツールのフリーズやMCPクラッシュ（result_data=None, exit code 1）では
    セッションは無事なので消してはいけない。
    """
    if not used_resume:
        return False
    # result_dataがNone = CLIがresultを出さずに終了（ツールのハング等）
    # → セッション自体は正常な可能性が高い。消さない。
    if result_data is None:
        return False
    # エラーの場合: セッションが見つからないエラーだけリトライ
    if result_data.get("is_error", False):
        errors = result_data.get("errors", [])
        error_text = " ".join(str(e) for e in errors).lower()
        result_text = (result_data.get("result_text") or "").lower()
        combined = error_text + " " + result_text
        # 「セッションが見つからない」系のエラー → セッションクリアしてリトライ
        if "no conversation found" in combined or "session" in combined and "not found" in combined:
            return True
        # 「Prompt is too long」「Out of memory」→ 会話履歴が肥大化。セッションクリアしてリトライ
        if "prompt is too long" in combined or "out of memory" in combined:
            return True
        # thinking ブロック改変の 400 → resume 中の transcript が壊れている。
        # 同じ transcript を消さずに再 resume すると毎ターン同じ 400 で詰まるので、
        # セッションを捨ててフレッシュにリトライ（DB再シードで文脈は保持される）。
        if _is_thinking_desync_error(combined):
            return True
        # その他のエラー（ツール失敗、APIエラー等）→ セッションは消さない
        return False
    return False


def _defer_quota_result(result, room_id, project_id, run_id, skip_save, emit):
    if not _failover.exhausted(result):
        return False
    partial = _failover.partial_text(result)
    blocks = [b for b in result.get("turn_blocks", [])
              if b.get("type") != "text" or not _failover.exhausted({"text": b.get("text", ""), "is_error": True})]
    if not skip_save and (partial or blocks):
        _save_ai_message_sync(room_id, partial or "利用上限までの作業記録", blocks=blocks,
                              ends_turn=False, run_id=run_id,
                              created_at=datetime.now(timezone.utc).isoformat())
    emit({"type": "result", "is_error": True, "quota_exhausted": True,
          "text": result.get("result_text") or result.get("result") or "利用上限",
          "partial_text": partial})
    return True


def _run_cli_in_thread(
    content: str,
    system_prompt: str,
    mcp_config_path: str,
    room_id: str,
    event_queue: thread_queue.Queue,
    user_id: Optional[str] = None,
    resume_session_id: Optional[str] = None,
    project_id: Optional[str] = None,
    run_id: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    skip_save: bool = False,
    cwd: Optional[str] = None,
    model: Optional[str] = None,
):
    """
    別スレッドでCLI subprocessを実行する。
    JSON streamを1行ずつ読み、イベントをキューに入れる。

    セッション再開が失敗した場合（セッションが見つからない等）、
    保存済みセッションIDをクリアして新規会話として自動リトライする。
    """
    from app.services.cancellation import CancellationRegistry, CancelledError
    _thread_local.room_id = room_id
    _cli_debug(f"Thread started for room {room_id}")
    turn_id = str(uuid.uuid4())

    claude_cmd, cli_js = _resolve_claude_cli()
    if not claude_cmd:
        event_queue.put({"type": "error", "message": "claude CLI が見つかりません。npm i -g @anthropic-ai/claude-code でインストールしてください。"})
        event_queue.put(_SENTINEL)
        return

    # CLAUDECODE: Claude Code の再帰起動を防止
    # ANTHROPIC_API_KEY: CLIがMax planサブスク（定額）ではなくAPI従量課金を使うのを防止
    env = _room_claude_env()
    env["DAN_SESSION_ID"] = room_id
    env["DAN_ROOM_ID"] = room_id
    env["DAN_LOCK_OWNER"] = "room:" + room_id
    env["CLAUDE_CODE_ENABLE_TASKS"] = "true"
    # Claude Code は黙って作業が続くと「近況を伝えて」と差し込み、途中の「〇〇を調べています」を書かせる。
    # チャットは作業中の1行を画面が出すので止める（2026-10-23。triBool なので "0" で切れる）
    env["CLAUDE_CODE_SILENT_TURN_REMINDER"] = "0"
    if project_id:
        env["DAN_PROJECT_ID"] = project_id

    # Hang 防止: 子プロセス (git, npm, gcloud 等) が GUI/対話入力を要求すると subprocess は永久 hang する。
    # 全部「対話無効化」して即時失敗させる。
    env["GIT_TERMINAL_PROMPT"] = "0"            # git: credential GUI を出さない
    env["GIT_ASKPASS"] = "echo"                 # git: パスワード入力を空文字で即返す
    env["GCM_INTERACTIVE"] = "Never"            # git-credential-manager: GUI 完全抑止
    env["GH_PROMPT_DISABLED"] = "1"             # gh CLI: 確認 prompt を出さない
    env["NPM_CONFIG_YES"] = "true"              # npm: 確認を all-yes
    env["CI"] = "1"                             # 大半のツールが CI モードで非対話化される
    env["DEBIAN_FRONTEND"] = "noninteractive"   # apt 系 (WSL 経由など)
    env["NO_COLOR"] = "1"                       # 出力ノイズ削減 (パイプ詰まり緩和)

    # .env にしか定義されていない変数を settings から補完
    # （os.environ には入らないため、CLIやMCPサーバーに渡らず Supabase アクセスが失敗する）
    from app.config import settings
    for key, val in [
        ("SUPABASE_URL", settings.SUPABASE_URL),
        ("SUPABASE_KEY", settings.SUPABASE_KEY),
        ("SUPABASE_SERVICE_ROLE_KEY", settings.SUPABASE_SERVICE_ROLE_KEY),
    ]:
        if val and key not in env:
            env[key] = val

    result_data = None
    done_saved = False
    # 無音ツール実行中も run を stale sweep から守る心拍（finallyで停止）
    _hb_stop = _start_run_heartbeat(run_id)
    try:
        # 履歴肥大ガード: --resume するトランスクリプトが大きすぎると、最初のトークンまで
        # 数分かかる（巨大プロンプトの再prefill）。閾値を超えたらセッションを手放し、
        # DB の直近会話を要約して文脈を引き継いだ上で新規セッションとして開始する。
        # 会話本体は chat_messages に残るので文脈は失われない。
        # 根本対策: --resume の前に古いスクリーンショットを退避する。画像はトランスクリプト
        # 肥大の主因（1枚 ~125KB）で、古い画像は文脈価値がほぼ無いのに毎ターン再prefillされ、
        # 初動の遅延とモデルの反復崩壊（"court" 連発）を招く。直近 N 枚だけ残して古い画像を
        # テキストプレースホルダに置換する。会話スレッドは保たれるので文脈は失われない。
        if resume_session_id:
            _compact_transcript_images(resume_session_id)

        # 退避してもなお巨大なら（画像以外のテキストで肥大）、従来どおりセッションを手放して
        # DB から reseed する保険に乗せる。
        if resume_session_id and _transcript_exceeds_limit(resume_session_id):
            _tx_path = _session_transcript_path(resume_session_id)
            try:
                _tx_size = _tx_path.stat().st_size if _tx_path else -1
            except Exception:
                _tx_size = -1
            _cli_debug(
                f"Transcript for session {resume_session_id} is {_tx_size} bytes "
                f"(>= {_TRANSCRIPT_RESET_BYTES}); dropping session and reseeding from DB"
            )
            _clear_cli_session(room_id)
            resume_session_id = None
            reseed = _build_reseed_context(room_id, project_id=project_id)
            if reseed:
                content = _wrap_latest_user_message(reseed, content)

        # 1回目: セッション再開を試みる（中断後はfork-sessionで新規セッション分岐）
        need_fork = room_id in _interrupted_rooms
        if need_fork:
            _interrupted_rooms.discard(room_id)
        cli_model = model or _resolve_cli_model(room_id)
        cli_advisor = _resolve_cli_advisor(room_id, cli_model)
        launch_system_prompt, launch_content = _prepare_cli_launch_payload(system_prompt, content)
        # 長い会話を要約せずに短くする Jev プラグイン（鍵が取れた時だけ付く。他の引数・env は不変）
        compact_args, compact_env = _dan_compact_launch(user_id)
        env.update(compact_env)
        _cli_record.prune()
        cmd = _build_cli_cmd(claude_cmd, cli_js, mcp_config_path, launch_system_prompt, resume_session_id, fork_session=need_fork, model=cli_model, extra_args=compact_args, advisor=cli_advisor,
                             debug_file=_cli_record.debug_file_path(room_id))
        _cli_debug(f"CLI attempt 1 (resume={resume_session_id is not None}, fork={need_fork}, prompt len={len(content)})")

        result_data = _run_cli_process(
            cmd,
            launch_content,
            env,
            room_id,
            event_queue,
            user_id=user_id,
            project_id=project_id,
            run_id=run_id,
            turn_id=turn_id,
            cwd=cwd,
        )
        CancellationRegistry.check_run_cancelled_raise(room_id, run_id)

        # セッション再開失敗 → セッションをクリアしてリトライ
        if _should_retry_without_resume(result_data, used_resume=resume_session_id is not None):
            errors = result_data.get("errors", []) if result_data else []
            _cli_debug(f"Resume failed (result_data={'None' if result_data is None else 'error'}): {errors}. Clearing session and retrying without resume.")

            # 古いセッションIDをクリア
            _cli_sessions.pop(room_id, None)
            _sessions_in_db.pop(room_id, None)
            try:
                from app.services.supabase_client import get_supabase_client
                sb = get_supabase_client().client
                sb.table("cli_sessions").delete().eq("room_id", room_id).execute()
            except Exception as e:
                _cli_debug(f"Failed to clear session from DB: {e}")

            # 2回目: 新規会話として実行
            retry_content = content
            if "<conversation_so_far>" not in retry_content:
                reseed = _build_reseed_context(room_id, project_id=project_id)
                if reseed:
                    retry_content = _wrap_latest_user_message(reseed, content)
            retry_system_prompt, retry_launch_content = _prepare_cli_launch_payload(system_prompt, retry_content)
            cmd = _build_cli_cmd(claude_cmd, cli_js, mcp_config_path, retry_system_prompt, resume_session_id=None, model=cli_model, extra_args=compact_args, advisor=cli_advisor,
                                 debug_file=_cli_record.debug_file_path(room_id))
            _cli_debug(f"CLI attempt 2 (fresh session, prompt len={len(retry_content)})")

            result_data = _run_cli_process(
                cmd,
                retry_launch_content,
                env,
                room_id,
                event_queue,
                user_id=user_id,
                project_id=project_id,
                cwd=cwd,
                run_id=run_id,
                turn_id=turn_id,
            )
            CancellationRegistry.check_run_cancelled_raise(room_id, run_id)

        # 最終結果をキューに送る
        if result_data and _claude_auth_failure(result_data):
            _report_claude_auth_failure(run_id, event_queue.put)
            return
        if result_data and _defer_quota_result(result_data, room_id, project_id, run_id,
                                                skip_save, event_queue.put):
            return
        if result_data:
            session_id = result_data.get("session_id")
            is_error = result_data.get("is_error", False)
            result_text = result_data.get("result_text", "")
            final_text_parts = result_data.get("final_text_parts", [])
            errors = result_data.get("errors", [])

            # 成功時のみセッションIDを保存
            if session_id and not is_error:
                _save_session(room_id, session_id)
                _update_run_sync(run_id, claude_session_id=session_id)

            # エラー時はerrorsの内容をテキストに含める
            text = _resolve_reply(result_text or "\n".join(final_text_parts), final_text_parts)
            # parse-error poison / thinking-desync: replace the CLI's cryptic
            # English with a localized recovery notice AND drop the poisoned
            # session so the NEXT turn starts fresh (reseeded from the DB),
            # mirroring the streaming path. Without the clear, --resume would
            # replay the contaminated transcript and loop on the same error.
            if is_error and _is_parse_error_text(result_text):
                text = _recovery_message("parse_error", _detect_user_lang(content))
                _clear_cli_session(room_id)
            elif is_error and _is_thinking_desync_error(result_text):
                text = _recovery_message("thinking_desync", _detect_user_lang(content))
                _clear_cli_session(room_id)
            elif not is_error and _has_tool_call_leak(text):
                # 成功扱いに化けた汚染ターン（「court」リーク）。回答の保存は
                # そのまま行い、セッションだけ手放して次ターンを新規+reseedに
                # する（放置すると次ターンが漏れた書式を真似して再発する）。
                _clear_cli_session(room_id)
                _cli_debug(f"tool-call text leak on successful turn; session cleared (room {room_id[:8]})")
            if is_error and not text and errors:
                text = f"CLIエラー: {'; '.join(errors)}"

            # CLIが思考ブロックのみで終わった場合(text空)もフォールバックを必ず保存する。
            # ここでスキップするとSSEハンドラ側のフォールバック保存パスに依存することになり、
            # ちょうどSupabaseがdisconnectedのときにメッセージが完全に失われ、
            # ユーザーは「終わった？」と催促するまで応答を受け取れなくなる。
            if not text.strip():
                text = "（内部思考のみで応答テキストが生成されませんでした。もう一度お試しください。）"

            # DB-first: CLIスレッドからAI応答を保存（SSE断線対策）
            # SSEハンドラに依存せず、ここで確実にDBに書き込む
            text, result_data["turn_blocks"] = _tidy_reply(text, result_data.get("turn_blocks", []), content)
            cli_saved = False
            CancellationRegistry.check_run_cancelled_raise(room_id, run_id)
            if not skip_save:
                reasoning = result_data.get("reasoning_steps", [])
                reasoning_full_list = result_data.get("reasoning_full", [])
                blocks = result_data.get("turn_blocks", [])
                cli_saved = _save_ai_message_sync(
                    room_id, text, reasoning, reasoning_full_list, blocks=blocks,
                    turn_id=turn_id, **turn_flow.turn_end(run_id),
                )
                _cli_debug(f"AI message DB save: cli_saved={cli_saved}, text_len={len(text)}")

            written_paths = result_data.get("written_file_paths", [])
            if user_id and project_id and written_paths:
                try:
                    from app.services.chat_artifact_registration import (
                        register_written_chat_artifacts_sync,
                    )

                    created = register_written_chat_artifacts_sync(
                        written_paths,
                        room_id,
                        project_id,
                        user_id,
                    )
                    if created:
                        _cli_debug(
                            "Registered chat artifacts from CLI thread: "
                            + ",".join(row.get("slug", "?") for row in created)
                        )
                except Exception as e:
                    _cli_debug(f"CLI artifact registration failed: {e}")

            # Queue-first: フロントエンドを即座にアンブロックする。
            # cli_saved=True の場合、SSEハンドラはDB保存をスキップしてクライアント送信のみ行う。
            event_queue.put({
                "type": "result",
                "text": text,
                "session_id": session_id,
                "cost": result_data.get("cost", 0),
                "turns": result_data.get("num_turns", 0),
                "duration_ms": result_data.get("duration_ms", 0),
                "is_error": is_error,
                "cli_saved": bool(cli_saved),
                "saved_message_id": cli_saved if isinstance(cli_saved, str) else None,
                "turn_id": turn_id,
            })
            if project_id:
                _save_execution_event_sync(
                    room_id,
                    "done",
                    project_id=project_id,
                    run_id=run_id,
                    turn_id=turn_id,
                    content="completed",
                )
            _update_run_sync(run_id, state="failed" if is_error else "completed")
    except CancelledError:
        done_saved = True
        _update_run_sync(run_id, state="paused")
        event_queue.put({"type": "cancelled", "stopped": False})
    except Exception as e:
        import traceback
        from app.services.cancellation import CancellationRegistry
        error_detail = f"{type(e).__name__}: {e}\n{traceback.format_exc()}"
        _cli_debug(f"ERROR: {error_detail}")
        event_queue.put({"type": "error", "message": error_detail})
        done_saved = True  # finallyで二重保存しないためのフラグ
        if project_id:
            _save_ai_message_sync(
                room_id,
                f"処理中にエラーが発生しました。もう一度お試しください。\n（{type(e).__name__}）",
                turn_id=turn_id, **turn_flow.turn_end(run_id),
            )
            _save_execution_event_sync(
                room_id,
                "done",
                project_id=project_id,
                run_id=run_id,
                turn_id=turn_id,
                content="error",
            )
        _update_run_sync(
            run_id,
            state="paused" if CancellationRegistry.is_cancelled(room_id) else "failed",
        )
    finally:
        _hb_stop.set()
        # セーフティネット: 正常パス(result_data)もexceptパス(done_saved)も通らなかった場合
        # = CLIがresultを出す前に静かに終了した場合
        if project_id and not result_data and not done_saved:
            from app.services.cancellation import CancellationRegistry
            was_cancelled = (CancellationRegistry.is_run_cancelled(room_id, run_id)
                             or (cancel_event is not None and cancel_event.is_set()))
            _cli_debug(f"Safety net: CLI exited without result (cancelled={was_cancelled})")
            # キャンセル時はSSE側(chat_routes.py)が「（中断されました）」を保存するので重複しない
            if not was_cancelled:
                _save_ai_message_sync(
                    room_id,
                    "処理が中断されました。もう一度お試しください。",
                    turn_id=turn_id, **turn_flow.turn_end(run_id),
                )
            done_content = "cancelled" if was_cancelled else "interrupted"
            _save_execution_event_sync(
                room_id,
                "done",
                project_id=project_id,
                run_id=run_id,
                turn_id=turn_id,
                content=done_content,
            )
            _update_run_sync(
                run_id,
                state="paused" if was_cancelled else "failed",
            )
        _cleanup_mcp_config(room_id)
        # コンパクションサマリーをdaily memoryにミラーリング
        try:
            from app.services.compaction_sync import sync_compaction_summaries
            synced = sync_compaction_summaries()
            if synced:
                _cli_debug(f"Compaction sync: mirrored {synced} summary(ies)")
        except Exception as e:
            _cli_debug(f"Compaction sync error (non-fatal): {e}")
        _cli_debug("Sending sentinel")
        event_queue.put(_SENTINEL)
        # CLIスレッド終了時にCancellationRegistryを確実に解除
        # cancel_eventが渡されている場合は自分のEventだけ解除（新スレッドのEventを消さない）
        try:
            from app.services.cancellation import CancellationRegistry
            if cancel_event is not None:
                CancellationRegistry.unregister_if_match(room_id, cancel_event)
            else:
                CancellationRegistry.unregister(room_id)
        except Exception:
            pass


def _make_autonomous_sink(room_id: str, user_id: str, project_id: Optional[str], session, parent_run_id: Optional[str] = None) -> Any:
    """Receiver for CLI-INITIATED turns (background task finished while the room
    was idle). Runs in the session reader thread. Mirrors the essentials of the
    per-call streaming sink: classify → persist execution events under a fresh
    `background_wake` run (so the live UI shows the work) → save the ai_message
    on result. No SSE consumer exists; the frontend picks the turn up through
    the same run/event polling that renders poller-fired turns."""
    state: Dict[str, Any] = {
        "turn_blocks": [], "final_text_parts": [], "reasoning_steps_acc": [],
        "reasoning_full_acc": [], "turn_start": None, "turn_id": None, "run_id": None,
    }

    def _ensure_run() -> None:
        if state["run_id"] or not project_id:
            return
        try:
            import asyncio as _a
            from app.services.run_service import RunService
            run = _a.run(RunService().create_run(
                project_id=project_id, room_id=room_id,
                metadata={"started_by": "background_wake"}, parent_run_id=parent_run_id,
            ))
            state["run_id"] = run["id"]
            _cli_debug(f"[AUTOWAKE] run {run['id'][:8]} created for CLI-initiated turn (room {room_id[:8]})")
        except Exception as e:  # noqa: BLE001
            _cli_debug(f"[AUTOWAKE] run creation failed (room {room_id[:8]}): {e}")

    def sink(raw_ev: Dict[str, Any]) -> None:
        try:
            rtype = raw_ev.get("type")
            if rtype == "assistant" and _claude_auth_failure(raw_ev):
                return
            if rtype == "assistant":
                if state["turn_start"] is None:
                    state["turn_start"] = datetime.now(timezone.utc).isoformat()
                    state["turn_id"] = str(uuid.uuid4())
                    _ensure_run()
                blocks = (raw_ev.get("message") or {}).get("content") or []
                for ev in _classify_content_blocks(blocks):
                    if ev["type"] == "text":
                        txt = ev.get("text", "")
                        if txt.strip():
                            state["final_text_parts"].append(txt)
                            state["turn_blocks"].append({"type": "text", "text": txt})
                            state["reasoning_steps_acc"].append(txt.strip())
                            state["reasoning_full_acc"].append(txt.strip())
                            if project_id:
                                _save_execution_event_sync(room_id, "reasoning", project_id=project_id, run_id=state["run_id"], turn_id=state["turn_id"], content=txt.strip())
                    elif ev["type"] == "tool_use":
                        _mark_interim(state["final_text_parts"])
                        from app.api.project_routes import _format_tool_label
                        tool_label = _format_tool_label(ev.get("name", ""), ev.get("input", {}))
                        state["turn_blocks"].append({"type": "tool", "name": ev.get("name", ""), "label": tool_label, "detail": _tool_detail(ev.get("input", {}))})
                        state["reasoning_steps_acc"].append(f"🔧 {tool_label}")
                        if project_id:
                            _save_execution_event_sync(room_id, "tool_use", project_id=project_id, run_id=state["run_id"], turn_id=state["turn_id"], tool_name=ev.get("name", ""), tool_label=tool_label, tool_input=ev.get("input", {}))
                    elif ev["type"] == "reasoning":
                        _save_thinking_event(room_id, project_id, state["run_id"], state["turn_id"], ev.get("text", ""))
            elif rtype == "system":
                sid = raw_ev.get("session_id")
                if sid:
                    _save_session(room_id, sid)
            elif rtype == "result":
                text = _resolve_reply((raw_ev.get("result") or "") or "\n".join(state["final_text_parts"]), state["final_text_parts"])
                # ghost-bubble guard: an empty autonomous turn saves nothing
                if not _claude_auth_failure(raw_ev) and (text.strip() or state["turn_blocks"]):
                    _save_ai_message_sync(
                        room_id,
                        text.strip() or "（バックグラウンド作業の続きを実行しました）",
                        state["reasoning_steps_acc"],
                        state["reasoning_full_acc"],
                        blocks=state["turn_blocks"],
                        created_at=datetime.now(timezone.utc).isoformat(),   # placed when finished (docs/current/chat-timeline-definition.md)
                        turn_id=state["turn_id"] or str(uuid.uuid4()),
                        ends_turn=False,   # work in the background, not the chat's turn
                    )
                if project_id and state["run_id"]:
                    _save_execution_event_sync(room_id, "done", project_id=project_id, run_id=state["run_id"], turn_id=state["turn_id"], content="failed" if raw_ev.get("is_error") else "completed")
                    _update_run_sync(state["run_id"], state="failed" if raw_ev.get("is_error") else "completed")
                state.update({
                    "turn_blocks": [], "final_text_parts": [], "reasoning_steps_acc": [],
                    "reasoning_full_acc": [], "turn_start": None, "turn_id": None, "run_id": None,
                })
        except Exception as e:  # noqa: BLE001
            _cli_debug(f"[AUTOWAKE] sink error (room {room_id[:8]}): {e}")

    return sink


async def _process_via_streaming_session(
    room_id: str,
    user_id: str,
    content: str,
    system_prompt: str,
    mcp_config_path: str,
    project_id: Optional[str],
    run_id: Optional[str],
    skip_save: bool,
    cwd: Optional[str],
    resume_session_id: Optional[str] = None,
    model: Optional[str] = None,
) -> AsyncIterator[Dict[str, Any]]:
    """DAN_STREAMING_INPUT path (flag-gated). Runs the turn through a
    persistent stream-json session so follow-ups can be injected at the next
    step boundary. Reuses the SAME classify/save helpers as the one-shot path;
    the one-shot path itself is untouched.

    The session also gets a room-scoped BACKGROUND SINK: when the CLI wakes
    itself between turns (a background task finished while the room was idle —
    the same native wake interactive Claude Code has, empirically confirmed
    2026-07-24), those CLI-initiated turns are classified and saved through it
    instead of being dropped. That is what lets Dan continue work the moment a
    long job finishes, with no poller and no user poke.

    When `resume_session_id` is set, a freshly (re)started session resumes that
    saved Claude conversation with `--resume`, so dan-core restarts (and the
    idle-hang teardown) no longer wipe the room's context. The streaming path
    keeps no other history, so this is what makes it survive a restart the way
    the one-shot path always has.
    """
    from app.agent.streaming_session import get_or_create_session

    claude_cmd, cli_js = _resolve_claude_cli()
    if not claude_cmd:
        yield {"type": "error", "message": "claude CLI が見つかりません"}
        return

    cli_model = model or _resolve_cli_model(room_id)
    cli_advisor = _resolve_cli_advisor(room_id, cli_model)
    session_key = _session_model_key(cli_model, cli_advisor)

    # Windows CreateProcess の約32,000文字制限対策（one-shot 経路の
    # _prepare_cli_launch_payload と同じ）。文脈が肥大した部屋では
    # system_prompt を argv に載せるとセッション起動自体が WinError 206 で
    # 失敗する（2026-07-24 吉川ルームで実測）。長い場合は argv には短い
    # 指示だけを渡し、全文は初回ターンの stdin メッセージに載せる。
    needs_stdin_context = len(system_prompt or "") > _CLI_ARG_SYSTEM_PROMPT_LIMIT
    launch_system_prompt = (
        _prepare_cli_launch_payload(system_prompt, "")[0]
        if needs_stdin_context
        else system_prompt
    )

    # 長い会話を要約せずに短くする Jev プラグインの追加 argv（新規セッションを起こす時に
    # 決める。鍵が取れた時だけ中身が入る。他の引数は不変）。build_cmd が後から呼ばれても
    # 同じリストを見るよう、中身を差し替える形にする。
    compact_args: list[str] = []

    def build_cmd() -> list:
        c = [claude_cmd, cli_js] if cli_js else [claude_cmd]
        c += [
            "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
            "--model", cli_model,
            "--mcp-config", mcp_config_path,
            "--append-system-prompt", launch_system_prompt,
            "--disallowedTools", "ExitPlanMode,AskUserQuestion",
            "--settings", _work_locks.hook_settings(),
        ]
        # Resume the saved conversation so context survives a process restart.
        # Only applied at session creation (a live session is reused as-is).
        if resume_session_id:
            c += ["--resume", resume_session_id]
        c += compact_args
        if cli_advisor:
            c += ["--advisor", cli_advisor]
        # 担当自身の詳しい記録（通信のやり直し・見切り・誤り）。起こすたびに 1 本、部屋ごとの場所へ。
        _cli_record.prune()
        c += ["--debug-file", _cli_record.debug_file_path(room_id)]
        return c

    env = _room_claude_env()
    env["NO_COLOR"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["DAN_LOCK_OWNER"] = "room:" + room_id
    # 部屋ごとの常駐なので、一回きりの経路・Codex と同じく部屋を渡す（2026-11-12: これが無く、DAN_ROOM_ID で部屋を
    # 見る関所・道具（動画の指摘の記録など）が普段の会話でだけ黙って何もしていなかった）
    env["DAN_ROOM_ID"] = room_id
    # プロジェクトも一回きりの経路・Codex と同じく渡す（2026-12-03: これが無く、X原稿の部屋で draft_chat.py が
    # 「編集アシスタントから使ってください」と断り、原稿を読めなかった）
    if project_id:
        env["DAN_PROJECT_ID"] = project_id
    env["CLAUDE_CODE_SILENT_TURN_REMINDER"] = "0"   # 近況の催促を止める（一回きりの経路と同じ。理由はそちら）
    run_cwd = cwd or str(CLI_WORKSPACE)

    from app.agent.streaming_session import get_session
    existing = get_session(room_id)
    if existing is not None and existing.is_alive() and existing.model != session_key:
        if existing.is_turn_active():
            yield {"type": "error", "message": "モデル切り替え前の作業が実行中です。完了後に再送してください"}
            return
        existing.stop()
        existing = None
    # Claude Code was updated since this session started (cli_versions): start this turn on the new
    # binary so the room runs the model the picker shows. A running turn keeps its process.
    if existing is not None and existing.is_alive() and not existing.is_turn_active() and getattr(existing, "binary_changed", lambda: False)():
        _cli_debug(f"[STREAMING] Claude Code updated; restarting session on the new CLI (room {room_id[:8]})")
        existing.stop()
        existing = None
    # 履歴肥大ガード（one-shot 経路 2213行付近と同じ掃除をこの常駐経路にも適用）。
    # 常駐化(2026-07)以降ここが素通りだったため transcript が無制限に育ち
    # （電管ルームで実測 24MB / 画像56枚 ≒ 閾値1.5MBの16倍）、巨大 prefill で
    # モデルが崩れてツール呼び出しがテキスト化する（「court」リーク）主因だった。
    if existing is not None and existing.is_alive():
        # 稼働中プロセスの transcript jsonl は書き換えできない（CLIが追記中）。
        # ターン開始前の境界で閾値超過を検知したらプロセスごと畳み、
        # 新規セッション + DB reseed に切り替える。会話は chat_messages に
        # あるので文脈は失われない。ターン実行中はスキップ（次の境界で拾う）。
        if (
            not existing.is_turn_active()
            and resume_session_id
            and _transcript_exceeds_limit(resume_session_id)
        ):
            _cli_debug(
                f"[STREAMING] transcript over limit; recycling live session (room {room_id[:8]})"
            )
            try:
                existing.stop()
            except Exception:
                pass
            _clear_cli_session(room_id)
            resume_session_id = None
    elif resume_session_id:
        # これから --resume する transcript は、先に古いスクリーンショットを
        # 間引く（画像が肥大の主因）。それでも巨大なら resume を諦めて
        # DB reseed の新規セッションで開始する。
        _compact_transcript_images(resume_session_id)
        if _transcript_exceeds_limit(resume_session_id):
            _cli_debug(
                f"[STREAMING] transcript over limit; dropping resume and reseeding (room {room_id[:8]})"
            )
            _clear_cli_session(room_id)
            resume_session_id = None
    # 無い／死んでいる／モデルが違う（上で stop 済み）→ 新しいプロセスを起こす。
    session_is_fresh = _streaming_session_is_fresh(existing, session_key)
    # 起動時だけ決まる引数（dan-compact の --plugin-dir と env）は、この呼び出しの build_cmd /
    # env から新しいプロセスが起きうる時に必ず付いているようにする。新規・死活・モデル切替
    # （session_is_fresh）だけでなく、ターン後の予熱ローテーション（_schedule_prewarm_rotation）
    # と stale-resume の作り直し（下の run()）も同じ build_cmd / env で替えを起こすので、
    # 再利用ターンでも解決しておく（鍵は 10 分キャッシュ＝約 2ms。DB 呼び出しは同期なので
    # 別スレッドでループを塞がない。ログは実際にプロセスを起こすターンだけ）。
    _compact_args, _compact_env = await asyncio.to_thread(_dan_compact_launch, user_id, log=session_is_fresh)
    compact_args[:] = _compact_args
    env.update(_compact_env)
    session = get_or_create_session(room_id, build_cmd, env, run_cwd, model=session_key)
    # (Re)install the autonomous-turn receiver with this call's freshest
    # project/user context. Cheap to refresh on every turn.
    session.background_sink = _make_autonomous_sink(room_id, user_id, project_id, session, parent_run_id=run_id)

    # Context-preserving reseed: when we start a BRAND-NEW session with no
    # transcript to --resume (e.g. right after a poisoned session was cleared),
    # rebuild the room's context from the DB instead of resuming a possibly
    # contaminated transcript. The conversation lives in chat_messages, so a
    # reset drops only the CLI session — not the context — and the user never
    # has to re-explain. Contaminated lines (leaked <invoke> text / parse-error
    # results) are filtered out so the reseed can't re-poison the new session.
    send_content = content
    if session_is_fresh and not resume_session_id and "<conversation_so_far>" not in send_content:
        reseed = _build_reseed_context(room_id, project_id=project_id)
        if reseed:
            send_content = _wrap_latest_user_message(reseed, content)
    if needs_stdin_context and session_is_fresh:
        # argv に載せられなかった runtime context を初回ターンの stdin で渡す
        _, send_content = _prepare_cli_launch_payload(system_prompt, send_content)
        _cli_debug(
            f"[STREAMING] system prompt too long for argv "
            f"({len(system_prompt)} chars) → moved to stdin (room {room_id[:8]})"
        )

    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    _SENTINEL: Dict[str, Any] = {"__turn_done__": True}

    # Per-turn accumulators live in the SINK's thread context. They reset on each
    # `result` so a follow-up turn saves its own ai_message/blocks independently.
    state: Dict[str, Any] = {
        "turn_blocks": [],
        "final_text_parts": [],
        "reasoning_steps_acc": [],
        "reasoning_full_acc": [],
        "written_file_paths": [],
        "session_id": None,
        "turn_id": None,
        # ターン開始時刻（最初の assistant イベント時）。保存する ai_message の
        # created_at に使い、追い連絡で割り込まれたターンの回答が時系列で正しく並ぶ
        # ようにする（保存=ターン終了時刻だと追い連絡より後ろにずれる）。
        "turn_start": None,
        # このターンで最後に作業の一歩（本文・道具）を積んだ時刻。追い連絡で割り込まれた
        # ターンを「その一歩が起きた時刻」に置くための予備（追い連絡の受信時刻が無い時）。
        "last_block_at": None,
        # True once any `result` was seen this call. Used to tell a normal turn
        # apart from a session that died on start (e.g. a stale --resume id).
        "any_result": False,
        # 振る舞いループ検知（同一ツール呼び出しの連続）。is_error が立たない
        # ループを parse-error poison と同じ復旧経路へ乗せるためのフラグ。
        "loop_guard": _LoopGuard(_LOOP_GUARD_THRESHOLD),
        "text_loop_guard": _TextLoopGuard(_TEXT_LOOP_GUARD_THRESHOLD),
        "loop_detected": False,
    }

    def _emit(display_ev: Dict[str, Any]) -> None:
        # Best-effort forward to the SSE generator. Safe even if the consumer
        # (the SSE request) is already gone — saving does NOT depend on this.
        try:
            loop.call_soon_threadsafe(q.put_nowait, display_ev)
        except Exception:
            pass

    def _register_streaming_artifacts() -> None:
        written_paths = state.get("written_file_paths") or []
        if not (user_id and project_id and written_paths):
            return
        try:
            from app.services.chat_artifact_registration import (
                register_written_chat_artifacts_sync,
            )

            created = register_written_chat_artifacts_sync(
                written_paths,
                room_id,
                project_id,
                user_id,
            )
            if created:
                _cli_debug(
                    "[STREAMING] Registered chat artifacts: "
                    + ",".join(row.get("slug", "?") for row in created)
                )
        except Exception as e:
            _cli_debug(f"[STREAMING] artifact registration failed: {e}")

    def sink(raw_ev: Dict[str, Any]) -> None:
        # Runs in the session reader thread. Does classification + DB-first
        # persistence (execution_events / ai_message / done) here, INDEPENDENT of
        # SSE liveness — matching the one-shot path's _run_cli_in_thread. If the
        # phone backgrounds and the SSE drops mid-turn, Dan keeps working and the
        # result is still saved. Display events are forwarded best-effort.
        try:
            rtype = raw_ev.get("type")
            if rtype == "assistant" and _claude_auth_failure(raw_ev):
                state["auth_failed"] = True
                return
            if rtype == "assistant":
                if state["turn_start"] is None:
                    # 最初の assistant イベント = このターンの開始（ユーザー/追い連絡
                    # メッセージより確実に後の時刻になる）。
                    state["turn_start"] = datetime.now(timezone.utc).isoformat()
                    state["turn_id"] = str(uuid.uuid4())
                    # 新ターン開始でループ検知をリセット（追い連絡の次ターンが
                    # 前ターンのカウントを引きずらないように）。
                    state["loop_guard"].reset()
                    state["text_loop_guard"].reset()
                    state["loop_detected"] = False
                blocks = (raw_ev.get("message") or {}).get("content") or []
                for ev in _classify_content_blocks(blocks):
                    if ev["type"] == "text":
                        txt = ev.get("text", "")
                        silent_text = _is_silent_text(txt)
                        if txt.strip():
                            state["final_text_parts"].append(txt)
                            if not silent_text:
                                state["turn_blocks"].append({"type": "text", "text": txt})
                            state["last_block_at"] = datetime.now(timezone.utc).isoformat()
                        if not silent_text:   # 印だけの文は画面へ流さない（返事の決め手としては final_text_parts に残す）
                            _emit(ev)
                        # テキスト反復崩壊の検知。同一出力行が連続 N 回出たら割り込み、
                        # 後段の result / run() が loop_detected を見て friendly result +
                        # stop + reseed（ツールループと同じ復旧）に乗せる。崩壊テキストは
                        # ターンが完了しない限りどこにも永続化されないため、検知サンプルを
                        # ログに残して初めて事後解析できるようにする。
                        if not state["loop_detected"] and state["text_loop_guard"].record(txt):
                            state["loop_detected"] = True
                            _txt_sample = state["text_loop_guard"].sample
                            _cli_debug(
                                f"[STREAMING] TEXT loop detected "
                                f"(line x{_TEXT_LOOP_GUARD_THRESHOLD}) room {room_id[:8]}; "
                                f"interrupting turn; sample={_txt_sample[:200]!r}"
                            )
                            try:
                                session._send_interrupt()
                            except Exception as e:
                                _cli_debug(f"[STREAMING] text-loop interrupt failed: {e}")
                        # Save EVERY non-empty intermediate text as a reasoning
                        # event (no length filter), so the live block interleaves
                        # text+tool exactly like the saved message's blocks → the
                        # live view renders per-step (text → 「1件の作業 を表示」),
                        # not all tools lumped into one collapsed monitor.
                        if project_id and txt.strip():
                            _save_execution_event_sync(room_id, "reasoning", project_id=project_id, run_id=run_id, turn_id=state["turn_id"], content=txt.strip())
                            state["reasoning_steps_acc"].append(txt.strip())
                            state["reasoning_full_acc"].append(txt.strip())
                    elif ev["type"] == "tool_use":
                        _mark_interim(state["final_text_parts"])
                        # A real tool call = genuine progress, not a text-only
                        # degeneration. Reset the text-repetition streak so a
                        # legitimate "narrate the same line → act → repeat" loop
                        # (e.g. the same caption before each of 12 screenshots)
                        # never trips the text-loop guard; only tool-less text
                        # spam accumulates. (Repeated tool calls are caught
                        # separately by the tool loop_guard below.)
                        state["text_loop_guard"].reset()
                        from app.api.project_routes import _format_tool_label
                        tool_label = _format_tool_label(ev.get("name", ""), ev.get("input", {}))
                        try:
                            from app.services.chat_artifact_registration import (
                                add_written_path,
                                written_paths_from_tool,
                            )
                            for written in written_paths_from_tool(ev.get("name", ""), ev.get("input", {})):
                                add_written_path(state["written_file_paths"], written)
                        except Exception as e:
                            _cli_debug(f"[STREAMING] artifact path tracking failed: {e}")
                        _emit(ev)
                        if project_id:
                            _save_execution_event_sync(room_id, "tool_use", project_id=project_id, run_id=run_id, turn_id=state["turn_id"], tool_name=ev.get("name", ""), tool_label=tool_label, tool_input=ev.get("input", {}))
                            state["reasoning_steps_acc"].append(f"🔧 {tool_label}")
                            state["turn_blocks"].append({"type": "tool", "name": ev.get("name", ""), "label": tool_label, "detail": _tool_detail(ev.get("input", {}))})
                            state["last_block_at"] = datetime.now(timezone.utc).isoformat()
                        # 振る舞いループ検知: 同一ツール呼び出しが連続したら割り込んで
                        # ターンを畳む。is_error が立たないループは error 駆動の復旧では
                        # 捕まらず数分回り続けるので、ここで能動的に止める。後段の result /
                        # run() が loop_detected を見て poison と同じ復旧（stop + reseed）に乗せる。
                        # ただし screenshot/scroll 等の閲覧系は確認作業で正当に繰り返すため
                        # 判定対象から外し、カウンタもリセットして誤検知を防ぐ。
                        _ev_name = ev.get("name", "")
                        _ev_input = ev.get("input", {})
                        if _is_loop_exempt(_ev_name, _ev_input):
                            state["loop_guard"].reset()
                        elif not state["loop_detected"] and state["loop_guard"].record(
                            _tool_call_signature(_ev_name, _ev_input)
                        ):
                            state["loop_detected"] = True
                            _loop_action = ""
                            if isinstance(_ev_input, dict):
                                _loop_action = str(_ev_input.get("action", ""))
                            _cli_debug(
                                f"[STREAMING] behavioral loop detected "
                                f"(tool={_ev_name} action={_loop_action} x{_LOOP_GUARD_THRESHOLD}) "
                                f"room {room_id[:8]}; interrupting turn"
                            )
                            try:
                                session._send_interrupt()
                            except Exception as e:
                                _cli_debug(f"[STREAMING] loop interrupt failed: {e}")
                    elif ev["type"] == "reasoning":
                        _emit(ev)
                        if ev.get("text", "").strip():
                            state["reasoning_full_acc"].append(ev["text"])
                            _save_thinking_event(room_id, project_id, run_id, state["turn_id"], ev["text"])

            elif rtype == "system":
                sid = raw_ev.get("session_id")
                if sid and sid != state["session_id"]:   # repeated on every system event; the run records it once
                    state["session_id"] = sid
                    _save_session(room_id, sid)
                    _update_run_sync(run_id, claude_session_id=sid)

            elif rtype == "result":
                from app.services.cancellation import CancellationRegistry
                if CancellationRegistry.is_run_cancelled(room_id, run_id):
                    # A scoped stop can be followed by a late success result or
                    # an interrupt result. Neither proves that external tools
                    # have exited, and neither is a reply to publish as success.
                    state["any_result"] = True
                    if project_id:
                        _update_run_sync(run_id, state="paused")
                    _emit({"type": "cancelled", "session_id": state["session_id"],
                           "stopped": False})
                    return
                quota_result = {**raw_ev, "final_text_parts": state["final_text_parts"],
                                "turn_blocks": state["turn_blocks"]}
                if _claude_auth_failure(raw_ev) or (state.get("auth_failed") and raw_ev.get("is_error")):
                    state["auth_failed"] = True
                    state["any_result"] = True
                    _report_claude_auth_failure(run_id, _emit)
                    return
                state.pop("auth_failed", None)
                if _defer_quota_result(quota_result, room_id, project_id, run_id,
                                       skip_save, _emit):
                    state["any_result"] = True
                    state["final_text_parts"] = []
                    state["turn_blocks"] = []
                    return
                state["any_result"] = True
                result_text = raw_ev.get("result", "") or ""
                is_error = bool(raw_ev.get("is_error"))
                # このターンが追い連絡の割り込み（interrupt）で終了したか = 後続ターンあり。
                # _interrupt_sent はこの sink と同じリーダースレッドで同期的にセットされる
                # ので result 到達時点で信頼できる。継続中は done を出さずライブ表示を維持。
                continuation = bool(getattr(session, "_interrupt_sent", False))
                if not continuation:
                    # 境界レース対策: 割り込み無しでターンが完了しても、キューに追い連絡が
                    # 残っていれば run_turn のループが直後に次ターンを始める。ここで run を
                    # 完了させると後続ターンが「完了済み run」の下で実行され、ライブ表示
                    # から消える（done も二重になる）。キュー残があれば継続扱いにする。
                    try:
                        continuation = not session._pending.empty()
                    except Exception:
                        pass
                text = _resolve_reply(result_text or "\n".join(state["final_text_parts"]), state["final_text_parts"])
                user_cancelled = bool(getattr(session, "_user_cancelled", False))
                if user_cancelled:
                    try:
                        session._user_cancelled = False
                    except Exception:
                        pass
                # The message this turn answers was withdrawn by the cancel (Dan had not read it): nothing it produced is kept,
                # as if the message had never been sent (docs/current/chat-timeline-definition.md).
                withdrawn_turn = getattr(session, "_discard_turn", None)
                if withdrawn_turn is not None and withdrawn_turn is getattr(session, "_turn", None):
                    try:
                        session._discard_turn = None
                    except Exception:
                        pass
                    user_cancelled, text = True, ""
                    state["turn_blocks"] = []
                    state["last_block_at"] = None
                # 追い連絡の割り込みで畳んだ中間ターンが無言だった場合は失敗ではない。
                # テンプレ文言（応答テキストが空でした）を入れず、作業ログ(blocks)が
                # あれば空本文＋ログだけ保存、何も無ければ保存自体スキップする
                # （ユーザーキャンセルのEscパリティと同じ扱い）。
                empty_continuation = False
                if not text.strip():
                    if user_cancelled and not state["turn_blocks"]:
                        # Terminal-Esc parity: a user-cancelled turn that produced
                        # NOTHING leaves nothing — no「応答テキストが空でした」ghost
                        # bubble (the exact noise the user reported on 2026-07-24).
                        # Partial work (text/tools) still saves via the normal path.
                        if project_id and not continuation:
                            _save_execution_event_sync(room_id, "done", project_id=project_id, run_id=run_id, turn_id=state["turn_id"] or str(uuid.uuid4()), content="cancelled")
                            _update_run_sync(run_id, state="completed")
                        _emit({"type": "cancelled", "session_id": state["session_id"]})
                        state["turn_blocks"] = []
                        state["last_block_at"] = None
                        state["final_text_parts"] = []
                        state["reasoning_steps_acc"] = []
                        state["reasoning_full_acc"] = []
                        state["written_file_paths"] = []
                        state["turn_start"] = None
                        state["turn_id"] = None
                        return
                    # 注: 割り込み終了の result は CLI が is_error=True を付けてくる
                    # （実測 2026-08-31）。continuation ならエラー扱いにしない。
                    if continuation and not state.get("loop_detected"):
                        empty_continuation = True
                    elif user_cancelled:
                        text = ""   # stopped by the user with work done but no words: the room's 「停止しました」 says it
                    else:
                        text = "（応答テキストが空でした。もう一度お試しください。）"
                # Replace the CLI's cryptic parse-error result with a friendly
                # note. The session is dropped + reseeded afterwards (see run()),
                # so the user can just resend and continue with full context.
                if state.get("loop_detected"):
                    text = _recovery_message("loop_detected", _detect_user_lang(content))
                    is_error = True
                elif is_error and _is_parse_error_text(result_text):
                    text = _recovery_message("parse_error", _detect_user_lang(content))
                elif is_error and _is_thinking_desync_error(result_text):
                    text = _recovery_message("thinking_desync", _detect_user_lang(content))
                if empty_continuation:
                    # 割り込みによるターン終了は失敗ではない。下流（SSE/モバイル）が
                    # エラー表示しないよう正規化する。
                    is_error = False
                # The reply is placed when it was finished, not when the turn began: placed at the start, a reply that came
                # after a follow-up sorted above it (docs/current/chat-timeline-definition.md, 2026-10-02).
                turn_start = datetime.now(timezone.utc).isoformat()
                # 追い連絡で割り込まれたターン（2026-10-13）: 書き終えたのは追い連絡の後でも、
                # 中身は追い連絡の前にした作業なので、追い連絡の直前（元のメッセージの下）に置く。
                # 終了時刻で置くと、追い連絡の下に落ちて「本人が2通続けて送った」ように見えた。
                # 置く時刻は、どのモデルの経路も turn_flow.record_time で決める（2026-10-14）。
                anchor = None
                if continuation:
                    try:
                        anchor = session.take_followup_anchor()
                    except Exception:
                        anchor = None
                placed = turn_flow.record_time(run_id, handed_over_at=anchor)
                turn_start = placed or (state.get("last_block_at") if continuation else None) or turn_start
                turn_id = state["turn_id"] or str(uuid.uuid4())
                cli_saved = False
                # 頭に付いた途中の英語の独り言を外す（app/agent/reply_text.py。どのモデルの経路も同じ）
                text, state["turn_blocks"] = _tidy_reply(text, state["turn_blocks"], content)
                if not skip_save and not (empty_continuation and not state["turn_blocks"]):
                    cli_saved = _save_ai_message_sync(room_id, text, state["reasoning_steps_acc"], state["reasoning_full_acc"], blocks=state["turn_blocks"], created_at=turn_start, turn_id=turn_id,
                                                      ends_turn=not continuation and placed is None, run_id=run_id)
                _register_streaming_artifacts()
                if project_id and not continuation:
                    _save_execution_event_sync(room_id, "done", project_id=project_id, run_id=run_id, turn_id=turn_id, content="completed")
                    _update_run_sync(run_id, state="failed" if is_error else "completed")
                _notify_achievement_poller()
                _emit({"type": "result", "text": text, "session_id": state["session_id"], "is_error": is_error, "cli_saved": bool(cli_saved), "saved_message_id": cli_saved if isinstance(cli_saved, str) else None, "created_at": turn_start, "continuation": continuation, "turn_id": turn_id})
                # Reset per-turn accumulators for any follow-up turn.
                state["turn_blocks"] = []
                state["last_block_at"] = None
                state["final_text_parts"] = []
                state["reasoning_steps_acc"] = []
                state["reasoning_full_acc"] = []
                state["written_file_paths"] = []
                state["turn_start"] = None
                state["turn_id"] = None

            elif rtype == "error":
                if _claude_auth_failure(raw_ev) or raw_ev.get("message") == _CLAUDE_EXPIRED:
                    _report_claude_auth_failure(run_id, _emit)
                else:
                    _emit({"type": "error", "message": raw_ev.get("message") or "error"})
        except Exception as e:  # noqa: BLE001
            _cli_debug(f"[STREAMING] sink error: {e}")

    def run() -> None:
        nonlocal session, resume_session_id, send_content
        from app.services.cancellation import CancellationRegistry
        t0 = time.time()
        res = None
        # 無音ツール実行中も run を stale sweep から守る心拍（finallyで停止）
        _hb_stop = _start_run_heartbeat(run_id)
        try:
            res = session.run_turn(send_content, sink, timeout=_STREAMING_IDLE_TIMEOUT, run_id=run_id)
            if CancellationRegistry.is_run_cancelled(room_id, run_id):
                if project_id:
                    _update_run_sync(run_id, state="paused")
                if not state["any_result"]:
                    _emit({"type": "cancelled", "session_id": state["session_id"],
                           "stopped": False})
                return
            elapsed = time.time() - t0
            # Idle hang: the turn produced no `result`, so the sink never saved
            # or emitted one. Instead of silently closing the SSE on silence
            # (which is what made long tasks "lose" their reply), persist what
            # streamed so far and tell the user it was cut at a quiet point. The
            # session was already torn down inside run_turn; also forget the
            # saved session id so the next turn starts a FRESH conversation
            # rather than --resume-ing a half-finished (desynced) transcript.
            if getattr(session, "last_turn_hung", False):
                _clear_cli_session(room_id)
                partial = "\n".join(state["final_text_parts"]).strip()
                note = _recovery_message("idle_hang", _detect_user_lang(content))
                text = (partial + "\n\n" + note) if partial else note
                t_start = datetime.now(timezone.utc).isoformat()   # placed when finished (see above)
                t_id = state["turn_id"] or str(uuid.uuid4())
                hang_saved = False
                if not skip_save:
                    hang_saved = _save_ai_message_sync(
                        room_id, text, state["reasoning_steps_acc"], state["reasoning_full_acc"],
                        blocks=state["turn_blocks"], created_at=t_start, turn_id=t_id, ends_turn=True, run_id=run_id,
                    )
                _register_streaming_artifacts()
                if project_id:
                    _save_execution_event_sync(
                        room_id, "done", project_id=project_id, run_id=run_id,
                        turn_id=t_id, content="timeout",
                    )
                    _update_run_sync(run_id, state="failed")
                _emit({
                    "type": "result", "text": text, "session_id": state["session_id"],
                    "is_error": True, "cli_saved": bool(hang_saved),
                    "saved_message_id": hang_saved if isinstance(hang_saved, str) else None,
                    "created_at": t_start,
                    "continuation": False, "turn_id": t_id,
                })
                state["written_file_paths"] = []
                # 固まっている間に届いた追い連絡は、捨てた担当の待ち行列に残っている。
                # 新しい担当を起こしてそのまま渡す（本人が送り直さなくて済む。2026-10-29）。
                leftover = None
                try:
                    leftover = session.take_pending_followups()
                except Exception:
                    leftover = None
                if leftover:
                    for k in ("turn_blocks", "final_text_parts", "reasoning_steps_acc", "reasoning_full_acc", "written_file_paths"):
                        state[k] = []
                    state["last_block_at"] = None
                    state["turn_start"] = None
                    state["turn_id"] = None
                    retry_content = leftover
                    if "<conversation_so_far>" not in retry_content:
                        reseed = _build_reseed_context(room_id, project_id=project_id)
                        if reseed:
                            retry_content = _wrap_latest_user_message(reseed, leftover)
                    _cli_debug(f"[STREAMING] idle hang: re-running {len(leftover)} chars of queued follow-up on a fresh session (room {room_id[:8]})")
                    try:
                        session = get_or_create_session(room_id, build_cmd, env, run_cwd, model=session_key)
                        session.run_turn(retry_content, sink, timeout=_STREAMING_IDLE_TIMEOUT, run_id=run_id)
                    except Exception as retry_error:  # noqa: BLE001
                        _emit({"type": "error", "message": str(retry_error)})
            elif state.get("auth_failed") and not session.is_turn_active():
                # A later wake starts a new CLI with the current login environment.
                session.stop()
            elif state.get("loop_detected"):
                # Behavioral loop: the model repeated the same tool call until the
                # loop guard interrupted the turn. The sink already saved a friendly
                # result; we drop + stop the session so the NEXT turn starts FRESH
                # and reseeds from the DB — shedding the bloated browser-screenshot
                # transcript that caused the degradation in the first place.
                _clear_cli_session(room_id)
                try:
                    session.stop()
                except Exception:
                    pass
                _cli_debug(f"[STREAMING] behavioral-loop session cleared for room {room_id[:8]}")
            elif res and res.get("is_error") and _is_parse_error_text(res.get("result") or ""):
                # Poisoned turn: the model emitted an unparseable tool call (the
                # `<invoke>`-as-text leak). The sink already saved a result, so
                # we don't save again — we just drop the session + saved id so
                # the NEXT turn starts FRESH and gets re-seeded from the DB
                # (context preserved) instead of resuming the contaminated
                # transcript and looping on the same parse error every turn.
                _clear_cli_session(room_id)
                try:
                    session.stop()
                except Exception:
                    pass
                _cli_debug(f"[STREAMING] parse-error poisoned session cleared for room {room_id[:8]}")
            elif res and not res.get("is_error") and _has_tool_call_leak(res.get("result") or ""):
                # 成功扱いに化けた汚染ターン: ツール呼び出しの合図が化けて
                # （「court」等）、呼び出し本体がテキストのまま本文に残った。
                # エラーにならないので上の復旧網に掛からず、放置すると次ターン
                # 以降が漏れた書式を真似して再発し続ける。回答は sink が保存済み
                # なので、ここではセッションだけ手放す（次ターンは新規+DB reseed。
                # reseed は汚染行を除外するので持ち越さない）。
                _clear_cli_session(room_id)
                try:
                    session.stop()
                except Exception:
                    pass
                _cli_debug(f"[STREAMING] tool-call text leak on successful turn; session cleared for room {room_id[:8]}")
            elif res and res.get("subtype") == "cancelled_before_start":
                # ユーザーが送信直後にキャンセルし、ターンが始まる前に握りつぶした。
                # 正常なキャンセルであって「セッション即死」ではないので、下の
                # stale-resume リトライに落としてはならない（落とすとメッセージが
                # 再送されて、キャンセルしたはずの質問に回答が届く——実測で発生）。
                # このターン用に作られた run もここで即クローズする。SSE側の
                # cancelled 処理に任せると、クライアントが既に切断している場合に
                # 「実行中」の器だけが孤児として残り、空のThinkingが90秒回り続ける
                # （2026-07-24 実測）。
                if project_id and run_id and not skip_save:
                    _save_execution_event_sync(room_id, "done", project_id=project_id, run_id=run_id, turn_id=str(uuid.uuid4()), content="cancelled")
                    _update_run_sync(run_id, state="completed")
                _emit({"type": "cancelled", "session_id": None})
            elif res and res.get("is_error") and _is_thinking_desync_error(res.get("result") or ""):
                # The resumed transcript had a split/desynced thinking turn, so
                # Anthropic rejected the replay with the "thinking blocks cannot
                # be modified" 400. The sink already saved a friendly result; we
                # just drop the session + saved id so the NEXT turn starts FRESH
                # and is re-seeded from the DB (context preserved) instead of
                # resuming the broken transcript and looping on the same 400.
                _clear_cli_session(room_id)
                try:
                    session.stop()
                except Exception:
                    pass
                _cli_debug(f"[STREAMING] thinking-desync session cleared for room {room_id[:8]}")
            elif res and res.get("subtype") == "routed_as_followup":
                # 同じ部屋で別のターンがすでに CLI を動かしていたので、この本文はそちらの
                # 待ち行列に入った（2026-10-14）。返事は動いている方の流れが描く。ここで
                # セッションを止め直してはいけない（下の「復元に失敗」の網に落とさない）。
                if project_id and run_id and not skip_save:
                    _update_run_sync(run_id, state="completed")
                _cli_debug(f"[STREAMING] content routed as follow-up to the running turn (room {room_id[:8]})")
            elif resume_session_id and not state["any_result"] and elapsed < 15:
                # We asked the process to --resume <id> and it produced nothing
                # and exited almost immediately → the saved transcript was
                # probably stale/gone ("No conversation found"). Forget it and
                # ask the user to resend; the next turn starts fresh and works,
                # instead of failing on every retry.
                _clear_cli_session(room_id)
                try:
                    session.stop()
                except Exception:
                    pass
                resume_session_id = None
                send_content = content
                if "<conversation_so_far>" not in send_content:
                    reseed = _build_reseed_context(room_id, project_id=project_id)
                    if reseed:
                        send_content = _wrap_latest_user_message(reseed, content)
                try:
                    session = get_or_create_session(room_id, build_cmd, env, run_cwd, model=session_key)
                    session.run_turn(send_content, sink, timeout=_STREAMING_IDLE_TIMEOUT, run_id=run_id)
                except Exception as retry_error:  # noqa: BLE001
                    _emit({"type": "error", "message": str(retry_error)})
                return
                text = (
                    "前回の会話の復元に失敗したため、セッションを作り直しました。"
                    "お手数ですが、もう一度同じ内容を送ってください。"
                )
                recreate_saved = False
                if not skip_save:
                    recreate_saved = _save_ai_message_sync(room_id, text, turn_id=str(uuid.uuid4()), **turn_flow.turn_end(run_id))
                _emit({
                    "type": "result", "text": text, "session_id": None,
                    "is_error": True, "cli_saved": bool(recreate_saved),
                    "saved_message_id": recreate_saved if isinstance(recreate_saved, str) else None,
                    "continuation": False,
                })
        except Exception as e:  # noqa: BLE001
            _emit({"type": "error", "message": str(e)})
        finally:
            _hb_stop.set()
            # Proactive rotation: a clean, non-hung turn that left the transcript
            # past the soft threshold triggers a background reseed+prewarm so the
            # NEXT send is instant. Guarded to clean successes only — error/hang
            # paths already tear the session down and reseed themselves.
            try:
                clean = (
                    isinstance(res, dict)
                    and not CancellationRegistry.is_run_cancelled(room_id, run_id)
                    and res.get("type") == "result"
                    and not res.get("is_error")
                    and not getattr(session, "last_turn_hung", False)
                    and session is not None
                    and session.is_alive()
                    and not session.is_turn_active()
                )
                sid = state.get("session_id")
                if clean and _transcript_soft_exceeded(sid):
                    _schedule_prewarm_rotation(
                        room_id, project_id, session, build_cmd, env, run_cwd, session_key,
                    )
            except Exception as _rot_e:  # noqa: BLE001
                _cli_debug(f"[STREAMING] rotation schedule skipped: {_rot_e}")
            _emit(_SENTINEL)
            # ターンを閉じた後（sentinel の後＝締めを遅らせない）に、今のセッションの transcript
            # 1 ファイルだけから短縮の記録（組み込み要約 / Jev 短縮）を memory に写す。
            # 全走査はしない。失敗は中で握る。
            _sync_compaction_for_session(state.get("session_id") or resume_session_id, room_id)

    threading.Thread(target=run, daemon=True).start()

    # The generator is now a thin display forwarder. If the SSE consumer goes
    # away, the sink (in the reader thread) keeps classifying + saving, so DB
    # persistence is decoupled from SSE liveness. A keepalive is emitted during
    # silent stretches so the SSE connection (and the live view) survive a
    # long-but-quiet step instead of going dark.
    while True:
        try:
            raw = await asyncio.wait_for(q.get(), timeout=_STREAMING_KEEPALIVE_SECONDS)
        except asyncio.TimeoutError:
            yield {"type": "keepalive"}
            continue
        if raw is _SENTINEL:
            break
        yield raw


async def _prepare_cli_inputs(room_id, user_id, credentials, system_prompt, mcp_config_override, prompt_kwargs):
    """Blocking DB/filesystem preparation must not freeze other live rooms.

    Both builders are independent. Keep exact prompt contents and per-room MCP
    ownership; do not trade stale permissions/memory for a cache hit.
    """
    async def prompt():
        if system_prompt is not None:
            return system_prompt
        return await asyncio.to_thread(_build_system_prompt, **prompt_kwargs)

    async def config():
        if mcp_config_override:
            return mcp_config_override
        return await asyncio.to_thread(_build_mcp_config, room_id, user_id, credentials)

    return await asyncio.gather(prompt(), config())


_message_tasks: set = set()


@measure_browser_request
async def process_message_cli(*args, **kwargs) -> AsyncIterator[Dict[str, Any]]:
    """Keep the complete handoff alive even when the browser closes its stream."""
    queue = asyncio.Queue()
    finished = object()
    attached = True

    async def pump():
        try:
            async for event in _process_message_cli_with_failover(*args, **kwargs):
                if attached:
                    await queue.put(event)
        except Exception as exc:
            logger.exception("CLI turn failed")
            if attached:
                await queue.put(exc)
        finally:
            if attached:
                await queue.put(finished)

    task = asyncio.create_task(pump())
    _message_tasks.add(task)
    task.add_done_callback(_message_tasks.discard)
    try:
        while True:
            event = await queue.get()
            if event is finished:
                return
            if isinstance(event, Exception):
                raise event
            yield event
    finally:
        attached = False


async def _process_message_cli_with_failover(
    room_id: str,
    user_id: str,
    content: str,
    project_title: str = "",
    project_description: str = "",
    project_status: str = "in_progress",
    credentials: Optional[Dict] = None,
    system_prompt: Optional[str] = None,
    user_messages: str = "",
    project_id: Optional[str] = None,
    run_id: Optional[str] = None,
    skill_injection: Optional[str] = None,
    skip_save: bool = False,
    skip_resume: bool = False,
    cwd: Optional[str] = None,
    timeline_refs: Optional[List[Dict[str, Any]]] = None,
    model_override: Optional[str] = None,
    mcp_config_override: Optional[str] = None,
    answer_shapes: bool = False,
) -> AsyncIterator[Dict[str, Any]]:
    """
    Claude CLI経由でメッセージを処理し、分類済みイベントを返す。

    イベントタイプ:
    - "text": ユーザー向けメッセージ（チャットに表示）
    - "tool_use": ツール実行（execution_eventsに記録）
    - "reasoning": 内部思考（execution_eventsに記録）
    - "result": 最終結果
    - "error": エラー

    CLIは別スレッドで実行（Windows の SelectorEventLoop 制約を回避）。
    イベントはスレッドセーフなキュー経由で受け取る。

    Args:
        system_prompt: カスタムシステムプロンプト。指定時は _build_system_prompt() をスキップ。
        user_messages: ユーザーの依頼文原文（planning プロンプト用）。
        answer_shapes: この返事が部屋のチャット画面に描かれる時だけ True（部品の節を指示に足す）。
    """
    from app.agent.turn_dispatch import remote_required, relay
    if remote_required():
        import inspect
        parameters = inspect.signature(_process_message_cli_with_failover).parameters
        values = locals().copy()
        async for event in relay({name: values[name] for name in parameters}):
            yield event
        return
    from app.services.cancellation import CancellationRegistry
    if run_id is None and project_id and not skip_save:
        from app.services.run_service import RunService
        try:
            created = await RunService().create_run(
                project_id=project_id, room_id=room_id,
                metadata={"started_by": "internal_auto"})
            run_id = created["id"]
        except Exception:
            yield {"type": "error", "message": "作業の記録を作成できないため、実行を開始していません。"}
            return
    run_event = None
    if run_id and not skip_save:
        try:
            run_event = CancellationRegistry.register_run(room_id, run_id)
        except RuntimeError as exc:
            yield {"type": "error", "message": str(exc)}
            return
    try:
        if run_id and not skip_save:
            from app.services.run_stop import restore_stop
            try:
                stopped = await restore_stop(room_id, run_id)
            except Exception:
                yield {"type": "error", "message": "作業の停止記録を確認できないため、実行を開始していません。"}
                return
            if stopped:
                yield {"type": "cancelled", "stopped": False}
                return
        note_turn_input(room_id, content)
        setup_start = time.perf_counter()
        system_prompt, mcp_config_path = await _prepare_cli_inputs(
            room_id, user_id, credentials, system_prompt, mcp_config_override,
            dict(title=project_title, description=project_description, status=project_status,
                 user_messages=user_messages, latest_user_message=content, room_id=room_id, user_id=user_id,
                 answer_shapes=answer_shapes),
        )
        if CancellationRegistry.is_run_cancelled(room_id, run_id):
            yield {"type": "cancelled", "stopped": False}
            return
        if skill_injection:
            system_prompt += f"\n\n{skill_injection}"
        timeline_turn_succeeded = False
        system_prompt, timeline_draft = await attach_timeline_tools(
            room_id, mcp_config_path, system_prompt, timeline_refs)
        resume_session_id = None if skip_resume else _load_session(room_id)

        # --- Backend selection (Claude CLI / Codex CLI) ---------------------------
        # The room's model decides the backend. A saved session that belongs to the
        # OTHER backend is dropped so this turn starts fresh and is reseeded from
        # the DB (chat_messages / execution_events / room state) — the same recovery
        # that already runs on transcript bloat or poison. Persona, tools and memory
        # all live outside the CLI transcript, so a mid-room switch loses nothing
        # beyond the transcript's raw detail.
        if model_override:
            if model_override not in _ALLOWED_CLI_MODELS:
                raise ValueError(f'Unknown model: {model_override}')
            cli_model=_model_catalog.current(model_override)
            backend='codex' if _codex.is_codex_model(cli_model) else 'claude'
        else:
            cli_model, backend = resolve_room_backend(room_id)
        # 準備中の印（2026-10-14）: ここから run_turn が最初の本文を書くまで（文脈の組み立て・
        # プロセス起動・再注入で数秒）、chat_routes は新しい発言を追い連絡として待たせる。
        # 印は run_turn が外す。常駐経路に入らなかった時・例外の時は下の finally で外す。
        _turn_claim = None
        if not skip_save:
            turn_flow.turn_started(room_id)
            try:
                _turn_claim = turn_flow.claim_new_turn(room_id, backend)
            except Exception:
                _turn_claim = None
        try:
            selected_model = cli_model
            cli_model = _failover.preferred(cli_model)
            backend = _codex.backend_for_model(cli_model)
            if cli_model != selected_model:
                turn_flow.release_claim(room_id, _turn_claim)
                _turn_claim = turn_flow.claim_new_turn(room_id, backend)
                yield {"type": "reasoning", "text": f"利用上限のため {cli_model} で続けます。"}
            for attempt in range(2):
                quota = None
                async for _ev in _process_message_cli_body(
                room_id, user_id, content, project_id, run_id, skip_save, skip_resume, cwd,
                system_prompt, mcp_config_path, setup_start, cli_model, backend,
                resume_session_id, timeline_draft, credentials, cli_model,
                mcp_config_override, user_messages, project_title, project_description,
                project_status, timeline_refs,
            ):
                    if _failover.exhausted(_ev):
                        if _ev.get("type") in ("result", "error"):
                            quota = _ev
                        continue
                    if _ev.get("type") == "result" and not _ev.get("is_error"):
                        quota = None  # the CLI recovered a transient rate-limit itself
                    yield _ev
                if quota is None:
                    break
                from app.services.cancellation import CancellationRegistry
                if (CancellationRegistry.is_run_cancelled(room_id, run_id) if run_id
                        else CancellationRegistry.is_cancelled(room_id)):
                    yield {"type": "cancelled", "stopped": False}
                    break
                _failover.mark_exhausted(backend)
                next_model = _failover.alternative(backend)
                next_backend = _codex.backend_for_model(next_model)
                if attempt or not _failover.available(next_backend):
                    text = "ClaudeとGPTの両方が利用上限に達しました。途中経過は保存しています。利用枠の回復後に続けられます。"
                    saved = False if skip_save else _save_ai_message_sync(room_id, text, **turn_flow.turn_end(run_id))
                    _update_run_sync(run_id, state="failed")
                    yield {"type": "result", "text": text, "is_error": True, "cli_saved": bool(saved)}
                    break
                notice = f"{backend} の利用上限を検知したため、{next_model} に切り替えて続けます。"
                if project_id:
                    _save_execution_event_sync(room_id, "reasoning", project_id=project_id, run_id=run_id, content=notice)
                yield {"type": "reasoning", "text": notice}
                turn_flow.release_claim(room_id, _turn_claim)
                _turn_claim = turn_flow.claim_new_turn(room_id, next_backend)
                content = _failover.handoff_content(content, quota.get("partial_text", ""))
                if backend == "claude":
                    from app.agent.streaming_session import get_session
                    previous = get_session(room_id)
                    if previous is not None:
                        pending = previous.take_pending_followups()
                        if pending:
                            content += "\n\n" + pending
                cli_model, backend = next_model, next_backend
                resume_session_id = None
                # Force reseeding from persisted messages and execution events.
                skip_resume = False
                _clear_cli_session(room_id)
        finally:
            if _turn_claim is not None:
                try:
                    from app.agent.streaming_session import release_turn_claim as _release
                    _release(room_id, _turn_claim)
                except Exception:
                    pass

    finally:
        if run_event is not None:
            CancellationRegistry.unregister_run(room_id, run_id, run_event)


async def _process_message_cli_body(
    room_id, user_id, content, project_id, run_id, skip_save, skip_resume, cwd,
    system_prompt, mcp_config_path, setup_start, cli_model, backend,
    resume_session_id, timeline_draft, credentials, model_override,
    mcp_config_override, user_messages, project_title, project_description,
    project_status, timeline_refs,
) -> AsyncIterator[Dict[str, Any]]:
    """process_message_cli の後半（文脈の組み立て〜常駐/one-shot 経路）。準備中の印を
    finally で確実に外すために分けた（2026-10-14）。"""
    timeline_turn_succeeded = False
    if resume_session_id and _codex.backend_for_session(resume_session_id) != backend:
        _cli_debug(
            f"backend switch → {backend} (model={cli_model}); dropping saved "
            f"{_codex.backend_for_session(resume_session_id)} session for room {room_id[:8]} and reseeding"
        )
        _clear_cli_session(room_id)
        resume_session_id = None
    if backend == "codex":
        # A live Claude streaming process for this room must not keep running
        # (its background sink would answer into the same room). It is only
        # stopped between turns; mid-turn the switch API refuses the change.
        try:
            from app.agent.streaming_session import get_session as _get_ss
            _ss = _get_ss(room_id)
            if _ss is not None and _ss.is_alive() and not _ss.is_turn_active():
                _ss.stop()
                _cli_debug(f"[CODEX] stopped idle Claude streaming session for room {room_id[:8]}")
        except Exception as e:
            _cli_debug(f"[CODEX] streaming session stop failed: {e}")

    # Dead-transcript guard: if the saved session's transcript .jsonl is gone
    # (manually cleaned, disk loss, a renamed/corrupt file …), `--resume <id>`
    # does NOT error — the CLI silently starts a FRESH, context-less
    # conversation, so the room loses its history and Dan answers from global
    # memory only. Detect the missing transcript here and drop the dead id so
    # the reseed-from-DB path (session_is_fresh and not resume_session_id) fires
    # instead. _clear_cli_session also evicts the stale in-memory cache entry.
    if backend == "claude" and resume_session_id and _session_transcript_path(resume_session_id) is None:
        _cli_debug(
            f"resume transcript missing for {resume_session_id[:8]}; "
            f"dropping session and reseeding from DB for room {room_id[:8]}"
        )
        _clear_cli_session(room_id)
        resume_session_id = None

    content_for_cli = content
    if room_id and not skip_save:
        try:
            if _is_underspecified_continuation(content) or (resume_session_id is None and not skip_resume):
                context = _build_reseed_context(
                    room_id,
                    project_id=project_id,
                    max_chars=int(os.getenv("DAN_RECOVERY_CONTEXT_MAX_CHARS", "12000")),
                )
            else:
                context = _build_room_state_context(
                    room_id,
                    project_id=project_id,
                    max_chars=int(os.getenv("DAN_ROOM_STATE_MAX_CHARS", "2500")),
                )
            if context:
                content_for_cli = _wrap_latest_user_message(context, content)
        except Exception as e:
            _cli_debug(f"Failed to build DB room context for {room_id[:8]}: {e}")

    # --- run可視性の保証（runなしターンの根絶） ---
    # 内部トリガー（続報ポーラー等）は run_id=None で呼ぶため、ターンが「runなし」で
    # 走り、execution_events も run_id=None で保存される。フロント(PC/モバイル)は
    # 「state=running の run + その run のイベント」だけをライブ描画するので、
    # runなしターンは作業中の表示が一切出ない。さらにその間に届いたユーザーの
    # メッセージは追い連絡として同じ呼び出しに合流し、run_id=None を継承して
    # 連鎖的に不可視になる（2026-06-11「thinkingがすぐ消えて止まって見える」の
    # 根本原因）。project のある部屋では必ず run を作ってから処理する。
    # 完了時の state 更新は streaming/one-shot 両経路の sink が既に行う。
    # skip_save のターン（タイトル生成等のユーザー非対面処理）は対象外。

    # --- DAN_STREAMING_INPUT: 常駐ストリーミングセッション経路（フラグ制御） ---
    # 有効時のみ、ターンを常駐 stream-json セッションに流す（後段で「次の境界」
    # への追い連絡注入を可能にするため）。フラグOFF時は下の1ターン1プロセス経路を
    # そのまま使用する（=従来挙動と完全一致、無改変）。
    try:
        from app.agent.streaming_session import streaming_enabled
        _use_streaming = streaming_enabled()
    except Exception:
        _use_streaming = False
    if _use_streaming and turn_flow.reads_mid_turn(backend):
        _cli_debug(f"[STREAMING] routing room={room_id} via persistent session")
        from app.services.artifact_url_guard import sanitize_artifact_public_urls
        async for ev in _process_via_streaming_session(
            room_id, user_id, content_for_cli, system_prompt, mcp_config_path,
            project_id, run_id, skip_save, cwd,
            resume_session_id=resume_session_id, model=cli_model,
        ):
            if isinstance(ev, dict) and ev.get("type") in {"text", "result"}:
                key = "text" if "text" in ev else "content"
                if isinstance(ev.get(key), str):
                    ev = {**ev, key: sanitize_artifact_public_urls(ev[key])}
            if isinstance(ev, dict) and ev.get("type") == "result" and not ev.get("is_error"):
                timeline_turn_succeeded = True
            yield ev
        timeline_status = _commit_mentioned_timeline_draft(room_id, timeline_draft) if timeline_turn_succeeded else None
        if timeline_status:
            yield {"type": "text", "text": timeline_status}
        return

    latency_message = (
        "[DAN_LATENCY] room=%s backend=%s model=%s cli_setup=%.3fs system_prompt_chars=%s content_chars=%s resume=%s"
        % (
            room_id,
            backend,
            cli_model,
            time.perf_counter() - setup_start,
            len(system_prompt),
            len(content_for_cli),
            bool(resume_session_id),
        )
    )
    logger.info("%s", latency_message)
    _latency_debug(latency_message)

    # cancel_eventの参照を取得（旧スレッドが新スレッドのEventを消さないようにする）
    from app.services.cancellation import CancellationRegistry
    cancel_event = CancellationRegistry.get_event(room_id)

    # CLI を別スレッドで実行（backend に応じて Claude / Codex のランナーを選ぶ。
    # どちらも同じイベント契約: text / tool_use / reasoning / result / error + 番兵）
    event_q = thread_queue.Queue()
    thread_kwargs = dict(
        content=content_for_cli,
        system_prompt=system_prompt,
        mcp_config_path=mcp_config_path,
        room_id=room_id,
        event_queue=event_q,
        user_id=user_id,
        resume_session_id=resume_session_id,
        project_id=project_id,
        run_id=run_id,
        cancel_event=cancel_event,
        skip_save=skip_save,
        cwd=cwd,
    )
    if backend == "codex":
        thread_target = _codex.run_codex_turn_in_thread
        thread_kwargs["model"] = cli_model
    else:
        thread_target = _run_cli_in_thread
        thread_kwargs["model"] = cli_model
    cli_thread = threading.Thread(target=thread_target, kwargs=thread_kwargs, daemon=True)
    cli_thread.start()

    # キューからイベントを非同期に読み出してyield
    # タイムアウトを2秒に短縮してキャンセル検出の応答性を向上
    from app.services.cancellation import CancellationRegistry
    loop = asyncio.get_running_loop()
    idle_seconds = 0
    while True:
        # キャンセル検出
        if (CancellationRegistry.is_run_cancelled(room_id, run_id)
                or (cancel_event is not None and cancel_event.is_set())):
            # allow_arm_pending=False: ここは「実行中の one-shot ターンを止める」
            # だけの場所。registry のフラグは sticky なので、武装を許すと
            # 直後の正当な送信を殺す地雷になる（供給経路は違うが chat_routes の
            # supersede 自爆と同型）。
            if run_id:
                # A stop can outlive this room registration. Never translate
                # the captured run's stop into a kill of the room's NEW worker.
                await asyncio.to_thread(request_cli_run_stop, room_id, run_id)
            else:
                kill_cli_process(room_id, allow_arm_pending=False)
            yield {"type": "cancelled", "stopped": False}
            break

        try:
            event = await loop.run_in_executor(
                None, lambda: event_q.get(timeout=2)
            )
        except Exception as _qe:
            # queue.Empty (timeout)
            idle_seconds += 2
            if not isinstance(_qe, thread_queue.Empty):
                _cli_debug(f"event queue get raised {type(_qe).__name__}: {_qe}")
            if not cli_thread.is_alive():
                # The runner thread always puts its final events (result +
                # sentinel) before exiting; if they are still queued, keep
                # draining instead of declaring the turn dead.
                if event_q.qsize() > 0:
                    idle_seconds = 0
                    continue
                _cli_debug(
                    f"CLI thread died unexpectedly after {idle_seconds}s idle "
                    f"(backend={backend}, qsize={event_q.qsize()}, exc={type(_qe).__name__})"
                )
                yield {"type": "error", "message": "CLI process terminated unexpectedly"}
                break
            if idle_seconds >= 3600:  # 60 minute safety net
                _cli_debug(f"CLI timeout after {idle_seconds}s")
                yield {"type": "error", "message": f"CLI timeout after {idle_seconds}s"}
                break
            # SSE接続を維持するためキープアライブを送出
            yield {"type": "keepalive"}
            continue

        idle_seconds = 0
        if event is _SENTINEL:
            break
        if isinstance(event, dict):
            from app.services.artifact_url_guard import sanitize_artifact_public_urls
            if event.get("type") in {"text", "result"}:
                key = "text" if "text" in event else "content"
                if isinstance(event.get(key), str):
                    event = {**event, key: sanitize_artifact_public_urls(event[key])}
            if event.get("type") == "result" and not event.get("is_error"):
                timeline_turn_succeeded = True
        yield event
    try:   # what this turn took for parallel work (a file, the screen, the phone) is free again
        _work_locks.release_owner("room:" + room_id)
    except Exception as _lock_exc:  # noqa: BLE001
        _cli_debug(f"work lock release failed: {_lock_exc}")
    timeline_status = _commit_mentioned_timeline_draft(room_id, timeline_draft) if timeline_turn_succeeded else None
    if timeline_status:
        yield {"type": "text", "text": timeline_status}
