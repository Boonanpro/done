"""
Chat API Routes for Done Chat
Supports both Bearer token and HttpOnly Cookie authentication
"""
from fastapi import APIRouter, HTTPException, Depends, WebSocket, WebSocketDisconnect, Response, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from typing import Optional
from datetime import datetime, timezone
import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path

from app.config import settings

from app.services.auth_service import (
    decode_access_token, create_token_pair, refresh_tokens,
    TokenData
)
from app.services.chat_service import ChatService, parse_datetime
from app.models.chat_schemas import (
    # Auth
    RegisterRequest, LoginRequest, TokenResponse, RefreshTokenRequest,
    UserResponse, UserUpdateRequest,
    # Invite
    InviteCreateRequest, InviteResponse, InviteInfoResponse, InviteAcceptResponse,
    # Friends
    FriendResponse, FriendsListResponse,
    # Rooms
    RoomCreateRequest, RoomUpdateRequest, RoomResponse, RoomsListResponse,
    RoomMemberResponse, RoomMembersListResponse, AddMemberRequest,
    # Messages
    MessageSendRequest, MessageResponse, MessagesListResponse, ReadMarkResponse,
    # AI
    AISettingsResponse, AISettingsUpdateRequest, AISummaryResponse,
    # Dan Page & Proposals (2E & 2G)
    DanRoomResponse, ProposalResponse, ProposalsListResponse, ProposalActionRequest,
    # Sessions
    SessionResponse, SessionsListResponse, SessionCreateResponse,
    SessionActivateResponse, SessionUpdateRequest,
)

from pydantic import BaseModel, ValidationError


class CancelRequest(BaseModel):
    """キャンセルリクエスト"""
    session_id: str
    cancelled_user_message_id: Optional[str] = None
    # The server decides which of the user's messages Dan has not read yet, withdraws them and returns them
    # (docs/current/chat-timeline-definition.md). Clients that send this never guess from their own clock.
    withdraw_unread: bool = False
    # The words of the message being withdrawn while it may not be saved yet: the turn answering it keeps nothing.
    cancelled_user_message_text: Optional[str] = None


WITHDRAW_WINDOW_SECONDS = 1800


def _withdraw_unread(room_id: str, user_id: str, pending_texts=None, turn_started: bool = True) -> tuple[list, bool]:
    """The user's recent messages in this room that Dan has not read, deleted here and returned oldest first:
    - follow-ups still waiting in the resident session (pending_texts): Dan reads a follow-up only when it is handed over;
    - when the running turn has not done a single step yet, the messages after the last thing Dan did as the chat.
    Also says whether Dan had done anything since the first of the user's recent messages."""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    from app.services.run_service import background
    sb = ChatService().supabase
    since = (_dt.now(_tz.utc) - _td(seconds=WITHDRAW_WINDOW_SECONDS)).isoformat()
    mine = (sb.table("chat_messages").select("id,content,created_at").eq("room_id", room_id).eq("sender_id", user_id)
            .eq("sender_type", "human").gte("created_at", since).order("created_at").execute().data or [])
    mine = [m for m in mine if not (m.get("content") or "").startswith("🎙")]   # what was said on a call is not withdrawn
    if not mine:
        return [], False
    first = mine[0]["created_at"]
    runs = (sb.table("agent_runs").select("id,metadata").eq("room_id", room_id).gte("created_at", since)
            .execute().data or [])
    chat_runs = [r["id"] for r in runs if not background(r)]
    times = []
    if chat_runs:
        events = (sb.table("execution_events").select("created_at").eq("room_id", room_id).in_("run_id", chat_runs)
                  .gte("created_at", first).execute().data or [])
        times += [e["created_at"] for e in events]
    replies = (sb.table("chat_messages").select("created_at,ai_context").eq("room_id", room_id).eq("sender_type", "ai")
               .gte("created_at", first).execute().data or [])
    times += [r["created_at"] for r in replies if (r.get("ai_context") or {}).get("turn_id")]
    import re as _re
    # Python 3.10 reads only 3 or 6 fraction digits; the database writes any number (.9884 failed on 2026-10-02)
    parse = lambda t: _dt.fromisoformat(_re.sub(r"\.(\d+)", lambda f: "." + (f.group(1) + "000000")[:6], str(t).replace("Z", "+00:00")))
    last = max((parse(t) for t in times), default=None)
    unread = [m for m in mine if last is None or parse(m["created_at"]) > last] if not turn_started else []
    waiting = list(pending_texts or [])
    for m in reversed(mine):   # each waiting follow-up is the newest message with its words
        if (m.get("content") or "") in waiting and m not in unread:
            waiting.remove(m["content"]); unread.append(m)
    unread.sort(key=lambda m: m["created_at"])
    for m in unread:
        sb.table("chat_messages").delete().eq("id", m["id"]).eq("sender_type", "human").execute()
    if unread:
        from app.services.chat_service import refresh_room_preview_sync
        refresh_room_preview_sync(sb, room_id)
    return [{"id": m["id"], "content": m.get("content") or "", "created_at": m["created_at"]} for m in unread], last is not None

router = APIRouter(prefix="/chat", tags=["chat"])
security = HTTPBearer(auto_error=False)

# Cookie names
ACCESS_TOKEN_COOKIE = "done_access_token"
REFRESH_TOKEN_COOKIE = "done_refresh_token"
WORKSPACE_DIR = Path.home() / ".dan" / "workspace"
WORKSPACE_MEMORY_DIR = WORKSPACE_DIR / "memory"
COMPACTION_SNAPSHOT_INTERVAL_MESSAGES = 40
logger = logging.getLogger(__name__)


def _answer_to_context(answer_to) -> Optional[dict]:
    """The link from the owner's answer (a pressed Choice / a submitted Input of chat_shapes) to the part
    it answers, as the human message's ai_context: ``{"answer_to": {message_id, part, kind, value, question?}}``.

    Strict (chat_schemas.AnswerToLink): exact types, UUID message id, part-key shape, kind choice|input,
    non-empty value within the shared limits. Nothing is coerced or cut; anything else → None. On the
    request path the model itself already rejected a bad link with 422, so None here only means
    "no link"."""
    if answer_to is None:
        return None
    from app.models.chat_schemas import AnswerToLink
    try:
        link = answer_to if isinstance(answer_to, AnswerToLink) else AnswerToLink.model_validate(answer_to)
    except ValidationError:
        return None
    return {"answer_to": link.model_dump(exclude_none=True)}


class _AnswerLinkRejected(ValueError):
    """The answer's link does not point at a part of Dan's reply in this room (the send is refused)."""


def _check_answer_link(service, room_id: Optional[str], link: dict) -> None:
    """Refuse an answer whose link is not about this room: the reply must be an AI message of `room_id`
    and the part key must name one of that reply's parts (app.agent.chat_shapes.part_in_reply). The
    sender is already the authenticated owner of the message being saved; this ties the link to the
    room they are writing in, so a link cannot be pointed at another room's reply or at a part that
    is not there."""
    if not room_id:
        raise _AnswerLinkRejected("答えの相手の部屋が分かりません")
    rows = (service.supabase.table("chat_messages").select("id, room_id, sender_type, content, ai_context")
            .eq("id", link["message_id"]).eq("room_id", room_id).execute()).data or []
    if not rows or rows[0].get("sender_type") != "ai":
        raise _AnswerLinkRejected("答えの相手の返事がこの部屋にありません")
    row = rows[0]
    texts = [row.get("content") or ""]
    blocks = (row.get("ai_context") or {}).get("blocks") if isinstance(row.get("ai_context"), dict) else None
    for b in blocks or []:
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
            texts.append(b["text"])
    from app.agent import chat_shapes as _chat_shapes
    if not _chat_shapes.part_in_reply(texts, link["part"]):
        raise _AnswerLinkRejected("答えの相手の部品がその返事にありません")


def _replace_user_message(service, request, current_user, media_content: str, answer_ctx: Optional[dict], reply_to_id: Optional[str]) -> dict:
    """The replace path (re-send after a cancel): rewrite the owner's own human message in this room.

    Authorization comes first, with the same rules as a new message: the sender must be a member of the room
    of this request (as send_message checks), and the row must be the sender's own human message in that room
    (chat_service.is_own_message). No row → LookupError (the caller inserts instead, which checks membership
    again); anything else → PermissionError (refused). The update is also filtered on those columns so a
    concurrent change cannot widen it. The re-sent message replaces what was there: the text, the quote
    (reply_to: the validated quote of this request, or none) and the answer link (ai_context keeps its other
    keys; answer_to is replaced by the new link or removed for plain text). The returned row is re-read after
    the update, so the echo the screen gets is what was saved."""
    from app.services.chat_service import is_own_message, member_of_room_sync
    sb = service.supabase
    rid = request.replace_message_id
    room_id = request.session_id
    uid = current_user.user_id
    if not member_of_room_sync(sb, room_id, uid):
        raise PermissionError("この部屋には書き込めません")
    found = (sb.table("chat_messages").select("*").eq("id", rid).execute()).data or []
    if not found:
        raise LookupError(rid)
    row = found[0]
    if not is_own_message(row, room_id, uid, "human"):
        raise PermissionError("この発言は書き換えられません")
    ctx = dict(row.get("ai_context") or {}) if isinstance(row.get("ai_context"), dict) else {}
    ctx.pop("answer_to", None)
    if answer_ctx:
        ctx.update(answer_ctx)
    (sb.table("chat_messages").update({"content": media_content, "ai_context": ctx or None, "reply_to": reply_to_id or None})
     .eq("id", rid).eq("sender_id", uid).eq("room_id", room_id).eq("sender_type", "human").execute())
    updated = (sb.table("chat_messages").select("*").eq("id", rid).eq("room_id", room_id).execute()).data or []
    if not updated:
        raise LookupError(rid)
    return updated[0]


def _saved_send(service, room_id: Optional[str], user_id: str, message_id: Optional[str]) -> Optional[dict]:
    """A send whose id is already saved: the row, if it is this sender's own human message in this room (the
    same send tried again); None if nothing is saved under that id; MessageIdTaken if the id is someone else's
    or another room's message."""
    from app.services.chat_service import MessageIdTaken, is_own_message
    if not message_id or not room_id:
        return None
    rows = (service.supabase.table("chat_messages").select("*").eq("id", message_id).execute()).data or []
    if not rows:
        return None
    if not is_own_message(rows[0], room_id, user_id, "human"):
        raise MessageIdTaken("この発言の ID はほかの発言が使っています")
    return rows[0]


_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _is_uuid(value) -> bool:
    """send_message uses the client's id as the row id only in this shape (otherwise every request is a new row)."""
    return isinstance(value, str) and bool(_UUID_RE.fullmatch(value))


def _may_start_saved_before(right: Optional[dict], room_id: str, message_id: str) -> bool:
    """A request holding the start right of a send whose row was already there when it came to save it (a send tried
    again): start Dan's processing only if it is the same send in this process — a request here took the right earlier
    and gave it back without starting anything (or held it too long): the recovery for "saved, but nothing started it";
    or another request of the same send created the row while this one held the right (it saved first, without the
    right, and started nothing). Otherwise (saved before a Core restart, say) whether it started is unknown: it is not
    started again (the right is settled as unknown, so no later try starts it either, and "was it saved?" says so)."""
    from app.services.chat_service import send_right_row_created_while_held, settle_send_right_unknown
    if right is None:
        return False
    if right["returned"] or send_right_row_created_while_held("start", room_id, message_id, right["token"]):
        return True
    settle_send_right_unknown("start", room_id, message_id, right["token"])
    return False


def _reply_for(service, room_id: str, message: dict, known: Optional[dict]) -> Optional[dict]:
    """The quote of a saved row (its reply_to, in this room), reusing the one already looked up when it is the same."""
    rid = message.get("reply_to")
    if not rid:
        return None
    if known and known.get("id") == rid:
        return known
    from app.services.chat_service import reply_target_sync
    try:
        return reply_target_sync(service.supabase, room_id, rid)
    except Exception:
        return None


def _user_message_echo(message: dict, room_id: str, reply: Optional[dict], sender_display_name: Optional[str]) -> dict:
    """The SSE copy of the owner's saved message, built from the saved row (never from the request): the
    screen trusts this echo, and in particular marks a part answered only from its ai_context.answer_to.
    The quote comes from the row's reply_to (reply = that message of this room, chat_service.reply_target_sync)."""
    created = message.get("created_at")
    echo = {
        "id": message["id"],
        "room_id": message.get("room_id") or room_id,
        "sender_id": message.get("sender_id"),
        "sender_name": sender_display_name or message.get("sender_name") or "You",
        "sender_type": message.get("sender_type") or "human",
        "content": message.get("content") or "",
        "created_at": created.isoformat() if hasattr(created, "isoformat") else str(created),
    }
    if message.get("reply_to"):
        echo["reply_to_id"] = message["reply_to"]
        if reply and reply.get("id") == message["reply_to"]:
            echo["reply_to_message"] = {k: reply[k] for k in ("id", "sender_name", "sender_type", "content", "created_at")}
    if isinstance(message.get("ai_context"), dict) and message["ai_context"]:
        echo["ai_context"] = message["ai_context"]
    return echo


def _message_responses(rows) -> list[MessageResponse]:
    """保存済みメッセージ行を応答型に詰める。検証に失敗した行だけ落とす。

    以前は1行でも検証に失敗すると pydantic の ValidationError（ValueError の
    子クラス）が権限拒否用の except ValueError に吸われ、部屋全体が 403 に
    なって開けなくなった（sender_type='system' の行1件で発生、2026-09-14）。
    データ1行の不整合で部屋が死なないよう、壊れた行は警告して飛ばす。
    """
    out: list[MessageResponse] = []
    for m in rows:
        try:
            out.append(MessageResponse(**m))
        except ValidationError as e:
            logger.warning(
                "message row skipped (id=%s room=%s): %s",
                (m or {}).get("id"), str((m or {}).get("room_id"))[:8], str(e).splitlines()[0],
            )
    return out
DAN_LATENCY_LOG = Path(__file__).resolve().parents[2] / "dan_latency.log"


def _write_latency_log(message: str) -> None:
    try:
        timestamp = datetime.now(timezone.utc).isoformat()
        with DAN_LATENCY_LOG.open("a", encoding="utf-8") as f:
            f.write(f"{timestamp} {message}\n")
    except Exception:
        logger.debug("Failed to write DAN latency log", exc_info=True)

# ==================== Observer ====================
import asyncio as _asyncio_observer

# room_id → 最後の観察時点のDBメッセージ数
_observer_last_message_index: dict[str, int] = {}
# 現在実行中の観察者タスク（room_id → asyncio.Task）
_observer_running: dict[str, "_asyncio_observer.Task"] = {}
OBSERVER_ROOM_SUFFIX = "__observer"


def _get_session_title(room_id: str) -> str:
    """room_idからセッションタイトルを取得する"""
    try:
        from app.services.supabase_client import get_supabase_client
        sb = get_supabase_client().client
        # projectsテーブルのtitleを優先（Haikuが生成した正しいタイトル）
        result = sb.table("projects").select("title").eq("room_id", room_id).limit(1).execute()
        if result.data:
            title = result.data[0].get("title", "")
            if title and title != "新しいプロジェクト":
                return title
        # フォールバック: chat_rooms.name
        result = sb.table("chat_rooms").select("name").eq("id", room_id).limit(1).execute()
        if result.data:
            name = result.data[0].get("name", "")
            if name and name != "新しいプロジェクト":
                return name
    except Exception:
        pass
    return room_id[:8]


def _quiet_job_reports(room_id: str, since) -> list:
    """Results of work asked from a site (X運用室) since the last turn. They answer on the site and are not posted
    in the room's chat (parallel_job_runner.deliver), so this is how the room's Dan learns what was done there."""
    from app.services import command_job_state as state
    if not state.ROOT.exists():
        return []
    try:
        floor = parse_datetime(since).timestamp() if since else time.time() - 86400
    except ValueError:
        floor = time.time() - 86400
    found = []
    for p in state.ROOT.glob("*.json"):
        try:
            if p.stat().st_mtime < floor:
                continue
            s = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        at = s.get("quiet_delivered_at")
        if not (s.get("quiet") and s.get("room_id") == room_id and at):
            continue
        if parse_datetime(at).timestamp() < floor:
            continue
        text = (s.get("result") or s.get("error") or "").strip()
        if text:
            found.append((at, f"チャットに出していない作業（運用室・エディターの指示など）・{s.get('title') or ''}: {text[:1200]}"))
    return [line for _, line in sorted(found)]


def _room_reports(room_id: str, since) -> list:
    """Reports from work in other rooms since the last turn (room_reports). They are not in the chat, so this is how
    the room's Dan learns them; it tells the owner only what the owner needs."""
    from app.services import room_reports
    try:
        floor = parse_datetime(since).timestamp() if since else time.time() - 86400
    except ValueError:
        floor = time.time() - 86400
    try:
        rows = room_reports.since(room_id, floor)
    except (OSError, ValueError):
        return []
    return [f"チャットに出していない別の部屋からの報告（{r.get('source_title') or ''}、作業の部屋 /chat/{r.get('source_room_id') or ''}）。"
            f"本人に要る所だけ自分の言葉で伝える: {(r.get('text') or '')[:1500]}" for r in rows]


def _fetch_unseen_voice_digest(room_id: str) -> str:
    """直近のダン（チャットのターン）の返事より後に部屋へ入った、ダンがまだ読んでいない出来事をまとめる。
    音声会話（🎙）と、作業の報告（ターン外で部屋に書かれたダンの行）。

    音声モードの会話と作業の報告は DB（chat_messages）に直接保存され、CLI セッションを
    経由しないため、そのままではテキスト側のダンの記憶に入らない。
    次のターンの冒頭に合流させることで「部屋=共有記憶」を双方向にする
    （音声側は read_room_history / 接続時注入で逆方向を担う）。

    区切りは「チャットのターンが保存した返事」（ai_context に turn_id/blocks がある行）。以前は
    ダンの行なら何でも区切りにしていたので、作業の報告が1件入るとそれより前の音声が
    全部捨てられ、90分の音声指示を「正確には覚えていません」と答えた（2026-09-27）。
    """
    try:
        from app.services.supabase_client import get_supabase_client

        sb = get_supabase_client().client
        result = (
            sb.table("chat_messages")
            .select("sender_type,content,created_at,ai_context")
            .eq("room_id", room_id)
            .order("created_at", desc=True)
            .limit(300)
            .execute()
        )
        msgs = list(reversed(result.data or []))
        last_turn_idx = -1
        for i, m in enumerate(msgs):
            ctx = m.get("ai_context") or {}
            if m.get("sender_type") == "ai" and isinstance(ctx, dict) and (ctx.get("turn_id") or ctx.get("blocks")):
                last_turn_idx = i
        lines = []
        for m in msgs[last_turn_idx + 1 :]:
            c = (m.get("content") or "").strip()
            if c.startswith("🎙"):
                from app.api.voicelog_routes import voice_text, is_backchannel
                who = "ユーザー" if m.get("sender_type") == "human" else "あなた（音声モードの自分）"
                text = voice_text(c[len("🎙"):])
                if not text or (who != "ユーザー" and is_backchannel(text)):
                    continue
                if lines and lines[-1].startswith(who + ": "):   # one utterance cut into segments
                    lines[-1] += text[:600]
                else:
                    lines.append(f"{who}: {text[:600]}")
            elif m.get("sender_type") == "ai" and c:
                lines.append(f"作業の報告（部屋に届いた分）: {c[:1200]}")
        since = msgs[last_turn_idx].get("created_at") if last_turn_idx >= 0 else None
        lines += _quiet_job_reports(room_id, since)
        lines += _room_reports(room_id, since)
        if not lines:
            return ""
        digest = "\n".join(lines)
        if len(digest) > 16000:
            digest = "…（前略）\n" + digest[-16000:]
        return (
            "【あなたがまだ目を通していない、この部屋の音声会話と作業の報告（古い順）】\n"
            + digest
            + "\n【ここまで。以下が今回のメッセージ】\n\n"
        )
    except Exception:
        return ""


def _fetch_messages_since(room_id: str, last_index: int) -> str:
    """last_index以降のメッセージをDBから取得してテキスト化する"""
    try:
        from app.services.supabase_client import get_supabase_client
        sb = get_supabase_client().client
        result = (
            sb.table("chat_messages")
            .select("sender_type,content,created_at")
            .eq("room_id", room_id)
            .order("created_at", desc=False)
            .execute()
        )
        messages = result.data or []
        # last_index以降のメッセージを取得
        new_messages = messages[last_index:]
        if not new_messages:
            return ""
        lines = []
        for i, msg in enumerate(new_messages, start=last_index + 1):
            sender = "ユーザー" if msg["sender_type"] == "human" else "ダン"
            content = (msg.get("content") or "")[:2000]  # 個別メッセージは2000文字で切る
            lines.append(f"[{i}] {sender}: {content}")
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"[Observer] Failed to fetch messages: {e}")
        return ""


async def _run_single_observer(
    room_id: str,
    user_id: str,
    observer_name: str,
    checklist_path: Path,
    conversation_text: str,
) -> dict:
    """1つの観察者を実行する。{"files": [...], "summary": "..."} を返す。"""
    if not checklist_path.exists():
        logger.info(f"[Observer:{observer_name}] {checklist_path.name} not found, skipping")
        return {"files": [], "summary": ""}

    checklist = checklist_path.read_text(encoding="utf-8")
    if conversation_text:
        prompt = (
            f"[OBSERVER MODE] これはユーザーからのメッセージではなく、システムによる自動観察リクエストです。\n"
            f"ユーザーには見えません。チャットに返答しないでください。\n\n"
            f"ROOM_ID: {room_id}\n\n"
            f"以下は直前の会話内容です:\n\n{conversation_text}\n\n"
            f"---\n\n以下のチェックリストに従い、上記の会話を振り返ってください。\n"
            f"該当があればファイルを直接編集してください。なければ何もしないでください。\n\n"
            f"---\n{checklist}\n---\n\n"
            f"何も記録しなかった場合は一切何も返答せず、空のまま終了せよ（「学びなし」「該当なし」等も返答しない）。\n"
            f"記録した場合のみ、日本語箇条書き3行以内で要約を返答。"
        )
    else:
        prompt = (
            f"[OBSERVER MODE] これはユーザーからのメッセージではなく、システムによる自動メンテナンスリクエストです。\n"
            f"ユーザーには見えません。チャットに返答しないでください。\n\n"
            f"以下のチェックリストに従い、指定されたファイルの整理を行ってください。\n"
            f"該当があればファイルを直接編集してください。なければ何もしないでください。\n\n"
            f"---\n{checklist}\n---\n\n"
            f"何も変更しなかった場合は一切何も返答せず、空のまま終了せよ（「変更なし」等も返答しない）。\n"
            f"変更した場合のみ、日本語箇条書き3行以内で要約を返答。"
        )

    edited_files: list[str] = []
    summary = ""
    observer_room_id = f"{room_id}{OBSERVER_ROOM_SUFFIX}"
    try:
        from app.agent.cli_runner import process_message_cli
        async for event in process_message_cli(
            room_id=observer_room_id,
            user_id=user_id,
            content=prompt,
            system_prompt=(
                f"あなたは観察者モード（{observer_name}）です。指示されたファイル編集を行ってください。\n"
                f"【返答ルール】\n"
                f"- 何も記録しなかった場合: 何も返答せず終了\n"
                f"- 記録した場合: 日本語で箇条書き3行以内の要約のみ返答（例:「- RULES.mdに○○を追加」「- 計画を更新: Phase 1を完了済みに変更」）\n"
                f"- 内部思考・英語・説明文は一切含めない"
            ),
            skip_save=True,
            skip_resume=True,
            cwd=str(Path(__file__).parent.parent.parent),  # D:/done
        ):
            if event["type"] == "tool_use":
                tool_name = event.get("name", "")
                if tool_name in ("Edit", "Write", "mcp__dan-tools__write_file"):
                    tool_input = event.get("input", {})
                    file_path = tool_input.get("file_path", "") or tool_input.get("path", "")
                    if file_path and file_path not in edited_files:
                        edited_files.append(file_path)
            elif event["type"] == "result":
                summary = event.get("text", "")
                logger.info(f"[Observer:{observer_name}] Completed for room {room_id} (edited={len(edited_files)} files)")
            elif event["type"] == "error":
                logger.warning(f"[Observer:{observer_name}] Error for room {room_id}: {event.get('message')}")
    except Exception as e:
        logger.error(f"[Observer:{observer_name}] Failed for room {room_id}: {e}")
    return {"files": edited_files, "summary": summary}


async def _run_observers(room_id: str, user_id: str):
    """2つの観察者を逐次実行する（ダン回答完了後に即座に呼ばれる）"""
    last_index = _observer_last_message_index.get(room_id, 0)
    logger.info(f"[Observer] Starting for room {room_id} (last_index={last_index})")

    try:
        # DBからメッセージ取得
        conversation_text = _fetch_messages_since(room_id, last_index)
        if not conversation_text:
            logger.info(f"[Observer] No new messages for room {room_id}, skipping")
            return

        # 現在のメッセージ数を記録
        try:
            from app.services.supabase_client import get_supabase_client
            sb = get_supabase_client().client
            count_result = sb.table("chat_messages").select("id", count="exact").eq("room_id", room_id).execute()
            _observer_last_message_index[room_id] = count_result.count or 0
        except Exception:
            pass

        observer_dir = Path(__file__).parent.parent.parent / ".claude"

        # 計画 → 学び+メタ認知 の順で逐次実行
        summaries: list[str] = []
        all_edited: list[str] = []

        def _is_meaningful_summary(text: str) -> bool:
            """変更なし系のサマリーを除外する"""
            if not text.strip():
                return False
            skip_phrases = [
                "変更なし", "学びなし", "計画なし", "更新不要", "記録不要",
                "何も記録", "終了します", "該当なし", "特になし", "観察完了",
                "No update", "no change", "no new", "no learnings",
                "nothing to record", "no issues", "no errors",
                "no user feedback", "no coding", "no design",
            ]
            lower = text.lower()
            return not any(phrase.lower() in lower for phrase in skip_phrases)

        plan_result = await _run_single_observer(room_id, user_id, "計画", observer_dir / "observer_planning.md", conversation_text)
        all_edited += plan_result["files"]
        if _is_meaningful_summary(plan_result["summary"]):
            summaries.append(f"【計画】{plan_result['summary']}")

        learn_result = await _run_single_observer(room_id, user_id, "学び+メタ認知", observer_dir / "observer_learning.md", conversation_text)
        all_edited += learn_result["files"]
        if _is_meaningful_summary(learn_result["summary"]):
            summaries.append(f"【学び】{learn_result['summary']}")

        logger.info(f"[Observer] Both observers completed for room {room_id} (total edited={len(all_edited)} files)")

        # 意味のあるサマリーがある場合のみ通知を作成
        if summaries:
            await _create_observer_notification(room_id, user_id, summaries)

    except Exception as e:
        logger.error(f"[Observer] Failed for room {room_id}: {e}")
    finally:
        _observer_running.pop(room_id, None)


async def _create_observer_notification(room_id: str, user_id: str, summaries: list[str]):
    """観察者の記録内容を通知として作成する"""
    try:
        session_title = _get_session_title(room_id)
        content = f"セッション「{session_title}」\n\n" + "\n\n".join(summaries)
        title = "観察者: 記録を更新しました"

        from app.services.supabase_client import get_supabase_client
        sb = get_supabase_client().client
        # 同じルームの旧 observation を失効させ、通知タブに無限蓄積しないようにする
        # （情報通知は最新1件だけ pending で残す）
        try:
            sb.table("dan_proposals").update({"status": "expired"}).eq(
                "user_id", user_id
            ).eq("type", "observation").eq("source_room_id", room_id).eq(
                "status", "pending"
            ).execute()
        except Exception:
            logger.warning("[Observer] prior observation expire failed (non-fatal)")
        sb.table("dan_proposals").insert({
            "user_id": user_id,
            "type": "observation",
            "title": title,
            "content": content,
            "source_room_id": room_id,
            "status": "pending",
        }).execute()
        logger.info(f"[Observer] Notification created for room {room_id}")
    except Exception as e:
        logger.error(f"[Observer] Failed to create notification: {e}")


def _trigger_observer(room_id: str, user_id: str):
    """ダンの回答完了後に観察者を即座に起動する。前の観察者が実行中ならスキップ。"""
    if os.getenv("DAN_OBSERVER_ENABLED", "false").lower() in {"0", "false", "no", "off"}:
        logger.info("[Observer] Skipped because DAN_OBSERVER_ENABLED is disabled for room %s", room_id)
        return
    # 前の観察者がまだ実行中ならスキップ
    existing = _observer_running.get(room_id)
    if existing and not existing.done():
        logger.info(f"[Observer] Skipped for room {room_id}: previous observer still running")
        return

    try:
        loop = _asyncio_observer.get_running_loop()
        task = loop.create_task(_run_observers(room_id, user_id))
        _observer_running[room_id] = task
        logger.info(f"[Observer] Triggered for room {room_id}")
    except RuntimeError:
        pass


async def _notify_dan_completion(
    room_id: str,
    user_id: str,
    project_id: str | None,
    final_text: str = "",
) -> None:
    """Best-effort browser/PWA push when a Dan run finishes."""
    try:
        # 👍リアクションだけのターンは通知しない（受領スタンプに通知価値はない）。
        if (final_text or "").strip() == "👍":
            return
        # 「伝えることは無い」の印だけの返事は通知しない（app/agent/reply_text.py。保存もしていない）。
        from app.agent.reply_text import is_silent_reply
        if is_silent_reply(final_text):
            return
        from app.services.push_service import get_push_service

        body = _compact_text(final_text, 120) if final_text else ""
        if not body:
            body = "Danの作業が完了しました"
        url = f"/chat/{project_id}" if project_id else "/chat"
        title = "Dan"
        # 一覧に出さない部屋（ダン開発室のボードの会話の部屋）の通知は、その部屋ではなく元の部屋（ダン開発室）を開く。
        def _hidden_origin(pid):   # 同期の DB 呼び出しはスレッドで（イベントループを止めない）
            from app.services.project_service import ProjectService
            ps = ProjectService()
            row = (ps.supabase.table("projects").select("metadata,origin_room_id,title").eq("id", pid).limit(1).execute().data or [{}])[0]
            if not ((row.get("metadata") or {}).get("hidden") and row.get("origin_room_id")):
                return None
            origin = (ps.supabase.table("projects").select("id,title").eq("room_id", row["origin_room_id"]).limit(1).execute().data or [{}])[0]
            return (origin, row) if origin.get("id") else None
        try:
            found = await asyncio.to_thread(_hidden_origin, project_id) if project_id else None
            if found:
                origin, row = found
                url = f"/chat/{origin['id']}"
                title = (origin.get("title") or "Dan")[:40]
                body = _compact_text(f"{(row.get('title') or '').removeprefix('ダン開発室: ').removeprefix('参謀: ')}: {body}", 120)
        except Exception as e:
            logger.debug("hidden-room push redirect skipped (room=%s): %s", room_id, e)
        svc = get_push_service()
        await svc.notify_room(
            room_id=room_id,
            exclude_type="ai",
            title=title,
            body=body,
            url=url,
        )
        await svc.notify_room(
            room_id=f"user:{user_id}",
            exclude_type="ai",
            title=title,
            body=body,
            url=url,
        )
    except Exception as e:
        logger.debug("Dan completion push skipped (room=%s): %s", room_id, e)

REPLAN_KEYWORDS = (
    "やっぱり",
    "方針変更",
    "方向転換",
    "仕様変更",
    "変更したい",
    "見直し",
    "再計画",
    "再提案",
    "再調査",
    "別案",
    "ピボット",
    "change direction",
    "replan",
    "pivot",
    "revise plan",
)


def _is_replan_request(text: str) -> bool:
    """ユーザー入力が再計画リクエストかを緩く判定する。"""
    if not text:
        return False
    lowered = text.lower()
    return any(keyword in text or keyword in lowered for keyword in REPLAN_KEYWORDS)


def _extract_skill_command(text: str) -> tuple:
    """
    メッセージ先頭の /skill-name を検出。
    Returns: (skill_name or None, remaining_content)
    """
    if not text or not text.startswith("/"):
        return None, text
    match = re.match(r'^/([a-zA-Z0-9_-]+)\s*(.*)', text, re.DOTALL)
    if not match:
        return None, text
    skill_name = match.group(1)
    remaining = match.group(2).strip()
    return skill_name, remaining


def _compact_text(text: str, limit: int = 220) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = " ".join(line.strip() for line in text.split("\n") if line.strip())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "..."


def _build_content_with_media(content: str, image_urls: list, file_urls: list | None = None) -> str:
    """画像URL・ファイルURLをcontentの先頭に付加する（同期・即時）。"""
    import os
    upload_dir = os.path.join(os.path.dirname(__file__), "..", "..", "uploads")
    upload_dir = os.path.normpath(upload_dir)
    VIDEO_EXTS = {".mp4", ".avi", ".mov", ".mkv", ".webm"}
    lines = []
    for url in (image_urls or []):
        filename = url.split("/")[-1]
        local_path = os.path.join(upload_dir, filename).replace("\\", "/")
        lines.append(f"[添付画像: {local_path}]")
    for f in (file_urls or []):
        name = f.get("name", "file")
        url = f.get("url", "")
        ext = os.path.splitext(name)[1].lower()
        if ext in VIDEO_EXTS:
            lines.append(f"[添付動画: {name} ({url})]")
        else:
            lines.append(f"[添付ファイル: {name} ({url})]")
    if not lines:
        return content
    prefix = "\n".join(lines)
    return f"{prefix}\n\n{content}" if content.strip() else prefix


from app.paths import DAN_WORKSPACE as _DAN_WS
_PROPOSALS_DIR = (_DAN_WS / "proposals").as_posix()
_UPLOADS_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "uploads")) if 'os' in dir() else None

def _get_uploads_dir():
    import os as _os
    return _os.path.normpath(_os.path.join(_os.path.dirname(__file__), "..", "..", "uploads"))

_URL_TO_LOCAL_PATTERNS = [
    # /api/v1/proposals/{filename} → D:/dan-workspace/proposals/{filename}
    (re.compile(r'https?://localhost[:\d]*/api/v1/proposals/([\w._-]+\.html?)'), lambda m: f"{_PROPOSALS_DIR}/{m.group(1)}"),
    # /api/v1/files/{filename} → D:/done/uploads/{filename}
    (re.compile(r'https?://localhost[:\d]*/api/v1/files/([\w._-]+)'), lambda m: f"{_get_uploads_dir()}/{m.group(1)}"),
    # D:/path/to/file.html (Windows absolute paths in message text)
    (re.compile(r'(?<!\w)([A-Za-z]:/[\w./_-]+\.(?:html?|png|jpe?g|gif|webp|mp4|avi|mov|mkv|webm|pdf))(?!\w)'), lambda m: m.group(1)),
]


async def _save_media_artifacts(
    image_urls: list,
    file_urls: list | None,
    message_content: str,
    room_id: str,
) -> None:
    """ユーザーが送った画像/HTMLをGeminiで抽出し、永続アーティファクトとして保存する。

    ダンの起動を待たせず裏で走る（_save_media_artifacts_in_background）。このターンのダンは添付そのものを
    読めるので、記述は次のターン以降の一覧に載れば足りる。動画はここで解析しない: ダンが要る時に video ツールで見る。

    検知対象:
    - image_urls: フロントエンドから添付された画像
    - file_urls: フロントエンドから添付されたファイル
    - message_content内のURL: localhost URL、ローカルファイルパス
    """
    import os
    from app.services.artifact_vision import (
        extract_and_save_media_batch,
        IMAGE_EXTS, HTML_EXTS,
    )

    upload_dir = os.path.join(os.path.dirname(__file__), "..", "..", "uploads")
    upload_dir = os.path.normpath(upload_dir)

    image_paths = []
    html_paths = []

    # 1. 添付画像（image_urls）
    for url in (image_urls or []):
        filename = url.split("/")[-1]
        local_path = os.path.join(upload_dir, filename)
        if os.path.exists(local_path):
            image_paths.append(local_path)

    # 2. 添付ファイル（file_urls）
    for f in (file_urls or []):
        name = f.get("name", "file")
        url = f.get("url", "")
        ext = os.path.splitext(name)[1].lower()
        filename = url.split("/")[-1]
        local_path = os.path.join(upload_dir, filename)
        if not os.path.exists(local_path):
            continue
        if ext in IMAGE_EXTS:
            image_paths.append(local_path)
        elif ext in HTML_EXTS:
            html_paths.append(local_path)

    # 3. メッセージテキスト中のURL・ファイルパスを検知
    seen_paths = set(image_paths + html_paths)
    for pattern, resolver in _URL_TO_LOCAL_PATTERNS:
        for match in pattern.finditer(message_content or ""):
            local_path = os.path.normpath(resolver(match))
            if local_path in seen_paths or not os.path.exists(local_path):
                continue
            seen_paths.add(local_path)
            ext = os.path.splitext(local_path)[1].lower()
            if ext in IMAGE_EXTS:
                image_paths.append(local_path)
            elif ext in HTML_EXTS:
                html_paths.append(local_path)

    if not image_paths and not html_paths:
        return

    await extract_and_save_media_batch(
        image_paths=image_paths,
        video_paths=[],
        html_paths=html_paths,
        video_analyses={},
        room_id=room_id,
    )


_media_artifact_tasks: set = set()


def _save_media_artifacts_in_background(**kwargs) -> None:
    """Nothing slow stands between a saved message and Dan starting: until Dan has started, the turn lives only in this
    request, and a request that waits in silence is cut by the relay after about two minutes (2026-10-09: two sends
    were lost this way with no error)."""
    async def run():
        try:
            await _save_media_artifacts(**kwargs)
        except Exception as media_err:
            logger.warning("Media artifact extraction failed (non-blocking): %s", media_err)

    task = asyncio.create_task(run())
    _media_artifact_tasks.add(task)
    task.add_done_callback(_media_artifact_tasks.discard)


async def _save_written_artifacts(written_file_paths: list[str], room_id: str) -> None:
    """CLI完了後、ダンが書き出したファイルからビジュアル成果物を検知してGemini抽出・保存する。

    対象: HTML, 画像, 動画ファイル
    """
    import os
    from app.services.artifact_vision import (
        extract_and_save_artifact, extract_and_save_image, extract_and_save_video,
        IMAGE_EXTS, VIDEO_EXTS,
    )

    HTML_EXTS = {".html", ".htm"}
    tasks = []

    for path in written_file_paths:
        if not os.path.exists(path):
            continue
        ext = os.path.splitext(path)[1].lower()
        name = os.path.splitext(os.path.basename(path))[0]

        if ext in HTML_EXTS:
            # HTML → スクショ+ソース抽出
            artifact_type = "proposal"
            if "dashboard" in path.lower():
                artifact_type = "dashboard"
            elif "hp-projects" in path.lower():
                artifact_type = "hp"
            tasks.append(extract_and_save_artifact(
                artifact_file_path=path,
                artifact_name=name,
                artifact_type=artifact_type,
                room_id=room_id,
            ))
        elif ext in IMAGE_EXTS:
            tasks.append(extract_and_save_image(path, room_id))
        elif ext in VIDEO_EXTS:
            tasks.append(extract_and_save_video(path, room_id))

    if tasks:
        import asyncio
        results = await asyncio.gather(*tasks, return_exceptions=True)
        saved = sum(1 for r in results if not isinstance(r, Exception) and r)
        logger.info("Post-CLI artifact extraction: %d/%d saved for room %s", saved, len(tasks), room_id)


async def _register_written_chat_artifacts(
    written_file_paths: list[str],
    room_id: str | None,
    project_id: str | None,
    user_id: str,
    result_text: str = "",
) -> None:
    """Register production artifacts even if the Claude Code hook missed them."""
    from app.services.chat_artifact_registration import register_written_chat_artifacts

    await register_written_chat_artifacts(
        written_file_paths,
        room_id,
        project_id,
        user_id,
    )


def _artifact_slugs_from_written_paths(written_file_paths: list[str]) -> list[str]:
    """Extract root artifact slugs from written frontend artifact paths."""
    from app.services.chat_artifact_registration import artifact_slugs_from_written_paths

    return artifact_slugs_from_written_paths(written_file_paths)


def _fetch_latest_user_message_from_room(service: ChatService, room_id: str) -> str:
    """指定ルームの最新ユーザーメッセージを取得する（旧データ互換を含む）。"""
    if not room_id:
        return ""
    try:
        result = (
            service.supabase.table("chat_messages")
            .select("content, sender_type")
            .eq("room_id", room_id)
            .in_("sender_type", ["human", "user"])
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        if not result.data:
            return ""
        return result.data[0].get("content", "") or ""
    except Exception as e:
        logger.warning("Failed to fetch latest user message (room=%s): %s", room_id, e)
        return ""


def _build_session_memory_summary_entry(
    *,
    archive_type: str,
    room_id: str,
    messages: list[dict],
    project_title: str = "",
    project_status: str = "",
    message_count: Optional[int] = None,
) -> Optional[str]:
    if not messages:
        return None

    chronological = list(reversed(messages))
    created_values = []
    for msg in chronological:
        dt = parse_datetime(msg.get("created_at"))
        if dt:
            created_values.append(dt)

    period_label = "-"
    if created_values:
        period_label = (
            f"{created_values[0].strftime('%Y-%m-%d %H:%M:%S')} -> "
            f"{created_values[-1].strftime('%Y-%m-%d %H:%M:%S')}"
        )

    user_msgs = [m for m in chronological if m.get("sender_type") == "human"]
    ai_msgs = [m for m in chronological if m.get("sender_type") == "ai"]
    last_user = _compact_text(user_msgs[-1]["content"]) if user_msgs else "-"
    last_ai = _compact_text(ai_msgs[-1]["content"]) if ai_msgs else "-"

    recent = chronological[-8:]
    excerpt_lines = []
    for m in recent:
        role = "User" if m.get("sender_type") == "human" else "Assistant"
        excerpt_lines.append(f"- {role}: {_compact_text(m.get('content', ''), limit=160)}")

    now = datetime.now()
    ts = now.strftime("%Y-%m-%d %H:%M:%S")
    project_label = project_title.strip() if project_title else "-"
    status_label = project_status.strip() if project_status else "-"
    total_count = message_count if message_count is not None else len(messages)

    return (
        f"### {ts} [{archive_type}] room={room_id}\n"
        f"- mode: chat\n"
        f"- project_title: {project_label}\n"
        f"- project_status: {status_label}\n"
        f"- total_messages: {total_count}\n"
        f"- sampled_messages: {len(messages)}\n"
        f"- period: {period_label}\n\n"
        f"#### Last User Intent\n{last_user}\n\n"
        f"#### Last Assistant Response\n{last_ai}\n\n"
        f"#### Recent Excerpts\n" + ("\n".join(excerpt_lines) if excerpt_lines else "- (none)") + "\n\n"
    )


def _append_memory_entry(entry: str) -> None:
    if not entry:
        return

    try:
        WORKSPACE_MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        date_str = now.strftime("%Y-%m-%d")
        log_path = WORKSPACE_MEMORY_DIR / f"{date_str}.md"
        with log_path.open("a", encoding="utf-8") as f:
            f.write(entry)
    except Exception as e:
        logger.warning("Failed to append memory entry: %s", e)


async def _archive_session_summary(
    *,
    service: ChatService,
    user_id: str,
    room_id: str,
    archive_type: str,
    project_title: str = "",
    project_status: str = "",
    force: bool = False,
) -> None:
    try:
        count_result = (
            service.supabase.table("chat_messages")
            .select("id", count="exact")
            .eq("room_id", room_id)
            .execute()
        )
        total_messages = count_result.count or 0
        if total_messages == 0:
            return

        # force=True（削除時）はLLM要約を使用
        if force:
            await _archive_session_with_llm(
                service=service,
                user_id=user_id,
                room_id=room_id,
            )
            return

        # 定期アーカイブ（force=False）は従来通り
        if total_messages < COMPACTION_SNAPSHOT_INTERVAL_MESSAGES:
            return
        if total_messages % COMPACTION_SNAPSHOT_INTERVAL_MESSAGES != 0:
            return

        sample_limit = min(120, total_messages)
        messages = await service.get_messages(room_id, user_id, limit=sample_limit)
        entry = _build_session_memory_summary_entry(
            archive_type=archive_type,
            room_id=room_id,
            messages=messages,
            project_title=project_title,
            project_status=project_status,
            message_count=total_messages,
        )
        _append_memory_entry(entry or "")
    except Exception as e:
        logger.warning("Failed to archive session summary (%s): %s", archive_type, e)


async def _collect_messages_for_archive(
    *,
    service: ChatService,
    user_id: str,
    room_id: str,
) -> list[dict] | None:
    """
    アーカイブ用のメッセージをDBから収集（高速）。
    LLM呼び出しは行わない。削除前に呼び出すこと。
    """
    try:
        count_result = (
            service.supabase.table("chat_messages")
            .select("id", count="exact")
            .eq("room_id", room_id)
            .execute()
        )
        total_messages = count_result.count or 0
        if total_messages == 0:
            return None

        # last_compacted_at を取得
        last_compacted_at = None
        try:
            from app.agent.v2.session import get_session_store
            store = get_session_store()
            session = await store.get_or_create(room_id, user_id)
            last_compacted_at_str = session.get_context("last_compacted_at")
            if last_compacted_at_str:
                last_compacted_at = parse_datetime(last_compacted_at_str)
        except Exception as e:
            logger.warning(f"Failed to get session context for {room_id}: {e}")

        # メッセージ取得
        query = (
            service.supabase.table("chat_messages")
            .select("sender_type, content, created_at")
            .eq("room_id", room_id)
            .order("created_at", desc=False)
        )
        if last_compacted_at:
            query = query.gt("created_at", last_compacted_at.isoformat())

        result = query.execute()
        return result.data or None
    except Exception as e:
        logger.warning("Failed to collect messages for archive: %s", e)
        return None


async def _run_archive_in_background(room_id: str, messages: list[dict]) -> None:
    """
    収集済みメッセージからLLM要約を生成してファイルに書き込む（バックグラウンド用）。
    """
    try:
        await _archive_messages_with_llm(room_id=room_id, messages=messages)
    except Exception as e:
        logger.warning("Background archive failed for session %s: %s", room_id, e)


async def _archive_messages_with_llm(
    *,
    room_id: str,
    messages: list[dict],
) -> None:
    """収集済みメッセージからLLM要約を生成してファイルに追記する。"""
    import anthropic
    from datetime import timedelta

    # LLM用フォーマットに変換
    llm_messages = []
    for msg in messages:
        role = "user" if msg.get("sender_type") in ("human", "user") else "assistant"
        content = msg.get("content", "")
        if not content:
            continue
        llm_messages.append({"role": role, "content": content})

    if not llm_messages:
        return

    # 隣接する同一roleのメッセージをマージ
    merged = []
    for msg in llm_messages:
        if merged and merged[-1]["role"] == msg["role"]:
            merged[-1]["content"] += "\n\n" + msg["content"]
        else:
            merged.append(dict(msg))
    llm_messages = merged

    if llm_messages and llm_messages[0]["role"] == "assistant":
        llm_messages.insert(0, {"role": "user", "content": "(会話の続き)"})

    # 文字数制限
    total_chars = sum(len(m["content"]) for m in llm_messages)
    if total_chars > 80000:
        trimmed = []
        char_count = 0
        for msg in reversed(llm_messages):
            char_count += len(msg["content"])
            trimmed.append(msg)
            if char_count > 80000:
                break
        llm_messages = list(reversed(trimmed))
        if llm_messages and llm_messages[0]["role"] == "assistant":
            llm_messages.insert(0, {"role": "user", "content": "(会話の続き)"})

    flush_system = """あなたは会話ログの圧縮係です。

以下の会話の全内容を箇条書きで要約してください。

ルール:
- 全てのトピック・やり取りを漏れなく含める。省略禁止。
- 各トピックは1-2行で簡潔に。
- ユーザーの質問・相談内容、それに対する回答・結果を両方含める。
- 具体的な固有名詞（店名、商品名、URL、金額等）は省略せず残す。
- 「重要かどうか」の判断はしない。全て記録する。
- テキスト出力のみ。ツールは使わない。
"""

    llm_messages.append({
        "role": "user",
        "content": "上記の会話の全内容を箇条書きで要約してください。省略禁止。"
    })

    model = "MiniMax-M2.5"
    if settings.MINIMAX_API_KEY:
        client = anthropic.AsyncAnthropic(
            api_key=settings.MINIMAX_API_KEY,
            base_url="https://api.minimax.io/anthropic",
        )
    elif settings.ANTHROPIC_API_KEY:
        client = anthropic.AsyncAnthropic(
            api_key=settings.ANTHROPIC_API_KEY,
        )
    else:
        logger.warning("No LLM API key available for archive")
        return

    response = await client.messages.create(
        model=model,
        max_tokens=4000,
        system=flush_system,
        messages=llm_messages,
    )

    text_parts = []
    for block in response.content:
        if block.type == "text":
            text_parts.append(block.text.strip())
    summary = "\n\n".join(text_parts) if text_parts else ""

    if not summary:
        logger.warning(f"LLM summary generation failed for session {room_id}")
        return

    jst = timezone(timedelta(hours=9))
    last_msg_created_at = messages[-1].get("created_at")
    if last_msg_created_at:
        msg_date = parse_datetime(last_msg_created_at).astimezone(jst)
    else:
        msg_date = datetime.now(jst)
    date_str = msg_date.strftime("%Y-%m-%d")
    time_str = msg_date.strftime("%H:%M")

    WORKSPACE_MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    filepath = WORKSPACE_MEMORY_DIR / f"{date_str}.md"

    entry = f"\n\n## {time_str} session={room_id} [delete-archive]\n\n{summary}\n"
    with filepath.open("a", encoding="utf-8") as f:
        f.write(entry)
    logger.info(f"Delete archive (LLM summary) saved to {filepath}")

    await _update_long_term_memory_standalone(client, model, summary)


async def _archive_session_with_llm(
    *,
    service: ChatService,
    user_id: str,
    room_id: str,
) -> None:
    """
    セッション削除時のLLM要約アーカイブ。

    1. agent_sessions_v2 から last_compacted_at を確認
    2. last_compacted_at 以降のメッセージだけを抽出（コンパクション済み分を除外）
    3. LLMで要約して日付ファイルに追記
    4. MEMORY.md（長期記憶）も更新
    """
    import anthropic
    from datetime import timedelta

    # 1. セッションから last_compacted_at を取得
    last_compacted_at = None
    try:
        from app.agent.v2.session import get_session_store
        store = get_session_store()
        session = await store.get_or_create(room_id, user_id)
        last_compacted_at_str = session.get_context("last_compacted_at")
        if last_compacted_at_str:
            last_compacted_at = parse_datetime(last_compacted_at_str)
            logger.info(f"Session {room_id} last_compacted_at: {last_compacted_at_str}")
    except Exception as e:
        logger.warning(f"Failed to get session context for {room_id}: {e}")

    # 2. メッセージ取得（last_compacted_at以降、または全件）
    query = (
        service.supabase.table("chat_messages")
        .select("sender_type, content, created_at")
        .eq("room_id", room_id)
        .order("created_at", desc=False)
    )
    if last_compacted_at:
        query = query.gt("created_at", last_compacted_at.isoformat())

    result = query.execute()
    messages = result.data or []

    if not messages:
        logger.info(f"No uncompacted messages for session {room_id}, skipping archive")
        return

    # 3. LLM用フォーマットに変換（sender_type → role）
    llm_messages = []
    for msg in messages:
        role = "user" if msg.get("sender_type") in ("human", "user") else "assistant"
        content = msg.get("content", "")
        if not content:
            continue
        llm_messages.append({"role": "user" if role == "user" else "assistant", "content": content})

    if not llm_messages:
        return

    # 隣接する同一roleのメッセージをマージ（Anthropic APIの制約対応）
    merged = []
    for msg in llm_messages:
        if merged and merged[-1]["role"] == msg["role"]:
            merged[-1]["content"] += "\n\n" + msg["content"]
        else:
            merged.append(dict(msg))
    llm_messages = merged

    # 先頭がassistantの場合、空のuserメッセージを挿入
    if llm_messages and llm_messages[0]["role"] == "assistant":
        llm_messages.insert(0, {"role": "user", "content": "(会話の続き)"})

    # 文字数制限（80K超の場合は直近分に制限）
    total_chars = sum(len(m["content"]) for m in llm_messages)
    if total_chars > 80000:
        trimmed = []
        char_count = 0
        for msg in reversed(llm_messages):
            char_count += len(msg["content"])
            trimmed.append(msg)
            if char_count > 80000:
                break
        llm_messages = list(reversed(trimmed))
        # 先頭がassistantの場合の再チェック
        if llm_messages and llm_messages[0]["role"] == "assistant":
            llm_messages.insert(0, {"role": "user", "content": "(会話の続き)"})

    # 4. LLM呼び出し（runner.pyと同じプロンプト）
    flush_system = """あなたは会話ログの圧縮係です。

以下の会話の全内容を箇条書きで要約してください。

ルール:
- 全てのトピック・やり取りを漏れなく含める。省略禁止。
- 各トピックは1-2行で簡潔に。
- ユーザーの質問・相談内容、それに対する回答・結果を両方含める。
- 具体的な固有名詞（店名、商品名、URL、金額等）は省略せず残す。
- 「重要かどうか」の判断はしない。全て記録する。
- テキスト出力のみ。ツールは使わない。
"""

    llm_messages.append({
        "role": "user",
        "content": "上記の会話の全内容を箇条書きで要約してください。省略禁止。"
    })

    model = "MiniMax-M2.5"
    if settings.MINIMAX_API_KEY:
        client = anthropic.AsyncAnthropic(
            api_key=settings.MINIMAX_API_KEY,
            base_url="https://api.minimax.io/anthropic",
        )
    elif settings.ANTHROPIC_API_KEY:
        client = anthropic.AsyncAnthropic(
            api_key=settings.ANTHROPIC_API_KEY,
        )
    else:
        logger.warning("No LLM API key available, falling back to excerpt archive")
        return

    response = await client.messages.create(
        model=model,
        max_tokens=4000,
        system=flush_system,
        messages=llm_messages,
    )

    summary = ""
    text_parts = []
    for block in response.content:
        if block.type == "text":
            text_parts.append(block.text.strip())
    if text_parts:
        summary = "\n\n".join(text_parts)

    if not summary:
        logger.warning(f"LLM summary generation failed for session {room_id}")
        return

    # 5. メッセージの実際の日付でファイルに追記
    jst = timezone(timedelta(hours=9))
    last_msg_created_at = messages[-1].get("created_at")
    if last_msg_created_at:
        msg_date = parse_datetime(last_msg_created_at).astimezone(jst)
    else:
        msg_date = datetime.now(jst)
    date_str = msg_date.strftime("%Y-%m-%d")
    time_str = msg_date.strftime("%H:%M")

    WORKSPACE_MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    filepath = WORKSPACE_MEMORY_DIR / f"{date_str}.md"

    entry = f"\n\n## {time_str} session={room_id} [delete-archive]\n\n{summary}\n"
    with filepath.open("a", encoding="utf-8") as f:
        f.write(entry)
    logger.info(f"Delete archive (LLM summary) saved to {filepath}")

    # 6. MEMORY.md（長期記憶）の更新
    await _update_long_term_memory_standalone(client, model, summary)


async def _update_long_term_memory_standalone(client, model: str, conversation_summary: str) -> None:
    """
    MEMORY.mdを自動更新する（スタンドアロン版）。
    runner.py の _update_long_term_memory と同じロジック。
    """
    # 長期記憶は memory/MEMORY.md（索引）に統合済み（2026-09-08）。Claude 自動メモリと
    # Codex 経路の両方がこの索引を読むので、索引形式と 200 行/25KB の上限を守らせる。
    memory_file = WORKSPACE_DIR / "memory" / "MEMORY.md"
    current_memory = ""
    if memory_file.exists():
        current_memory = memory_file.read_text(encoding="utf-8")

    system = """あなたは長期記憶の管理係です。

「現在の長期記憶」と「今回の会話要約」を見て、長期記憶の更新版を出力してください。

長期記憶に残すべき情報:
- ユーザーの好み・習慣（よく使うサービス、好きなブランド等）
- アカウント情報（メールアドレス、住所、ユーザー名等）
- 繰り返し参照される事実（家族構成、仕事、定期的な予定等）
- 重要な決定事項（購入したもの、契約したサービス等）
- Danの動作に関するフィードバック（こうしてほしい、これはやめて等）

ルール:
- 現在の長期記憶にある情報は保持する（消さない）
- 新しい情報があれば追加する
- 古い情報が更新された場合は最新に書き換える
- 一時的な話題（天気、一回きりの質問等）は含めない
- Markdown形式で、セクション分けして整理する
- これは「索引」ファイル。1件1行（`- [題名](ファイル名.md) — 要点` または短い1行）を守り、長文の詳細は書かない
- 全体を200行・25KB以内に保つ（超えた分は次回読み込まれない）。既存のリンク行は消さない
- テキスト出力のみ。ツールは使わない。
"""

    messages = [
        {
            "role": "user",
            "content": f"## 現在の長期記憶\n\n{current_memory}\n\n---\n\n## 今回の会話要約\n\n{conversation_summary}\n\n---\n\n上記を統合した、更新版の長期記憶をMarkdownで出力してください。",
        }
    ]

    try:
        response = await client.messages.create(
            model=model,
            max_tokens=2000,
            system=system,
            messages=messages,
        )

        text_parts = []
        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text.strip())

        if text_parts:
            updated_memory = "\n\n".join(text_parts)
            memory_file.write_text(updated_memory, encoding="utf-8")
            logger.info("MEMORY.md updated with long-term memory (delete archive)")
    except Exception as e:
        logger.warning(f"Failed to update MEMORY.md during delete archive: {e}")


def set_auth_cookies(response: Response, access_token: str, refresh_token: str, remember_me: bool = False):
    """Set HttpOnly cookies for authentication"""
    # Access token cookie (shorter lived)
    response.set_cookie(
        key=ACCESS_TOKEN_COOKIE,
        value=access_token,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        domain=settings.COOKIE_DOMAIN or None,
        max_age=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )
    
    # Refresh token cookie (longer lived)
    refresh_max_age = settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60 if remember_me else 24 * 60 * 60
    response.set_cookie(
        key=REFRESH_TOKEN_COOKIE,
        value=refresh_token,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        domain=settings.COOKIE_DOMAIN or None,
        max_age=refresh_max_age,
        path="/api/v1/chat/refresh",  # Only sent to refresh endpoint
    )


def clear_auth_cookies(response: Response):
    """Clear authentication cookies"""
    response.delete_cookie(
        key=ACCESS_TOKEN_COOKIE,
        domain=settings.COOKIE_DOMAIN or None,
    )
    response.delete_cookie(
        key=REFRESH_TOKEN_COOKIE,
        domain=settings.COOKIE_DOMAIN or None,
        path="/api/v1/chat/refresh",
    )

# Base URL for invite links (should be configured in settings)
INVITE_BASE_URL = "https://done.app/i/"


def get_chat_service() -> ChatService:
    """Get ChatService instance"""
    return ChatService()


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> TokenData:
    """Get current authenticated user from JWT token (Cookie or Bearer header)"""
    token = None
    
    # First, try to get token from cookie
    token = request.cookies.get(ACCESS_TOKEN_COOKIE)
    
    # If no cookie, try Bearer header
    if not token and credentials:
        token = credentials.credentials
    
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    
    token_data = decode_access_token(token)
    if not token_data:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    
    return token_data


async def get_optional_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> Optional[TokenData]:
    """Get current user if authenticated, None otherwise"""
    token = None
    
    # First, try to get token from cookie
    token = request.cookies.get(ACCESS_TOKEN_COOKIE)
    
    # If no cookie, try Bearer header
    if not token and credentials:
        token = credentials.credentials
    
    if not token:
        return None
    return decode_access_token(token)


# ==================== Auth Routes ====================

@router.post("/register", response_model=UserResponse)
async def register(
    request: RegisterRequest,
    service: ChatService = Depends(get_chat_service),
):
    """Register a new user"""
    try:
        user = await service.create_user(
            email=request.email,
            password=request.password,
            display_name=request.display_name,
        )
        # Link guest invites via guest tokens
        if request.guest_tokens:
            try:
                from app.services.collab_service import CollabService
                collab = CollabService()
                await collab.link_user_by_tokens(user["id"], request.guest_tokens)
            except Exception:
                pass  # Non-critical
        return UserResponse(**user)
    except Exception as e:
        if "duplicate" in str(e).lower() or "unique" in str(e).lower():
            raise HTTPException(status_code=400, detail="Email already registered")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/login", response_model=TokenResponse)
async def login(
    request: LoginRequest,
    response: Response,
    service: ChatService = Depends(get_chat_service),
):
    """Login and get JWT token"""
    user = await service.authenticate_user(request.email, request.password)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid email or password")

    # Link guest invites via guest tokens
    if request.guest_tokens:
        try:
            from app.services.collab_service import CollabService
            collab = CollabService()
            await collab.link_user_by_tokens(user["id"], request.guest_tokens)
        except Exception:
            pass  # Non-critical

    # remember_me=True: リフレッシュトークンを30日にする。False だと1日で切れ、
    # APK が毎日ログアウトする原因だった。使うたびにローテーションで30日延びる
    # ので、日常的に使っている限りログアウトしない。
    token_pair = create_token_pair(user_id=user["id"], email=user["email"], remember_me=True)
    # Cookie の寿命もトークンと同じ30日にする。省くと Cookie だけ1日で消え、ブラウザでは
    # 毎日ログイン画面に戻されていた（2026-10-24 開発室を全画面で開くたびにログイン）。
    set_auth_cookies(response, token_pair.access_token, token_pair.refresh_token, remember_me=True)
    return TokenResponse(
        access_token=token_pair.access_token,
        refresh_token=token_pair.refresh_token,
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh_token_endpoint(
    request: Request,
    response: Response,
    payload: Optional[RefreshTokenRequest] = None,
):
    """Refresh access token using refresh token from body (mobile) or cookie (web)"""
    # APK は Cookie を使えないのでボディで明示的に渡す。ボディ優先にするのは、
    # RN の fetch が過去レスポンスの Set-Cookie を勝手に保持していても
    # 古い Cookie が明示トークンを上書きしないようにするため。
    refresh_token_value = (
        (payload.refresh_token if payload else None)
        or request.cookies.get(REFRESH_TOKEN_COOKIE)
    )
    if not refresh_token_value:
        raise HTTPException(status_code=401, detail="Refresh token not found")

    token_pair = refresh_tokens(refresh_token_value)
    if not token_pair:
        clear_auth_cookies(response)
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    set_auth_cookies(response, token_pair.access_token, token_pair.refresh_token, remember_me=True)
    return TokenResponse(
        access_token=token_pair.access_token,
        refresh_token=token_pair.refresh_token,
    )


@router.get("/me", response_model=UserResponse)
async def get_me(
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Get current user profile"""
    user = await service.get_user_by_id(current_user.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return UserResponse(**user)


@router.patch("/me", response_model=UserResponse)
async def update_me(
    request: UserUpdateRequest,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Update current user profile"""
    user = await service.update_user(
        user_id=current_user.user_id,
        display_name=request.display_name,
        avatar_url=request.avatar_url,
    )
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return UserResponse(**user)


# ==================== Invite Routes ====================

@router.post("/invite", response_model=InviteResponse)
async def create_invite(
    request: InviteCreateRequest = InviteCreateRequest(),
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Create an invite link"""
    invite = await service.create_invite(
        creator_id=current_user.user_id,
        max_uses=request.max_uses,
        expires_in_hours=request.expires_in_hours,
    )
    return InviteResponse(
        id=invite["id"],
        code=invite["code"],
        invite_url=f"{INVITE_BASE_URL}{invite['code']}",
        max_uses=invite["max_uses"],
        use_count=invite["use_count"],
        expires_at=invite.get("expires_at"),
        created_at=invite["created_at"],
    )


@router.get("/invite/{code}", response_model=InviteInfoResponse)
async def get_invite(
    code: str,
    service: ChatService = Depends(get_chat_service),
):
    """Get invite information"""
    invite = await service.get_invite_by_code(code)
    if not invite:
        raise HTTPException(status_code=404, detail="Invite not found")
    
    # Check if valid
    is_valid = True
    if invite.get("expires_at"):
        expires_at = parse_datetime(invite["expires_at"])
        if datetime.now(timezone.utc).replace(tzinfo=expires_at.tzinfo) > expires_at:
            is_valid = False
    if invite["use_count"] >= invite["max_uses"]:
        is_valid = False
    
    creator = invite.get("creator", {})
    return InviteInfoResponse(
        code=invite["code"],
        creator_name=creator.get("display_name", "Unknown"),
        creator_avatar_url=creator.get("avatar_url"),
        expires_at=invite.get("expires_at"),
        is_valid=is_valid,
    )


@router.post("/invite/{code}/accept", response_model=InviteAcceptResponse)
async def accept_invite(
    code: str,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Accept an invite and become friends"""
    try:
        result = await service.accept_invite(code, current_user.user_id)
        return InviteAcceptResponse(**result)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ==================== Friends Routes ====================

@router.get("/friends", response_model=FriendsListResponse)
async def get_friends(
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Get friends list"""
    friends = await service.get_friends(current_user.user_id)
    return FriendsListResponse(friends=[FriendResponse(**f) for f in friends])


@router.delete("/friends/{friend_id}")
async def delete_friend(
    friend_id: str,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Delete a friend"""
    await service.delete_friend(current_user.user_id, friend_id)
    return {"message": "Friend deleted successfully"}


# ==================== Room Routes ====================

@router.get("/rooms", response_model=RoomsListResponse)
async def get_rooms(
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Get chat rooms"""
    rooms = await service.get_rooms(current_user.user_id)
    return RoomsListResponse(rooms=[RoomResponse(**r) for r in rooms])


@router.post("/rooms", response_model=RoomResponse)
async def create_room(
    request: RoomCreateRequest,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Create a group chat room"""
    room = await service.create_room(
        creator_id=current_user.user_id,
        name=request.name,
        member_ids=request.member_ids,
    )
    return RoomResponse(**room)


@router.get("/rooms/{room_id}", response_model=RoomResponse)
async def get_room(
    room_id: str,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Get room details"""
    room = await service.get_room(room_id, current_user.user_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    return RoomResponse(**room)


@router.patch("/rooms/{room_id}", response_model=RoomResponse)
async def update_room(
    room_id: str,
    request: RoomUpdateRequest,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Update room settings"""
    try:
        room = await service.update_room(room_id, current_user.user_id, name=request.name)
        if not room:
            raise HTTPException(status_code=404, detail="Room not found")
        return RoomResponse(**room)
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))


@router.get("/rooms/{room_id}/members", response_model=RoomMembersListResponse)
async def get_room_members(
    room_id: str,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Get room members"""
    try:
        members = await service.get_room_members(room_id, current_user.user_id)
        return RoomMembersListResponse(members=[RoomMemberResponse(**m) for m in members])
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))


@router.post("/rooms/{room_id}/members", response_model=RoomMemberResponse)
async def add_room_member(
    room_id: str,
    request: AddMemberRequest,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Add a member to the room"""
    try:
        member = await service.add_room_member(room_id, current_user.user_id, request.user_id)
        # Get full member info
        members = await service.get_room_members(room_id, current_user.user_id)
        for m in members:
            if m["user_id"] == request.user_id:
                return RoomMemberResponse(**m)
        return member
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))


# ==================== Message Routes ====================

@router.get("/rooms/{room_id}/messages/search", response_model=MessagesListResponse)
async def search_messages(
    room_id: str,
    q: str,
    limit: int = 50,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Keyword-search a room's full message history (content match, newest first)."""
    try:
        if not q or not q.strip():
            return MessagesListResponse(messages=[])
        messages = await service.search_messages(room_id, current_user.user_id, q, limit=min(limit, 100))
        return MessagesListResponse(messages=_message_responses(messages))
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        logger.warning("Temporary failure in search_messages (room=%s): %s", room_id, e)
        raise HTTPException(status_code=503, detail="Temporary backend error. Please retry.")


@router.get("/rooms/{room_id}/messages", response_model=MessagesListResponse)
async def get_messages(
    room_id: str,
    limit: int = 50,
    before: Optional[str] = None,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Get messages from a room"""
    try:
        messages = await service.get_messages(room_id, current_user.user_id, limit=limit, before=before)
        return MessagesListResponse(messages=_message_responses(messages))
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        logger.warning("Temporary failure in get_messages (room=%s): %s", room_id, e)
        raise HTTPException(status_code=503, detail="Temporary backend error. Please retry.")


@router.get("/rooms/{room_id}/messages/{message_id}/saved")
async def get_message_saved(
    room_id: str,
    message_id: str,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Was the caller's send with this id saved? {"saved": true, "message": …, "started": …} only for the caller's own
    human message in this room (chat_service.is_own_message); {"saved": false} when nothing of theirs is saved under
    that id. The screen asks this when an answer's send ended without its echo; any error here is "unknown"
    there (it never reads an error as "not saved").

    started (the start right of that send, chat_service.send_right_state): true once Dan's processing of it began;
    false when it is saved but nothing started it (the request that saved it ended first and gave the right back, or
    held it too long, or what it began failed for certain) — the screen then sends the same id again, and that request
    starts it; null when it is not settled: start says which — "taken" (a request holds the right and may still start
    it: ask again a little later) or "unknown" (this process does not know whether it started — saved before a restart
    — and will not start it: nothing to do)."""
    try:
        row = await asyncio.to_thread(service.get_own_message_sync, room_id, current_user.user_id, message_id)
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        logger.warning("Temporary failure in get_message_saved (room=%s): %s", room_id, e)
        raise HTTPException(status_code=503, detail="Temporary backend error. Please retry.")
    if not row:
        return {"saved": False}
    msgs = _message_responses([row])
    if not msgs:
        return {"saved": False}
    from app.services.chat_service import send_right_state
    state = send_right_state("start", room_id, message_id) or "unknown"
    return {"saved": True, "message": msgs[0], "started": True if state == "begun" else False if state == "returned" else None,
            "start": state}


async def _acknowledge_notices(user_id):
    from app.services import owner_summon
    try:
        await asyncio.to_thread(owner_summon.answer_owner, user_id)
    except Exception:
        logger.debug("notice acknowledgement skipped", exc_info=True)


@router.post("/rooms/{room_id}/messages", response_model=MessageResponse)
async def send_message(
    room_id: str,
    request: MessageSendRequest,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Send a message to a room"""
    try:
        message = await service.send_message(room_id, current_user.user_id, request.content, reply_to_id=request.reply_to_id)

        await _acknowledge_notices(current_user.user_id)

        # プロジェクトチャットの場合、プロジェクトのupdated_atを更新（リスト繰り上げ）
        try:
            from app.services.project_service import ProjectService
            ps = ProjectService()
            project = await ps.get_project_by_room_id(room_id)
            if project:
                await ps.update_project(project["id"], current_user.user_id, summary=project.get("summary"))
        except Exception:
            pass  # プロジェクト更新失敗はメッセージ送信に影響させない

        # Get sender info
        user = await service.get_user_by_id(current_user.user_id)
        return MessageResponse(
            id=message["id"],
            room_id=message["room_id"],
            sender_id=message["sender_id"],
            sender_name=user["display_name"] if user else "Unknown",
            sender_type=message["sender_type"],
            content=message["content"],
            created_at=message["created_at"],
        )
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))


@router.post("/rooms/{room_id}/dry-run")
async def dry_run_message(
    room_id: str,
    request: MessageSendRequest,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """
    Dry-run: 認証・ルーム存在・メンバーシップを検証するが、DBには何も書き込まない。
    事業部CLIのデバッグ用。履歴を汚さずに接続テストができる。
    """
    # ルーム存在 & メンバーシップ確認
    room = await service.get_room(room_id, current_user.user_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found or not a member")

    return {
        "status": "ok",
        "room_id": room_id,
        "content_received": request.content,
    }


@router.post("/rooms/{room_id}/read", response_model=ReadMarkResponse)
async def mark_as_read(
    room_id: str,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Mark messages as read"""
    success = await service.mark_as_read(room_id, current_user.user_id)
    return ReadMarkResponse(success=success, read_at=datetime.now(timezone.utc))


# ==================== AI Settings Routes ====================

@router.get("/rooms/{room_id}/ai", response_model=AISettingsResponse)
async def get_ai_settings(
    room_id: str,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Get AI settings for a room"""
    try:
        settings = await service.get_ai_settings(room_id, current_user.user_id)
        if not settings:
            raise HTTPException(status_code=404, detail="AI settings not found")
        return AISettingsResponse(**settings)
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))


@router.patch("/rooms/{room_id}/ai", response_model=AISettingsResponse)
async def update_ai_settings(
    room_id: str,
    request: AISettingsUpdateRequest,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Update AI settings for a room"""
    try:
        settings = await service.update_ai_settings(
            room_id,
            current_user.user_id,
            enabled=request.enabled,
            mode=request.mode,
            personality=request.personality,
            auto_reply_delay_ms=request.auto_reply_delay_ms,
        )
        if not settings:
            raise HTTPException(status_code=404, detail="AI settings not found")
        return AISettingsResponse(**settings)
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))


@router.get("/rooms/{room_id}/ai/summary", response_model=AISummaryResponse)
async def get_ai_summary(
    room_id: str,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """Get AI summary of recent conversation"""
    try:
        summary = await service.get_ai_summary(room_id, current_user.user_id)
        return AISummaryResponse(**summary)
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))


# ==================== Dan Page Routes (2E) ====================

@router.get("/dan", response_model=DanRoomResponse)
async def get_dan_room(
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """
    ダンページ（ユーザーとダンの1対1ルーム）を取得
    
    - ルームが存在しない場合は自動作成
    - 未読メッセージ数と保留中の提案数も返す
    """
    try:
        dan_room = await service.get_or_create_dan_room(current_user.user_id)
        return DanRoomResponse(**dan_room)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/dan/messages", response_model=MessagesListResponse)
async def get_dan_messages(
    limit: int = 50,
    before: Optional[str] = None,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """ダンページのメッセージを取得"""
    try:
        dan_room = await service.get_or_create_dan_room(current_user.user_id)
        messages = await service.get_messages(dan_room["id"], current_user.user_id, limit=limit, before=before)
        return MessagesListResponse(messages=_message_responses(messages))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/dan/skills")
async def list_dan_skills(current_user: TokenData = Depends(get_current_user)):
    """スラッシュコマンド候補用のスキル一覧"""
    from app.agent.v2.tools import SkillRegistry
    skills = SkillRegistry.list_all()
    return {
        "skills": [
            {"name": s.name, "display_name": s.display_name, "description": s.description}
            for s in skills
        ]
    }


@router.post("/dan/skills/reload")
async def reload_dan_skills():
    """SkillRegistry をディスクから再読込する（ダンコア再起動なしでスキル変更を反映）。

    SkillRegistry はプロセス内シングルトンで起動時に一度だけロードされるため、
    `.claude/skills/**` を追加・変更してもダンコアを再起動するまで反映されない。
    このエンドポイントは `.claude/skills/*/SKILL.md` をディスクから読み直すだけで、
    実行中のチャットセッションには一切触れない。auto_deploy.py が git pull 時に叩く。

    /sandbox/restart と同様、localhost 運用エンドポイントなので認証は不要。
    """
    from app.agent.v2.tools import SkillRegistry
    SkillRegistry.reload()
    skills = SkillRegistry.list_all()
    return {"reloaded": True, "count": len(skills), "names": [s.name for s in skills]}


async def _prepend_first_event(first_task, agen):
    """Yield an already-primed first event, then the remainder of an async generator.

    Used by the parallel-save fast path: process_message_cli's cold start is kicked
    off (its first __anext__) before the user message is saved, so the DB save
    overlaps the CLI cold start. The first event is awaited via ``first_task``;
    this wrapper splices it back in front of the rest of the stream so the
    consumer loop below stays unchanged.
    """
    try:
        first = await first_task
    except StopAsyncIteration:
        return
    yield first
    async for ev in agen:
        yield ev


# --- 早期キャンセルの完全形 --------------------------------------------------
# フロントが送信の瞬間に本物のUUIDを発行し、それがそのままDBの行IDになる
# （send_message の message_id）。よってキャンセルはいつ来てもIDで確実に削除
# できる。唯一残るのは到着順レース（キャンセル→削除が空振り→その後に保存が
# 完了して行が残る）で、これは「墓標」= 空振りした削除のIDを短時間覚えておき、
# 保存直後に照合して即取り消すことで塞ぐ。対応表・仮IDは存在しない。
_CANCEL_TOMBSTONE_TTL = 180.0
# (room_id, message_id) -> {取り消しを求めた人の user_id: armed-at epoch}。墓標が消すのは、求めた人の、その部屋の human の
# 行だけ（直接の削除と同じ決まり: chat_service.is_own_message）。ほかの人の行の id を名指ししても何も消えない。
_cancel_tombstones: dict = {}


def _tombstone_prune() -> None:
    import time as _t
    now = _t.time()
    for k in list(_cancel_tombstones):
        by_user = {u: ts for u, ts in _cancel_tombstones[k].items() if now - ts <= _CANCEL_TOMBSTONE_TTL}
        if by_user:
            _cancel_tombstones[k] = by_user
        else:
            _cancel_tombstones.pop(k, None)


def _arm_cancel_tombstone(room_id: str, message_id: str, user_id: str) -> None:
    import time as _t
    _tombstone_prune()
    _cancel_tombstones.setdefault((room_id, message_id), {})[user_id] = _t.time()


def _disarm_cancel_tombstone(room_id: str, message_id: str, user_id: str) -> bool:
    by_user = _cancel_tombstones.get((room_id, message_id))
    if not by_user or by_user.pop(user_id, None) is None:
        return False
    if not by_user:
        _cancel_tombstones.pop((room_id, message_id), None)
    return True


# 部屋で今動いている作業を、この Core で始めさせた人。停止の口がデータベースに部屋のメンバーかを聞けない時、データベースを
# 使わずに本人と確かめられるのはこれだけ: その部屋の作業が今動いていて、それを始めさせたのがこの人なら止めてよい。確かめ
# られない人はメンバー扱いにしない。記録は、送信の口（部屋のメンバーと確かめた後）がダンの新しいターンを始めた時に作り、
# その送信の口がそのターンを流し終える（または切れる）時に消す（印 token で、自分の記録だけを消す）。追い連絡・通話への
# 受け渡しは新しい作業を始めないので記録しない。記録が無い作業（裏の起き直し・観察者など、ほかの入口から始まった物、
# 通信が切れた後も続いている物）は、この確かめでは誰の物とも分からない＝止める許可に使わない。
_room_work_senders: dict = {}   # room_id -> user_id
_room_work_tokens: dict = {}    # room_id -> その記録を作った送信の口の印


def _note_room_work_sender(room_id: str, user_id: str) -> Optional[str]:
    """この部屋で、この人の送信がダンの新しいターンを始めた。消す時に使う印を返す"""
    import uuid as _uuid
    if not room_id or not user_id:
        return None
    token = _uuid.uuid4().hex
    _room_work_senders[room_id] = user_id
    _room_work_tokens[room_id] = token
    return token


def _forget_room_work_sender(room_id: Optional[str], token: Optional[str]) -> None:
    """その送信の口がターンを流し終えた: 自分の記録（印が同じ）だけを消す。後の送信が作った記録は残す"""
    if room_id and token and _room_work_tokens.get(room_id) == token:
        _room_work_tokens.pop(room_id, None)
        _room_work_senders.pop(room_id, None)


def _started_running_work(room_id: str, user_id: str) -> bool:
    """この部屋の作業が今動いていて、それをこの Core で始めさせたのがこの人か（データベースを使わない確かめ）"""
    if not room_id or not user_id or room_id not in _room_work_tokens or _room_work_senders.get(room_id) != user_id:
        return False
    from app.services.cancellation import CancellationRegistry
    try:
        from app.agent.cli_runner import is_cli_active
        if CancellationRegistry.is_active(room_id) or is_cli_active(room_id):
            return True
        from app.agent.streaming_session import streaming_enabled, get_session
        sess = get_session(room_id) if streaming_enabled() else None
        return bool(sess is not None and sess.is_turn_active())
    except Exception:
        return False


def _check_cancel_tombstone(room_id: str, message: dict | None, service) -> bool:
    """保存完了直後に、保存された行を渡して呼ぶ。その行の送り主が、保存より先にこの部屋でこの id の取り消しを求めて
    いたら（削除が空振りしていたら）行を即取り消して True。送り主・部屋・human を照合し、削除もその条件で絞る。"""
    from app.services.chat_service import is_own_message
    message_id = (message or {}).get("id")
    sender_id = (message or {}).get("sender_id")
    if not message_id or not sender_id:
        return False
    _tombstone_prune()
    if not _disarm_cancel_tombstone(room_id, message_id, sender_id):
        return False
    if not is_own_message(message, room_id, sender_id, "human"):
        return False
    try:
        (service.supabase.table("chat_messages").delete().eq("id", message_id).eq("room_id", room_id)
         .eq("sender_id", sender_id).eq("sender_type", "human").execute())
        logger.warning("early-cancelled user message deleted on save: %s", message_id[:8])
        # 一覧サムネの巻き戻し: 保存時に焼き込まれたプレビューを実際の最新で書き直す
        from app.services.chat_service import refresh_room_preview_sync
        refresh_room_preview_sync(service.supabase, room_id)
    except Exception as e:
        logger.warning("early-cancel delete failed for %s: %s", message_id, e)
    return True


@router.post("/dan/messages/stream")
async def send_dan_message_stream(
    request: MessageSendRequest,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
    http_request: Request = None,
):
    """ダンにメッセージを送信（SSEストリーミング版）- Agent v2を使用"""
    try:  # どの端末から書いたかを残す。話すダンが「今みきさんがどこで読んでいるか」に使う（場所の地図、2026-10-25）
        if http_request is not None:
            from app.agent.place_map import note_client
            note_client(request.session_id or "", http_request.headers.get("user-agent", ""))
    except Exception:
        pass
    from starlette.responses import StreamingResponse
    from app.services.progress_callback import (
        ProgressCallbackRegistry,
        set_current_request_id,
    )
    import uuid
    import asyncio
    
    # 挨拶のハードコード返答は廃止。必ずAgent v2に渡す。
    
    async def generate_stream():
        latency_start = time.perf_counter()
        latency_marks: list[tuple[str, float]] = []

        def mark_latency(label: str) -> None:
            latency_marks.append((label, time.perf_counter() - latency_start))

        def log_latency(room_id: str = "") -> None:
            if not latency_marks:
                return
            timeline = " ".join(f"{label}={elapsed:.3f}s" for label, elapsed in latency_marks)
            message = f"[DAN_LATENCY] room={room_id or '-'} {timeline}"
            logger.info(message)
            _write_latency_log(message)

        mark_latency("request_start")
        # リクエスト到着時刻。並列保存パス（DAN_PARALLEL_SEND）はユーザーメッセージの
        # insert を run 作成・CLI起動の後に行うため、DBの now() に任せると
        # 「runがメッセージより先」に時刻が逆転し、フロントの時系列表示が崩れる。
        # 到着時刻を created_at として明示し、保存順に関係なく実時刻を保つ。
        from datetime import datetime as _dt, timezone as _tz
        request_arrival_iso = _dt.now(_tz.utc).isoformat()
        # リクエストIDを生成（プログレスコールバック用）
        request_id = str(uuid.uuid4())
        progress_queue = ProgressCallbackRegistry.create_queue(request_id)
        set_current_request_id(request_id)

        # キャンセルフラグを登録
        from app.services.cancellation import CancellationRegistry
        room_id_for_cancel = None  # 後で設定
        done_sent = False  # done イベント送信済みフラグ
        result_saved = False  # AI回答DB保存済みフラグ
        _early_turn_claim = None  # (room_id, token) 準備中の印（2026-10-14 追補）。finally で外す
        _start_right = None  # この送信の「処理を始める権利」{room, key, token, begun, settled}。始めずに終わったら finally で返す
        _work_token = None   # この送信がダンの新しいターンを始めた記録の印（停止の口の本人確かめ。finally で消す）
        cli_saved_ai_message = False  # CLIスレッドがAI応答をDB保存済みか
        replan_requested = _is_replan_request(request.content)
        # スラッシュコマンド検出: /skill-name でスキルを明示起動
        skill_name, skill_remaining = _extract_skill_command(request.content)
        skill_injection = None
        if skill_name:
            from app.agent.v2.tools import SkillRegistry
            skill = SkillRegistry.get(skill_name)
            if skill:
                skill_content = skill.markdown_content or skill.raw_content or ""
                skill_injection = f"## スキル指示: {skill.display_name}\n\n以下のスキルのルールに必ず従って作業すること。\n\n{skill_content}"
        # スキル検出時はコンテンツから /skill-name を除去
        effective_content = skill_remaining if skill_injection else request.content
        run_id = None

        async def _save_project_event_safe(project_service, **kwargs):
            """Best-effort event write; avoid blocking chat execution on log writes."""
            try:
                await asyncio.wait_for(
                    project_service.save_execution_event(**kwargs),
                    timeout=5,
                )
            except Exception as event_err:
                logger.debug(
                    "Skipped execution_event write (room=%s, type=%s): %s",
                    kwargs.get("room_id"),
                    kwargs.get("event_type"),
                    event_err,
                )

        try:
            project_info = {}
            current_project_run = None
            should_supersede_existing_run = False
            _saved_model = None   # the model saved for this room (none = the default): decides the engine below
            if request.session_id:
                try:
                    from app.services.project_service import ProjectService
                    from app.services.run_service import RunService

                    preload_project_service = ProjectService()
                    proj_result = (
                        preload_project_service.supabase.table("projects")
                        .select("id, title, description, status, room_id, metadata")
                        .eq("room_id", request.session_id)
                        .execute()
                    )
                    if proj_result.data:
                        project_info = proj_result.data[0]
                        _meta = project_info.pop("metadata", None)
                        _saved_model = _meta.get("model") if isinstance(_meta, dict) else None
                        current_project_run = await RunService().get_current_run(
                            project_info["id"], chat_only=True   # work in the background is not this chat's turn: never superseded by a message
                        )
                        should_supersede_existing_run = bool(
                            current_project_run
                            and current_project_run.get("state")
                            not in {"completed", "failed", "superseded"}
                        )
                        if CancellationRegistry.is_active(request.session_id):
                            should_supersede_existing_run = True
                except Exception:
                    pass
            # 観察者はダンの回答完了後に起動する（1807行目付近）

            # Step 1: ユーザーメッセージを保存（or 既存メッセージを上書き）
            mark_latency("project_preload")
            media_content = _build_content_with_media(request.content, request.image_urls or [], request.file_urls or [])
            # 並列保存の判定: 一番多い「既存セッションへのプレーンな新規メッセージ」だけ、
            # ユーザーメッセージのDB保存(send_message ~1.27s)を CLI cold start の裏で実行する。
            # replace(上書き)/新規ルーム/常駐ストリーミングは従来どおり逐次保存する。
            # DAN_PARALLEL_SEND=0 で即座に従来挙動へ戻せる。
            import os as _os
            _parallel_send_enabled = _os.getenv("DAN_PARALLEL_SEND", "1").strip().lower() not in ("0", "false", "no", "off")
            try:
                from app.agent.streaming_session import streaming_enabled as _streaming_enabled
                _streaming_on = _streaming_enabled()
            except Exception:
                _streaming_on = False
            # Dan is one person: while the owner is on a call with Dan in this room, what they send here goes to the Dan on
            # the call (voice_calls), and no chat Dan starts beside it (owner, 2026-10-01).
            _voice_call = None
            # Card responses belong to the chat workflow which issued the card.
            from app.services.voice_calls import is_chat_answer
            if request.session_id and not is_chat_answer(request.content, request.answer_to):
                try:
                    from app.services import voice_calls
                    _voice_call = voice_calls.active(request.session_id)
                except Exception:
                    _voice_call = None
            # the owner's answer to a part of Dan's reply (chat_shapes): saved with the message as ai_context.answer_to.
            # The link must point at a part of an AI reply in this room, or the send is refused before anything is saved.
            _answer_ctx = _answer_to_context(request.answer_to)
            _parallel_save = (
                _parallel_send_enabled
                and bool(request.session_id)
                and not request.replace_message_id
                and not should_supersede_existing_run
                and not _streaming_on
                and not _voice_call
                and not _answer_ctx   # an answer may be the same send tried again: saved first, so a retry never starts a second turn
            )
            from app.services.chat_service import MessageIdTaken, member_of_room_sync, reply_target_sync

            def _refuse(text: str):
                return (f"data: {json.dumps({'type': 'error', 'session_id': request.session_id or '', 'message': text})}\n\n"
                        f"data: {json.dumps({'type': 'done', 'session_id': request.session_id or ''})}\n\n")

            # 並列保存の枝が始める前の確かめ（この ID の行がもう無いこと。下の _parallel_now）。待ち時間を増やさないよう、部屋の
            # メンバーの確かめと同時に聞いておく。答えはメンバーと分かった後でだけ使う（メンバーでなければ捨てる）
            _prior_probe = None
            if _parallel_save and _is_uuid(request.client_message_id):
                _prior_probe = asyncio.ensure_future(asyncio.to_thread(
                    _saved_send, service, request.session_id, current_user.user_id, request.client_message_id))
                _prior_probe.add_done_callback(lambda f: f.cancelled() or f.exception())
            # この部屋に書き込めるのはこの部屋のメンバーだけ。何かを読む・起こす前に確かめる（答えの照合・保存済みの確かめ・
            # 並列保存の作業開始が、メンバーでない人の問い合わせに答えたり、よその部屋の作業を起こしたりしない）
            if request.session_id and not await asyncio.to_thread(member_of_room_sync, service.supabase, request.session_id, current_user.user_id):
                logger.warning("send refused: not a member (room=%s user=%s)", str(request.session_id)[:8], current_user.user_id[:8])
                done_sent = True
                yield _refuse("この部屋には書き込めません")
                return

            # 引用先はこの部屋の発言だけ（ほかの部屋の id・消えた発言は引用しない）。保存の前に決め、保存も echo もこれに従う
            _reply_msg_data = None
            if request.reply_to_id and request.session_id:
                try:
                    _reply_msg_data = await asyncio.to_thread(reply_target_sync, service.supabase, request.session_id, request.reply_to_id)
                except Exception:
                    _reply_msg_data = None
            _reply_to_id = _reply_msg_data["id"] if _reply_msg_data else None
            if _answer_ctx:
                try:
                    await asyncio.to_thread(_check_answer_link, service, request.session_id, _answer_ctx["answer_to"])
                    # 同じ答えの送り直し（画面は保存されたか分からない時、同じ client_message_id で送り直す）。
                    # 最初の送信がもう保存されていれば、その行を返して終わる（二重に保存しない・ダンを二度起こさない）
                    _already = await asyncio.to_thread(_saved_send, service, request.session_id, current_user.user_id, request.client_message_id)
                except (_AnswerLinkRejected, MessageIdTaken) as e:
                    logger.warning("answer refused (room=%s user=%s): %s", str(request.session_id)[:8], current_user.user_id[:8], e)
                    done_sent = True
                    yield _refuse(str(e))
                    return
            # 処理を始める権利（送信 ID ごとに1回。chat_service.take_send_right "start"）。保存より前に取る（並列保存の枝では
            # 作業を始める前、どの枝でも追い越し・止め直しの判断より前）。取れた要求だけがダンの処理を始められる。行を保存した
            # のがどの要求・どの試行かでは決めない（保存は ID の一意性で1回）。取り消し後の書き換え（replace）は、前の行を
            # 書き換えて送り直す別の送信で、画面は毎回新しい ID で送る（同じ ID で繰り返さない）ので、この権利の対象にしない
            _send_key = (request.client_message_id
                         if (request.session_id and not request.replace_message_id and _is_uuid(request.client_message_id)) else None)
            _right = None
            if _send_key:
                from app.services.chat_service import take_send_right
                _right = take_send_right("start", request.session_id, _send_key)
                _start_right = {"room": request.session_id, "key": _send_key, "begun": False, "settled": False, "token": _right["token"] if _right else None}

            def _echo_only(row: dict, rid: str, name: Optional[str]) -> str:
                """The saved row's echo and done: this request starts nothing."""
                echo = _user_message_echo(row, rid, _reply_for(service, rid, row, _reply_msg_data), name)
                return (f"data: {json.dumps({'type': 'user_message', 'session_id': rid, 'message': echo})}\n\n"
                        f"data: {json.dumps({'type': 'done', 'session_id': rid})}\n\n")

            _recovered = False
            if _answer_ctx and _already is not None:
                # 同じ答えの送り直しで、行はもう保存されている（保存し直さない）。ダンの処理を始めるのは、権利を取れて、かつ
                # この Core で前にその権利を取った要求が何も始めずに返していた時だけ（保存はされたのに処理が始まらなかった送信の
                # 戻り道）。ほかの要求が持っている・始めた・この Core が知らない（再起動の前の保存など）なら、保存行を返して終わる
                if not _may_start_saved_before(_right, request.session_id, _send_key):
                    if _start_right is not None:
                        _start_right["settled"] = True   # 返さない（始めたか分からない送信を、後の要求も始めない）
                    logger.info("answer already saved (room=%s msg=%s): echo only", str(request.session_id)[:8], str(_already.get("id"))[:8])
                    _u = await service.get_user_by_id(current_user.user_id)
                    done_sent = True
                    yield _echo_only(_already, request.session_id, _u["display_name"] if _u else None)
                    return
                logger.warning("answer saved earlier but nothing started it (room=%s msg=%s): starting it now",
                               str(request.session_id)[:8], str(_already.get("id"))[:8])
                message = dict(_already)
                room_id = request.session_id
                _recovered = True
            # 並列保存の枝（保存より前にダンの処理を始める）に入るのは、処理を始める権利を取れて、かつこの ID の行がまだ無いと
            # 分かった時だけ。この Core が権利を覚えていない同じ送信の送り直し（Core の再起動・権利の失効の後）でも、前からある行を
            # 二度始めない。行がある・聞けなかった時は逐次保存の枝で保存し、前からあった行なら始めない（下の _existed）
            _parallel_now = _parallel_save and not (_send_key and _start_right["token"] is None)
            if _parallel_now and _prior_probe is not None:
                try:
                    _parallel_now = (await _prior_probe) is None
                except Exception:
                    _parallel_now = False
            try:
                if _recovered:
                    pass   # 保存済みの答えの処理を始める（上）。保存し直さない
                elif request.replace_message_id:
                    # キャンセル後の再送信: 既存メッセージの内容を上書き（INSERTしない）。本人の、この部屋の、human の行だけ。
                    room_id = request.session_id
                    try:
                        message = await asyncio.to_thread(_replace_user_message, service, request, current_user, media_content, _answer_ctx, _reply_to_id)
                    except PermissionError as e:
                        logger.warning("replace refused (message=%s user=%s): %s", str(request.replace_message_id)[:8], current_user.user_id[:8], e)
                        done_sent = True
                        yield _refuse(str(e))
                        return
                    except LookupError:
                        # 上書きの相手がもう無い（取り消しで消えた）: 新しい行として保存する
                        message = await service.send_message(room_id, current_user.user_id, media_content, sender_type="human", reply_to_id=_reply_to_id, message_id=request.client_message_id, ai_context=_answer_ctx)
                    except Exception as e:
                        logger.warning("Failed to update message %s, falling back to insert: %s", request.replace_message_id, e)
                        message = await service.send_message(room_id, current_user.user_id, media_content, sender_type="human", reply_to_id=_reply_to_id, message_id=request.client_message_id, ai_context=_answer_ctx)
                elif _parallel_now:
                    # 並列保存パス: ここでは保存せず room_id だけ確定する。実際の send_message は
                    # process_message_cli の cold start を起動した直後（裏で並走）に実行する。
                    room_id = request.session_id
                    message = None
                elif request.session_id:
                    # （並列保存の枝でも、処理を始める権利を取れなかった送信は作業を始めないので、ここで保存だけする）
                    room_id = request.session_id
                    message = await service.send_message(room_id, current_user.user_id, media_content, sender_type="human", reply_to_id=_reply_to_id,
                                                         created_at=request_arrival_iso if _parallel_save else None,
                                                         message_id=request.client_message_id, ai_context=_answer_ctx)
                    _check_cancel_tombstone(room_id, message, service)
                else:
                    message = await service.send_dan_message(current_user.user_id, media_content)
                    room_id = message["room_id"]
                    _check_cancel_tombstone(room_id, message, service)
            except MessageIdTaken as e:
                logger.warning("send refused (room=%s user=%s): %s", str(request.session_id)[:8], current_user.user_id[:8], e)
                done_sent = True
                yield _refuse(str(e))
                return
            if _send_key and _start_right["token"] is None and message is not None and message.get("_created"):
                # この要求が行を作った（この ID の行は無かった）: 同じ ID で前にあった行（もう無い）の送信が終えた権利は
                # 関係ない（send_message が忘れた）。まだ別の要求が持っている権利（同じ送信の競合）なら取れない
                from app.services.chat_service import take_send_right
                _right = take_send_right("start", request.session_id, _send_key)
                _start_right["token"] = _right["token"] if _right else None
            if _send_key and _start_right["token"] is None:
                # 同じ送信のほかの要求がダンの処理を始めた（始めようとしている）: 何も始めず、保存行を返して終わる
                logger.info("send already being processed (room=%s msg=%s): echo only", str(room_id)[:8], str(message.get("id"))[:8])
                _u = None if message.get("sender_name") else await service.get_user_by_id(current_user.user_id)
                done_sent = True
                yield _echo_only(message, room_id, message.get("sender_name") or (_u["display_name"] if _u else None))
                return
            if (_send_key and not _recovered and message is not None and message.get("_existed")
                    and not _may_start_saved_before(_right, room_id, _send_key)):
                # この要求より前に保存されていた送信（同じ送信の送り直し）で、この Core にはそれを始めずに返した要求も無い:
                # 始めたか分からないので始めない（後の要求も始めない）
                _start_right["settled"] = True
                logger.info("send saved before this request (room=%s msg=%s): echo only", str(room_id)[:8], str(message.get("id"))[:8])
                _u = None if message.get("sender_name") else await service.get_user_by_id(current_user.user_id)
                done_sent = True
                yield _echo_only(message, room_id, message.get("sender_name") or (_u["display_name"] if _u else None))
                return
            if _start_right is not None and _start_right.get("token") and message is not None:
                from app.services.chat_service import note_send_right_row_saved
                note_send_right_row_saved("start", _start_right["room"], _start_right["key"], _start_right["token"])

            def _begin_processing() -> bool:
                """The moment Dan's processing of this send starts. False if the right to start it moved to another
                request of the same send (this request then starts nothing)."""
                if _start_right is None or not _start_right.get("token"):
                    return True
                from app.services.chat_service import begin_send_right
                _start_right["begun"] = begin_send_right("start", _start_right["room"], _start_right["key"], _start_right["token"])
                if not _start_right["begun"]:
                    logger.warning("start right moved on (room=%s msg=%s): not starting", str(_start_right["room"])[:8], str(_start_right["key"])[:8])
                return _start_right["begun"]

            def _undo_begin() -> None:
                """What this request began failed for certain before it had any effect: give the right back."""
                if _start_right is None or not _start_right.get("token") or not _start_right.get("begun"):
                    return
                from app.services.chat_service import undo_begin_send_right
                undo_begin_send_right("start", _start_right["room"], _start_right["key"], _start_right["token"])
                _start_right["begun"] = False
            # 送信者名は send_message の戻り値（sender_name）を再利用する。
            # 従来はここで users を再度引いており、send_message 内の get_sender と
            # 二重の往復になっていた。上書き(replace)経路は raw 行で sender_name を
            # 持たないため、その時だけフォールバックで取得する。
            # 並列保存パス(message is None)では保存時に解決するため、ここはスキップ。
            if message is not None:
                sender_display_name = message.get("sender_name")
                if not sender_display_name:
                    _u = await service.get_user_by_id(current_user.user_id)
                    sender_display_name = _u["display_name"] if _u else "You"
                mark_latency("message_saved")
            else:
                sender_display_name = None

            # 返信先メッセージの内容（ダンのコンテキスト注入用）。引用先は保存の前に、この部屋の発言だけに決めてある
            reply_context_prefix = ""
            if _reply_msg_data:
                rm_type = "ダン" if _reply_msg_data["sender_type"] == "ai" else _reply_msg_data["sender_name"]
                reply_context_prefix = f"[返信先メッセージ（{rm_type}）: {_reply_msg_data['full_content'][:500]}]\n\n"

            # 追い連絡（DAN_STREAMING_INPUT）: すでに常駐セッションでターン実行中なら、
            # この新規メッセージは「割り込んで止める」のではなく、次のステップ境界で
            # 反映する追い連絡として扱う。→ supersede(kill) はスキップする。
            # 準備中（1通目の文脈組み立て・CLI 起動待ち。数秒）も実行中と同じに扱う（2026-10-14）。
            # 以前はその間に届いた発言が「方針変更」になって前のターンを止めていた。
            # 待たせるか・止めて始め直すかは、部屋のモデルの経路が「作業の途中で受け取れるか」で決まる
            # （app/agent/turn_flow.py。2026-10-14: ここがモデルを見ずに待たせていて、GPT の部屋では
            # 送ってから2分以内の追い連絡が誰も読まない置き場に入り、ダンに届かなかった）。
            from app.agent import turn_flow
            _route_as_followup = False
            try:
                _engine = turn_flow.engine_of(_saved_model)
                _route_as_followup = turn_flow.waits_for_running_turn(room_id, _engine)
            except Exception:
                _engine = "claude"
                _route_as_followup = False

            if (_engine == "codex" and should_supersede_existing_run and current_project_run and message and not _voice_call
                    and not request.replace_message_id and not replan_requested):
                from app.agent.chat_inbox import offer
                delivered = offer(room_id, current_project_run["id"], message["id"],
                                  reply_context_prefix + media_content, _begin_processing)
                if delivered is None:
                    done_sent = True
                    yield _echo_only(message, room_id, sender_display_name)
                    return
                if delivered:
                    done_sent = True
                    result_saved = True
                    echo = _user_message_echo(message, room_id, _reply_for(service, room_id, message, _reply_msg_data), sender_display_name)
                    for event in ({"type": "user_message", "message": echo},
                                  {"type": "followup_queued", "message_id": message["id"]},
                                  {"type": "done"}):
                        yield f"data: {json.dumps({**event, 'session_id': room_id})}\n\n"
                    return

            # 準備中の印はここで立てる（2026-10-14 追補）。process_message_cli の中で立てるのでは、
            # そこへ着くまでの文脈の組み立てに約2秒かかり、1秒後に届いた追い連絡が「方針変更」に
            # なっていた（01:01 の実測: 発言の保存 32.6s → 印 34.5s、追い連絡の判定 34.0s）。
            # 新しいターンと決めた瞬間に立て、run_turn が最初の本文を書いた時に外れる。
            # 配信が終わる時（例外・切断を含む）にも念のため外す。
            if not _route_as_followup and not _voice_call:
                try:
                    _claim = turn_flow.claim_new_turn(room_id, _engine)
                    _early_turn_claim = (room_id, _claim) if _claim is not None else None
                except Exception:
                    _early_turn_claim = None

            # 方針変更要求時は、既存の同一ルーム実行を先に止める（追い連絡経路では止めない）
            if (replan_requested or should_supersede_existing_run) and not _route_as_followup and not _voice_call:
                # 止められるターンの作業の記録は、この発言の直前に置く（止められた側が保存する時に
                # turn_flow.record_time で読む）。保存時刻のままだと発言の下に落ち、2通続けて送ったように見える。
                try:
                    _received = message.get("created_at") if message else None
                    turn_flow.stopped_by_message(
                        (current_project_run or {}).get("id"),
                        _received.isoformat() if hasattr(_received, "isoformat") else _received,
                    )
                except Exception:
                    pass
                try:
                    CancellationRegistry.cancel(room_id)
                    from app.agent.cli_runner import kill_cli_process
                    # allow_arm_pending=False は必須。ここは「今走っている残骸を
                    # 止める」内部掃除であり、「次に始まるターンを殺す予約」を
                    # 武装すると、その“次のターン”はこの送信自身のターンなので
                    # 自爆する（2026-07-24 吉川ルームで実測: 送るたびに無視される
                    # 呪われた部屋になる）。予約を武装してよいのはキャンセルAPIが
                    # 取消対象メッセージIDを受け取った場合だけ。
                    kill_cli_process(room_id, allow_arm_pending=False)
                except Exception:
                    pass

            # キャンセルフラグを登録（room_idが確定してから）
            room_id_for_cancel = room_id
            registered_cancel_event = CancellationRegistry.register(room_id)
            turn_flow.turn_started(room_id)   # 前のターンの「答えた」の印を外す（/active がまた作業中と答える）

            # ユーザーメッセージのエコー（即時保存パスのみ即送出。並列保存は cold start 起動後に送出）
            if message is not None:
                # the echo is built from the saved row (its ai_context.answer_to is what the screen trusts)
                user_message = _user_message_echo(message, room_id, _reply_for(service, room_id, message, _reply_msg_data), sender_display_name)

                # ユーザーメッセージを送信（session_id付き）
                yield f"data: {json.dumps({'type': 'user_message', 'session_id': room_id, 'message': user_message})}\n\n"
                mark_latency("user_sse_sent")

            # A reply in another room also ends attention requests, including
            # on the parallel-save path where message is not available yet.
            await _acknowledge_notices(current_user.user_id)

            if _voice_call and message is not None:
                if not _begin_processing():
                    done_sent = True
                    yield f"data: {json.dumps({'type': 'done', 'session_id': room_id})}\n\n"
                    return
                _handed = False
                try:
                    from app.services import voice_calls
                    voice_calls.deliver(room_id, _build_content_with_media(effective_content, request.image_urls or [], request.file_urls or []))
                    _handed = True
                except Exception as e:
                    logger.warning("voice call hand-off failed (room=%s): %s", room_id, e)
                    _undo_begin()   # 通話に渡らなかった（書き込む前の失敗）: 始めた権利を返す。同じ送信をもう一度送れば渡る
                if _handed:
                    logger.info("[VOICE] chat message handed to the call in room=%s msg=%s", room_id, message["id"])
                    yield f"data: {json.dumps({'type': 'voice_call_routed', 'session_id': room_id, 'message_id': message['id']})}\n\n"
                result_saved = True
                done_sent = True
                yield f"data: {json.dumps({'type': 'done', 'session_id': room_id})}\n\n"
                return

            # 追い連絡を常駐セッションへ注入し、即ackして本リクエストは終了する。
            # 本ターンの回答（次の境界以降）は、継続中の最初のSSEストリームが描画する。
            if _route_as_followup:
                if not _begin_processing():
                    done_sent = True
                    yield f"data: {json.dumps({'type': 'done', 'session_id': room_id})}\n\n"
                    return
                _where = None
                try:
                    from app.agent.streaming_session import submit_room_followup
                    followup_content = _build_content_with_media(
                        effective_content, request.image_urls or [], request.file_urls or []
                    )
                    _followup_created = message.get("created_at") if message else None
                    _where = submit_room_followup(
                        room_id,
                        followup_content,
                        # 追い連絡のサーバー受信時刻。割り込まれたターンの作業記録を
                        # この直前に置くための目印（docs/current/chat-timeline-definition.md）。
                        received_at=(_followup_created.isoformat() if hasattr(_followup_created, "isoformat") else _followup_created),
                    )
                except Exception as e:
                    logger.warning("submit_followup failed (room=%s): %s", room_id, e)
                    # submit_room_followup は待ち行列に入れる操作を最後にしている: 例外なら入っていない（ダンに届かない）。
                    # 始めた権利を返す（「保存されたか」は started: false と答え、画面が同じ送信をもう一度送れば入る）
                    _undo_begin()
                if _where is not None:
                    logger.info("[STREAMING] follow-up queued (%s) for room=%s msg=%s", _where, room_id, message["id"])
                    yield f"data: {json.dumps({'type': 'followup_queued', 'session_id': room_id, 'message_id': message['id']})}\n\n"
                else:
                    yield f"data: {json.dumps({'type': 'error', 'session_id': room_id, 'message': '追い連絡の注入に失敗しました'})}\n\n"
                result_saved = True
                done_sent = True
                yield f"data: {json.dumps({'type': 'done', 'session_id': room_id})}\n\n"
                return

            # Update project's updated_at on user message
            try:
                from datetime import datetime, timezone
                project_service.supabase.table("projects").update({
                    "updated_at": datetime.now(timezone.utc).isoformat()
                }).eq("id", project_info["id"]).execute()
            except Exception:
                pass

            # Step 1.5（廃止）: ここで毎ターン get_messages（直近11件＋返信先取得で
            # 約0.28sの往復）を実行していたが、conversation_history はどこからも
            # 参照されない死にコードだった。CLI は --resume と DB reseed で文脈を
            # 持つため不要。往復を削除して TTFT を短縮する。
            mark_latency("history_loaded")
            
            # ========================================
            # CLI Runner でメッセージ処理
            # （全チャットがプロジェクトなので分岐不要。インデント維持のためif True）
            # ========================================
            if True:
                from app.agent.cli_runner import process_message_cli
                from app.api.project_routes import _format_tool_label
                from app.services.project_service import ProjectService
                from app.services.run_service import RunService

                project_service = ProjectService()
                run_service = RunService()
                final_text = ""
                reasoning_steps = []   # 短いラベル（プロセスモニター表示用）
                reasoning_full = []    # 全文（DB保存用、フロントで展開表示）
                step_counter = 0
                written_file_paths = []  # CLIが書き出したファイルパスを収集
                run_state = None
                if current_project_run is None and should_supersede_existing_run:
                    try:
                        current_project_run = await run_service.get_current_run(project_info["id"], chat_only=True)
                    except Exception:
                        current_project_run = None
                try:
                    run_metadata = {}
                    if should_supersede_existing_run and current_project_run:
                        run_metadata["started_by"] = "follow_up"
                        run_metadata["superseded_run_id"] = current_project_run["id"]
                        if current_project_run.get("active_proposal_id"):
                            run_metadata["superseded_proposal_id"] = current_project_run["active_proposal_id"]
                    if replan_requested:
                        run_metadata["direction_changed"] = True
                    run = await run_service.create_run(
                        project_id=project_info["id"],
                        room_id=room_id,
                        # The UI-generated message ID is durable even when the
                        # request is cancelled before its DB write completes.
                        # It is the canonical cancellation/restoration target.
                        origin_message_id=(message or {}).get("id") or request.client_message_id,
                        parent_run_id=current_project_run["id"] if current_project_run else None,
                        metadata=run_metadata or None,
                    )
                    run_id = run["id"]
                    CancellationRegistry.bind_run(room_id, registered_cancel_event, run_id)
                    if should_supersede_existing_run and current_project_run:
                        await run_service.supersede_run(current_project_run["id"], run_id)
                        active_proposal_id = current_project_run.get("active_proposal_id")
                        if active_proposal_id:
                            await project_service.supersede_proposal(
                                active_proposal_id,
                                project_info["id"],
                            )
                            await project_service.update_project(
                                project_info["id"],
                                current_user.user_id,
                                status="planning",
                            )
                        await _save_project_event_safe(
                            project_service,
                            project_id=project_info["id"],
                            room_id=room_id,
                            run_id=run_id,
                            event_type="phase",
                            content="previous run superseded by user follow-up",
                        )
                except Exception as run_error:
                    logger.warning(
                        "Failed to create agent run (project=%s, room=%s): %s",
                        project_info.get("id"),
                        room_id,
                        run_error,
                    )
                mark_latency("run_created")

                # 方針変更要求が来たら、現在ステータスに関係なく planning へ戻して再計画
                if replan_requested and project_info.get("status") != "planning":
                    try:
                        updated = await project_service.update_project(
                            project_info["id"],
                            current_user.user_id,
                            status="planning",
                        )
                        if updated:
                            project_info["status"] = updated.get("status", "planning")
                        else:
                            project_info["status"] = "planning"
                        await _save_project_event_safe(project_service,
                            project_id=project_info["id"],
                            room_id=room_id,
                            run_id=run_id,
                            event_type="phase",
                            content="user requested direction change; switched to planning",
                        )
                        yield f"data: {json.dumps({'type': 'process', 'session_id': room_id, 'step': {'id': 'replan-switch', 'label': '方針変更を受け、再計画モードに切り替えました', 'status': 'running'}})}\n\n"
                    except Exception as e:
                        logger.warning(
                            "Failed to switch project to planning for replan "
                            "(project=%s, room=%s): %s",
                            project_info.get("id"),
                            room_id,
                            e,
                        )

                # planning ステータスの場合、origin_room_id から依頼文を取得
                user_messages_for_cli = ""
                if project_info.get("status") == "planning":
                    # 方針変更時は、直近のユーザー依頼を優先して計画に使う
                    if replan_requested and request.content.strip():
                        user_messages_for_cli = request.content
                    try:
                        if not user_messages_for_cli:
                            origin_room_id = project_info.get("origin_room_id", "")
                            if not origin_room_id:
                                # プロジェクトテーブルから origin_room_id を取得
                                proj_full = (
                                    project_service.supabase.table("projects")
                                    .select("origin_room_id")
                                    .eq("id", project_info["id"])
                                    .execute()
                                )
                                if proj_full.data:
                                    origin_room_id = proj_full.data[0].get("origin_room_id", "")
                            if origin_room_id:
                                user_messages_for_cli = _fetch_latest_user_message_from_room(
                                    service, origin_room_id
                                )
                    except Exception:
                        pass

                cli_content = _build_content_with_media(effective_content, request.image_urls or [], request.file_urls or [])
                if reply_context_prefix:
                    cli_content = reply_context_prefix + cli_content
                # 音声モードの未読会話を記憶へ合流（部屋=共有記憶の双方向化）
                voice_digest = _fetch_unseen_voice_digest(room_id)
                if voice_digest:
                    cli_content = voice_digest + cli_content
                # 送信案カード（compose_message）の編集/送信/破棄をダンの記憶へ合流
                try:
                    from app.services.outbound_message_service import OutboundMessageService
                    outbound_digest = await asyncio.to_thread(OutboundMessageService().digest_for_turn, room_id)
                    if outbound_digest:
                        cli_content = outbound_digest + cli_content
                except Exception:
                    logger.warning("outbound digest failed room=%s", room_id, exc_info=True)
                mark_latency("content_enriched")

                _save_media_artifacts_in_background(
                    image_urls=request.image_urls or [],
                    file_urls=request.file_urls or [],
                    message_content=effective_content,
                    room_id=room_id,
                )

                _cli_agen = process_message_cli(
                    room_id=room_id,
                    user_id=current_user.user_id,
                    content=cli_content,
                    project_title=project_info.get("title", ""),
                    project_description=project_info.get("description", ""),
                    project_status=project_info.get("status", "in_progress"),
                    user_messages=user_messages_for_cli,
                    project_id=project_info.get("id"),
                    run_id=run_id,
                    skill_injection=skill_injection,
                    timeline_refs=_auto_timeline_refs(room_id, request.timeline_refs),
                    answer_shapes=True,   # the reply is drawn by this room's chat screen (web; the APK shows parts as text)
                )
                if not _begin_processing():
                    if run_id:
                        try:
                            await run_service.update_run(run_id, state="superseded")
                        except Exception:
                            pass
                    done_sent = True
                    yield f"data: {json.dumps({'type': 'done', 'session_id': room_id})}\n\n"
                    return
                # この人の送信がこの部屋でダンの新しいターンを始めた（停止の口が DB に聞けない時の本人の確かめ。
                # この送信の口がターンを流し終える時に finally で消す）
                _work_token = _note_room_work_sender(room_id, current_user.user_id)
                if message is None:
                    # 並列保存パス: 先に cold start を起動し（最初の __anext__ でCLIスレッド開始）、
                    # その裏で send_message(~1.27s) を実行して TTFT を短縮する。
                    _gen_first = asyncio.ensure_future(_cli_agen.__anext__())
                    await asyncio.sleep(0)  # CLIスレッド(cold start)を先に走らせてから保存する
                    try:
                        message = await service.send_message(
                            room_id, current_user.user_id, media_content,
                            sender_type="human", reply_to_id=_reply_to_id,
                            created_at=request_arrival_iso,
                            message_id=request.client_message_id,
                            ai_context=_answer_ctx,
                        )
                        _check_cancel_tombstone(room_id, message, service)
                        if _start_right is not None and _start_right.get("token"):
                            from app.services.chat_service import note_send_right_row_saved
                            note_send_right_row_saved("start", _start_right["room"], _start_right["key"], _start_right["token"])
                    except Exception:
                        _gen_first.cancel()
                        try:
                            from app.agent.cli_runner import kill_cli_process
                            kill_cli_process(room_id)
                        except Exception:
                            pass
                        raise
                    sender_display_name = message.get("sender_name") or "You"
                    mark_latency("message_saved")
                    # ユーザーメッセージのエコー（最初のAIイベントより前に送出。保存した行から作る）
                    user_message = _user_message_echo(message, room_id, _reply_for(service, room_id, message, _reply_msg_data), sender_display_name)
                    yield f"data: {json.dumps({'type': 'user_message', 'session_id': room_id, 'message': user_message})}\n\n"
                    mark_latency("user_sse_sent")
                    _cli_iter = _prepend_first_event(_gen_first, _cli_agen)
                else:
                    _cli_iter = _cli_agen

                first_cli_event_logged = False
                async for event in _cli_iter:
                    if not first_cli_event_logged:
                        mark_latency(f"first_cli_event:{event.get('type', 'unknown')}")
                        log_latency(room_id)
                        first_cli_event_logged = True
                    if event["type"] == "keepalive":
                        # SSEコメント: クライアントのEventSourceパーサーは無視するが接続は維持される
                        yield ": keepalive\n\n"
                        continue

                    if event["type"] == "cancelled":
                        # Escパリティ: キャンセルされたターンはチャットに何も残さない。
                        # 「（中断されました）」のAIメッセージ保存はゴミ吹き出しの
                        # もう一つの発生源だった（2026-07-24 実測）。UI状態の後始末
                        # （done イベント・run pause・SSE通知）だけ行う。
                        await _save_project_event_safe(project_service,
                            project_id=project_info["id"], room_id=room_id,
                            run_id=run_id,
                            event_type="done", content="cancelled",
                        )
                        if run_id:
                            await run_service.update_run(run_id, state="paused")
                        run_state = "paused"
                        yield f"data: {json.dumps({'type': 'cancelled', 'session_id': room_id})}\n\n"
                        done_sent = True
                        result_saved = True
                        break

                    elif event["type"] == "reasoning":
                        text = event.get("text", "")
                        label = text
                        reasoning_steps.append(label)
                        if text.strip():
                            reasoning_full.append(text)
                        yield f"data: {json.dumps({'type': 'process', 'session_id': room_id, 'step': {'id': f'cli-{step_counter}', 'label': label, 'status': 'running'}})}\n\n"
                        step_counter += 1
                        # DB保存はCLIスレッドが実行済み（DB-first）

                    elif event["type"] == "tool_use":
                        tool_label = _format_tool_label(event.get("name", ""), event.get("input", {}))
                        reasoning_steps.append(f"🔧 {tool_label}")
                        yield f"data: {json.dumps({'type': 'process', 'session_id': room_id, 'step': {'id': f'cli-{step_counter}', 'label': f'🔧 {tool_label}', 'status': 'running'}})}\n\n"
                        step_counter += 1
                        # DB保存はCLIスレッドが実行済み（DB-first）

                        # ファイル書き出しを追跡（CLI完了後のartifact保存用）
                        tool_name = event.get("name", "")
                        tool_input = event.get("input", {})
                        from app.services.chat_artifact_registration import (
                            add_written_path,
                            written_path_from_tool,
                        )
                        add_written_path(
                            written_file_paths,
                            written_path_from_tool(tool_name, tool_input),
                        )

                    elif event["type"] == "text":
                        # textイベントは暫定的に記録（最終回答はresultイベントで確定する）
                        final_text = event["text"]
                        text_preview = event["text"].strip()
                        from app.agent.reply_text import is_silent_reply as _silent
                        if text_preview and len(text_preview) > 10 and not _silent(text_preview):
                            # Use full text preview without truncation.
                            label = text_preview
                            reasoning_steps.append(label)
                            reasoning_full.append(text_preview)
                            yield f"data: {json.dumps({'type': 'process', 'session_id': room_id, 'step': {'id': f'cli-{step_counter}', 'label': label, 'status': 'running'}})}\n\n"
                            step_counter += 1

                    elif event["type"] == "result":
                        result_text = event.get("text", "")
                        cli_saved_ai_message = event.get("cli_saved", False)
                        # 追い連絡で中断されたターン（後続ターンが続く=継続中）。この場合は
                        # done を送らず run も完了扱いにしない → フロントのライブ表示が
                        # ターン境界で一瞬畳まれて再表示される「チラつき」(#1)を防ぐ。
                        # 最後のターンの result（continuation=False）でだけ done を送る。
                        is_continuation = bool(event.get("continuation", False))
                        if run_id and event.get("session_id"):
                            await run_service.attach_claude_session(run_id, event["session_id"])
                        run_state = "failed" if event.get("is_error") else "completed"
                        if result_text:
                            final_text = result_text
                        elif event.get("is_error"):
                            final_text = result_text

                        # resultイベント到着時に即座にai_message+doneを送信
                        # （ループ終了を待つとCLIプロセスの後処理分だけ遅延する）
                        # 追い連絡の割り込みで畳んだ中間ターンが無言だった場合は失敗では
                        # ないので、代替テンプレ文言を入れない（空本文のまま流す。
                        # cli_runner 側も同条件でテンプレを入れずに保存している）。
                        # 割り込み終了の result は is_error=True が付くことがある（実測）ため
                        # is_error では弾かない。continuation＋本文空＝無言の中間ターン。
                        empty_continuation = is_continuation and not result_text
                        # 「伝えることは無い」の印だけの返事は、画面にも出さず保存もしない（app/agent/reply_text.py）
                        from app.agent.reply_text import is_silent_reply
                        silent_reply = is_silent_reply(result_text)
                        ai_response_content = "" if empty_continuation else (final_text or "応答を生成できませんでした。もう一度お試しください。")
                        if silent_reply:
                            pass
                        elif cli_saved_ai_message:
                            # 保存した行と同じ文にする（送信案の印は外れ、カードの行が別に届く）
                            from app.services.message_media import split_draft_cards
                            ai_response_content = split_draft_cards(ai_response_content)[0] or ai_response_content
                            ai_context = {"turn_id": event.get("turn_id")} if event.get("turn_id") else None
                            # DB保存済み行の実IDをそのまま返す。合成ID(cli-saved-*)だと
                            # ポーリングで取得したDB行とキャッシュ上で別メッセージ扱いに
                            # なり、同じ回答が二重表示される（refreshするまで残る）。
                            ai_message = {
                                "id": event.get("saved_message_id") or f"cli-saved-{event.get('turn_id') or 'latest'}",
                                "room_id": room_id,
                                "sender_id": None,
                                "sender_name": "ダン",
                                "sender_type": "ai",
                                "content": ai_response_content,
                                # ストリーミング経路はターン開始時刻を返す（DB行と一致させ、
                                # 追い連絡で割り込まれたターンが時系列で正しく並ぶように）。
                                "created_at": event.get("created_at") or datetime.now(timezone.utc).isoformat(),
                            }
                            if ai_context:
                                ai_message["ai_context"] = ai_context
                            yield f"data: {json.dumps({'type': 'ai_message', 'session_id': room_id, 'message': ai_message})}\n\n"
                        elif empty_continuation:
                            # 空の中間ターンは cli_runner 側で保存自体をスキップ済み。
                            # ここでフォールバック保存するとテンプレ文言が復活するので何もしない。
                            pass
                        else:
                            ai_message_data = await service.send_dan_ai_message(
                                current_user.user_id, ai_response_content, reasoning_steps,
                                room_id=room_id, reasoning_full=reasoning_full,
                            )
                            if ai_message_data:
                                ai_message = {
                                    "id": ai_message_data["id"],
                                    "room_id": ai_message_data["room_id"],
                                    "sender_id": ai_message_data.get("sender_id"),
                                    "sender_name": "ダン",
                                    "sender_type": "ai",
                                    "content": ai_message_data["content"],
                                    "created_at": ai_message_data["created_at"].isoformat() if hasattr(ai_message_data["created_at"], 'isoformat') else str(ai_message_data["created_at"]),
                                }
                                yield f"data: {json.dumps({'type': 'ai_message', 'session_id': room_id, 'message': ai_message})}\n\n"
                        if is_continuation:
                            # 後続ターンあり。done を送らずライブ表示を維持。run も running のまま。
                            result_saved = True  # この中間ターンの回答は保存済み（DB-first）
                        else:
                            if run_id and run_state:
                                await run_service.update_run(run_id, state=run_state)
                            result_saved = True
                            yield f"data: {json.dumps({'type': 'done', 'session_id': room_id})}\n\n"
                            done_sent = True

                        # Update project's updated_at to bubble it up in sidebar
                        try:
                            from datetime import datetime, timezone
                            project_service.supabase.table("projects").update({
                                "updated_at": datetime.now(timezone.utc).isoformat()
                            }).eq("id", project_info["id"]).execute()
                        except Exception:
                            pass

                    elif event["type"] == "error":
                        # The run's state is written by the runner that owns the turn when the turn ends (a turn whose
                        # work vanished is closed by run_reconciler). Writing 'failed' here closed live turns (2026-09-28).
                        run_state = "failed"
                        yield f"data: {json.dumps({'type': 'error', 'session_id': room_id, 'message': event['message']})}\n\n"
                        # DB保存はCLIスレッドが実行済み（DB-first）

                # ダンの回答完了 → 観察者を即座にバックグラウンド起動
                if result_saved and run_state != "paused":
                    await _notify_dan_completion(
                        room_id,
                        current_user.user_id,
                        project_info.get("id"),
                        final_text,
                    )
                    _trigger_observer(room_id, current_user.user_id)

                    # ダンが書き出したビジュアル成果物を検知 → Gemini抽出 → 永続保存
                    try:
                        await _register_written_chat_artifacts(
                            written_file_paths,
                            room_id,
                            project_info.get("id"),
                            current_user.user_id,
                            final_text,
                        )
                        if written_file_paths:
                            await _save_written_artifacts(written_file_paths, room_id)
                    except Exception as e:
                        logger.warning("Post-CLI artifact extraction failed (non-blocking): %s", e)

            # NOTE: 全チャットは統一済み。非プロジェクト分岐は削除済み (2026-03-06)
        except Exception as e:
            import logging
            import traceback
            logging.error(f"Failed to stream dan message: {e}\n{traceback.format_exc()}")
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
        finally:
            # この送信が始めたターンの「始めさせた人」の記録を消す（このターンを流すのはここまで。後の送信の記録は残る）
            _forget_room_work_sender(room_id_for_cancel, _work_token)
            # 処理を始める権利を取ったのに何も始めずに終わった（切断・例外・取り消し）: 返す。同じ送信 ID の次の要求
            # （画面の送り直し）が始められる＝「保存されたのに処理が始まらない」まま止まらないための戻り道。
            # 前からあった行で始めないと決めた（settled）権利は返さない
            if (_start_right is not None and _start_right.get("token")
                    and not _start_right.get("begun") and not _start_right.get("settled")):
                try:
                    from app.services.chat_service import give_back_send_right
                    give_back_send_right("start", _start_right["room"], _start_right["key"], _start_right["token"])
                except Exception:
                    pass
            # 準備中の印の取り残し防止（run_turn が外しているのが普通。二度外しても壊れない）
            if _early_turn_claim is not None:
                try:
                    from app.agent.streaming_session import release_turn_claim as _release_claim_early
                    _release_claim_early(_early_turn_claim[0], _early_turn_claim[1])
                except Exception:
                    pass

            # CLI Runner 方式ではプロセスは別スレッドで完結しており、
            # SSE切断時には async for ループが自然に終了して result_saved が
            # 正常パスで設定される。ここでは UI の確実な停止だけ保証する。
            if not result_saved and room_id_for_cancel:
                # SSE切断等で正常パスを通れなかった場合のログ
                logger.info(
                    "[SSE-DISCONNECT] Stream ended without saving result (room=%s)",
                    room_id_for_cancel,
                )

            # クリーンアップは「終わり」の合図より先に済ませる（2026-10-14）。返事の通信が途中で切れると、
            # サーバーはこの関数を合図の yield で止めたまま二度と戻さない（中断は待ちのたびに起き直す）。
            # 合図を先に置いていたため、この部屋は作業が終わっても「作業中」と答え続け、画面の停止ボタンも残った。
            ProgressCallbackRegistry.unregister(request_id)
            set_current_request_id(None)
            # キャンセルフラグを解除（CLIがまだ動いていたらスキップ → cli_runner.pyのfinally任せ）
            if room_id_for_cancel:
                from app.agent.cli_runner import is_cli_active
                if not is_cli_active(room_id_for_cancel):
                    CancellationRegistry.unregister(room_id_for_cancel)
            # done 未送信の場合のみ送信（フロントエンドのスピナー停止保証）。必ず最後に置く。
            if not done_sent:
                try:
                    yield f"data: {json.dumps({'type': 'done', 'session_id': room_id_for_cancel or ''})}\n\n"
                except Exception:
                    pass
    
    return StreamingResponse(
        generate_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )


@router.post("/dan/read", response_model=ReadMarkResponse)
async def mark_dan_as_read(
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """ダンページを既読にする"""
    try:
        dan_room = await service.get_or_create_dan_room(current_user.user_id)
        success = await service.mark_as_read(dan_room["id"], current_user.user_id)
        return ReadMarkResponse(success=success, read_at=datetime.now(timezone.utc))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== Session Routes ====================

@router.get("/dan/sessions", response_model=SessionsListResponse)
async def get_dan_sessions(
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """
    ダンのセッション一覧を取得
    
    - 全てのセッション（チャット履歴）を返す
    - 現在アクティブなセッションIDも含む
    """
    try:
        result = await service.get_dan_sessions(current_user.user_id)
        # heartbeatセッションを除外
        sessions = [
            s for s in result["sessions"]
            if not s["id"].startswith("heartbeat-")
        ]
        return SessionsListResponse(
            sessions=[SessionResponse(**s) for s in sessions],
            current_session_id=result["current_session_id"],
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/dan/sessions/active-list")
async def list_active_sessions(
    current_user: TokenData = Depends(get_current_user),
):
    """
    全アクティブセッション一覧（ドレインパターン用）

    self-devスキルがデプロイ前に他セッションの実行状態を確認するために使用。
    """
    from app.agent.cli_runner import _active_processes, _process_lock
    with _process_lock:
        active_ids = list(_active_processes.keys())
    return {"active_session_ids": active_ids}


@router.post("/dan/sessions", response_model=SessionCreateResponse)
async def create_dan_session(
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """
    新しいダンセッションを作成
    
    - 新規セッションを作成し、アクティブに設定
    - 既存のセッションは保持される
    """
    try:
        session = await service.create_dan_session(current_user.user_id)
        return SessionCreateResponse(**session)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/dan/sessions/{session_id}/activate", response_model=SessionActivateResponse)
async def activate_dan_session(
    session_id: str,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """
    セッションをアクティブにする（切り替え）
    
    - 指定したセッションをアクティブに設定
    - 次回の /dan/messages はこのセッションのメッセージを返す
    """
    try:
        result = await service.activate_dan_session(current_user.user_id, session_id)
        return SessionActivateResponse(**result)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== Optimized Session Switch Route ====================

class SessionSwitchResponse(SessionActivateResponse):
    """セッション切り替えレスポンス（メッセージ含む）"""
    room: Optional[DanRoomResponse] = None
    messages: Optional[MessagesListResponse] = None


@router.post("/dan/sessions/{session_id}/switch")
async def switch_dan_session(
    session_id: str,
    limit: int = 50,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """
    セッションを切り替え、ルーム情報とメッセージを一度に取得（最適化版）
    
    - セッションをアクティブに設定
    - ルーム情報を取得
    - メッセージを取得
    - 1回のAPIコールで全データを返す
    """
    try:
        # セッションをアクティブ化
        result = await service.activate_dan_session(current_user.user_id, session_id)
        
        # ルーム情報を取得
        dan_room = await service.get_or_create_dan_room(current_user.user_id)
        
        # メッセージを取得
        messages = await service.get_messages(dan_room["id"], current_user.user_id, limit=limit)
        
        return {
            "success": result["success"],
            "session_id": result["session_id"],
            "room": dan_room,
            "messages": {"messages": _message_responses(messages)},
        }
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/dan/sessions/{session_id}", response_model=SessionResponse)
async def update_dan_session(
    session_id: str,
    request: SessionUpdateRequest,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """セッションのタイトルを更新"""
    try:
        result = await service.update_dan_session_title(
            current_user.user_id, 
            session_id, 
            request.title
        )
        # 完全なセッション情報を返すために再取得
        sessions = await service.get_dan_sessions(current_user.user_id)
        for s in sessions["sessions"]:
            if s["id"] == session_id:
                return SessionResponse(**s)
        return SessionResponse(
            id=result["id"],
            title=result["title"],
            message_count=0,
            created_at=datetime.now(timezone.utc),
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class SessionModelRequest(BaseModel):
    model: str


async def _session_model_payload(session_id: str, project: Optional[dict]) -> dict:
    from app.agent import cli_runner as _cr
    meta = (project or {}).get("metadata") or {}
    selected = (meta.get("model") or "").strip().lower() if isinstance(meta, dict) else ""
    # a choice saved on an older version of a GPT tier now runs on (and is shown as) the newest one
    selected = _cr._model_catalog.current(selected) if selected else ""
    effective, backend = await asyncio.to_thread(_cr.resolve_room_backend, session_id)
    from app.agent import provider_failover
    preferred = effective
    effective = provider_failover.preferred(preferred)
    backend = _cr._codex.backend_for_model(effective)
    return {
        "session_id": session_id,
        "selected_model": selected or None,
        "effective_model": effective,
        "backend": backend,
        "fallback_reason": "usage_limit" if effective != preferred else None,
        "can_switch": bool(project),
        "options": _cr._model_catalog.options(),
    }


async def _project_for_session(session_id: str, user_id: str) -> Optional[dict]:
    from app.services.project_service import ProjectService
    project = await ProjectService().get_project_by_room_id(session_id)
    if project and project.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Session not found")
    return project


@router.get("/dan/sessions/{session_id}/model")
async def get_dan_session_model(
    session_id: str,
    current_user: TokenData = Depends(get_current_user),
):
    """この部屋の次ターンが動くモデル/バックエンド（Claude CLI / Codex CLI）を返す。"""
    project = await _project_for_session(session_id, current_user.user_id)
    return await _session_model_payload(session_id, project)


@router.patch("/dan/sessions/{session_id}/model")
async def set_dan_session_model(
    session_id: str,
    request: SessionModelRequest,
    current_user: TokenData = Depends(get_current_user),
):
    """部屋のモデルを切り替える（会話途中でも可）。

    バックエンドが変わる場合、保存済みの CLI セッションは次ターンの冒頭で捨てられ、
    DB（chat_messages / execution_events / 部屋の状態）から reseed される。人格・
    記憶・道具は CLI の外にあるので引き継がれる。ターン実行中は 409 で拒否する。
    """
    from app.agent import cli_runner as _cr
    from app.agent.codex_runner import backend_for_model

    model = (request.model or "").strip().lower()
    if model not in _cr._ALLOWED_CLI_MODELS:
        raise HTTPException(status_code=400, detail=f"未対応のモデルです: {model}")
    project = await _project_for_session(session_id, current_user.user_id)
    if not project:
        raise HTTPException(status_code=404, detail="この部屋にはプロジェクト情報が無いためモデルを保存できません")

    # 実行中ターンがある間は切り替えない（途中で backend が変わると転写が食い違う）
    turn_active = _cr.is_cli_active(session_id)
    try:
        from app.agent.streaming_session import get_session as _get_ss
        _ss = _get_ss(session_id)
        if _ss is not None and _ss.is_alive() and _ss.is_turn_active():
            turn_active = True
    except Exception:
        pass
    if turn_active:
        raise HTTPException(status_code=409, detail="ダンが作業中です。完了してから切り替えてください")

    current_model, current_backend = await asyncio.to_thread(_cr.resolve_room_backend, session_id)
    new_backend = backend_for_model(model)

    meta = project.get("metadata") if isinstance(project.get("metadata"), dict) else {}
    merged = {**meta, "model": model}
    from app.services.project_service import ProjectService
    ps = ProjectService()
    await asyncio.to_thread(
        lambda: ps.supabase.table("projects").update({"metadata": merged}).eq("id", project["id"]).execute()
    )
    _cr.invalidate_room_model_cache(session_id)

    if current_model != model and current_backend == "claude":
        # Claude同士でも起動時の --model は変わらないため、常駐プロセスを畳む。
        # 保存済み会話は残し、次ターンに選択したモデルで再開する。
        try:
            from app.agent.streaming_session import get_session as _get_ss
            _ss = _get_ss(session_id)
            if _ss is not None and _ss.is_alive():
                await asyncio.to_thread(_ss.stop)
        except Exception:
            logger.exception("Failed to stop previous model for room %s", session_id[:8])
    logger.info(
        "[MODEL] room=%s model=%s backend %s → %s", session_id[:8], model, current_backend, new_backend
    )
    project["metadata"] = merged
    return await _session_model_payload(session_id, project)


@router.delete("/dan/sessions/{session_id}")
async def delete_dan_session(
    session_id: str,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """
    セッションを削除

    - アクティブなセッションを削除した場合、別のセッションに自動切り替え
    - 関連するメッセージも全て削除される
    - 実行中の処理とブラウザ操作もキャンセルされる
    - アーカイブ（LLM要約）はバックグラウンドで実行
    """
    import asyncio

    try:
        # キャンセル処理: 実行中のタスクとブラウザ操作を停止
        from app.services.cancellation import CancellationRegistry
        from app.tools.browser import abort_executor_session

        CancellationRegistry.cancel(session_id)
        abort_executor_session()

        # メッセージをDBから先に取得（高速）してからバックグラウンドでLLM要約
        messages_for_archive = await _collect_messages_for_archive(
            service=service,
            user_id=current_user.user_id,
            room_id=session_id,
        )

        # 即座に削除を実行
        result = await service.delete_dan_session(current_user.user_id, session_id)

        # LLM要約をバックグラウンドで実行（削除完了後）
        if messages_for_archive:
            asyncio.create_task(
                _run_archive_in_background(session_id, messages_for_archive)
            )

        return {
            "message": "Session deleted successfully",
            "new_active_session_id": result.get("new_active_session_id"),
        }
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==================== Cancel Route ====================

@router.get("/dan/sessions/{session_id}/execution-events")
async def get_session_execution_events(
    session_id: str,
    limit: int = 100,
    since_seq: Optional[int] = None,
    current_only: bool = False,
    current_user: TokenData = Depends(get_current_user),
):
    """
    セッション（room_id）の実行イベントを取得。

    since_seq を指定すると、そのseq番号より後のイベントのみ返す。
    current_only=True で最後のdoneイベント以降のみ返す（現在の実行分のみ）。
    フロントエンドのポーリング復帰時に差分取得に使う。
    """
    from app.services.project_service import ProjectService
    service = ProjectService()
    events = await service.get_execution_events_by_room(
        room_id=session_id,
        limit=limit,
        since_seq=since_seq,
        current_only=current_only,
    )
    return events


@router.get("/dan/sessions/{session_id}/active")
async def get_active_session_status(
    session_id: str,
    current_user: TokenData = Depends(get_current_user),
):
    """
    セッションがバックエンドで実行中かどうかを返す。

    フロントエンドがページ読み込み時やタブ復帰時に呼び出し、
    実行中ならポーリングモードに切り替える。
    """
    return await _active_session_status(session_id)


class RoomsPulseIn(BaseModel):
    room_ids: list[str]
    limit: int = 3
    jobs: bool = True


@router.post("/rooms/pulse")
async def rooms_pulse(body: RoomsPulseIn, current_user: TokenData = Depends(get_current_user),
                      service: ChatService = Depends(get_chat_service)):
    """Many rooms at once: whether Dan works there (/active), the newest messages, and the room's parallel jobs.

    The dev-lead board shows a mark per conversation and asked 26 rooms x 3 addresses one by one when it opened
    (11-21 本人「開発室のページをリフレッシュした時の読み込みが遅すぎる」). A room the caller cannot read comes back
    with "error" and no data, the same as its own address would refuse it."""
    from app.services import parallel_job_runner as runner

    ids = list(dict.fromkeys(r for r in body.room_ids if r))[:60]
    limit = max(1, min(body.limit, 40))
    gate = asyncio.Semaphore(8)

    async def active(room_id: str):
        try:
            return await _active_session_status(room_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("rooms_pulse active failed (room=%s): %s", room_id, e)
            return None

    async def one(room_id: str) -> tuple[str, dict]:
        async with gate:
            got, state = await asyncio.gather(service.get_messages(room_id, current_user.user_id, limit=limit),
                                              active(room_id), return_exceptions=True)
        if isinstance(got, ValueError):
            return room_id, {"error": "forbidden"}
        if isinstance(got, BaseException):  # one room must not fail the others
            logger.warning("rooms_pulse messages failed (room=%s): %s", room_id, got)
            return room_id, {"error": "temporary"}
        out: dict = {"messages": [m.model_dump(mode="json") for m in _message_responses(got)]}
        if state is not None and not isinstance(state, BaseException):
            out["active"] = state
        return room_id, out

    async def all_jobs() -> dict:
        if not body.jobs:
            return {}
        try:
            return await asyncio.to_thread(runner.rooms_jobs, current_user.user_id, ids, 24, False)
        except Exception as e:  # noqa: BLE001
            logger.warning("rooms_pulse jobs failed: %s", e)
            return {}

    jobs, *found = await asyncio.gather(all_jobs(), *(one(r) for r in ids))
    rooms = dict(found)
    if body.jobs:
        for room_id, out in rooms.items():
            if "error" not in out:
                out["jobs"] = [runner.public(s) for s in jobs.get(room_id, [])]
    return {"rooms": rooms}


class PerfEventIn(BaseModel):
    surface: str
    event: str
    ms: float
    room_id: Optional[str] = None
    extra: Optional[dict] = None
    at: Optional[str] = None
    ua: Optional[str] = None


@router.post("/perf")
async def record_perf_event(body: PerfEventIn, current_user: TokenData = Depends(get_current_user)):
    """実使用の体感時間（部屋切替など）を .tmp/perf_events.jsonl に追記する。

    手元の headless 計測と本人の体感がずれたため、本人の端末で「タップ→内容が見える」
    を測って残す。分析は scripts/perf_report.py。
    """
    import json as _json
    from pathlib import Path as _P

    row = body.model_dump()
    row["user_id"] = current_user.user_id[:8]
    row["received_at"] = datetime.now(timezone.utc).isoformat()
    path = _P(__file__).resolve().parents[2] / ".tmp" / "perf_events.jsonl"

    def _append():
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(_json.dumps(row, ensure_ascii=False) + "\n")

    try:
        await asyncio.to_thread(_append)
    except Exception as e:  # noqa: BLE001
        logger.debug("perf event append failed: %s", e)
    return {"ok": True}


@router.get("/feed")
async def room_feed(request: Request, current_user: TokenData = Depends(get_current_user)):
    """本人向けの新着ストリーム(SSE)。開いている間つなぎっぱなしにし、全部屋の新着
    メッセージを押し込む。15秒ごとに ping。切れていた間の分は /rooms/delta で追いつく。"""
    from starlette.responses import StreamingResponse
    from app.services.room_feed import subscribe
    import json as _json

    async def gen():
        yield "event: hello\ndata: " + _json.dumps({"server_time": datetime.now(timezone.utc).isoformat()}) + "\n\n"
        async for ev in subscribe(current_user.user_id):
            if await request.is_disconnected():
                break
            if ev.get("type") == "ping":
                yield ": ping\n\n"
                continue
            yield "event: " + str(ev["type"]) + "\ndata: " + _json.dumps(ev, ensure_ascii=False, default=str) + "\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive",
    })


@router.get("/rooms-delta")  # /rooms/{room_id} より先にマッチさせないため別パス
async def rooms_delta(
    since: str,
    limit: int = 300,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """since(ISO) 以降に本人の全部屋へ入ったメッセージをまとめて返す（1往復で追いつく）。
    ストリームが切れていた間・アプリを閉じていた間の差分用。"""
    from app.services.room_feed import _slim_message

    user_id = current_user.user_id
    limit = max(1, min(limit, 1000))

    def _fetch():
        sb = service.supabase
        rooms = sb.table("chat_room_members").select("room_id").eq("user_id", user_id).execute().data or []
        ids = [r["room_id"] for r in rooms if r.get("room_id")]
        if not ids:
            return [], True
        rows = (
            sb.table("chat_messages")
            .select("*, sender:users!sender_id(display_name)")
            .in_("room_id", ids).gt("created_at", since)
            .order("created_at", desc=False).limit(limit + 1).execute().data or []
        )
        more = len(rows) > limit
        rows = rows[:limit]
        out = []
        for m in rows:
            m = dict(m)
            m["sender_name"] = (m.get("sender") or {}).get("display_name") or ("ダン" if m.get("sender_type") == "ai" else "Unknown")
            out.append(_slim_message(m))
        return out, not more

    messages, complete = await asyncio.to_thread(_fetch)
    return {"since": since, "server_time": datetime.now(timezone.utc).isoformat(), "messages": messages, "complete": complete}


@router.get("/rooms/{room_id}/open")
async def open_room(
    room_id: str,
    project_id: Optional[str] = None,
    limit: int = 20,
    include_project: bool = True,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """部屋を開くのに必要な一式を1往復で返す（部屋切替の高速化）。

    include_project=false: 呼び出し側が一覧キャッシュに project を持っている場合
    （Web）。project 取得が束ねの中で一番遅い（実測300ms超）ので省く。

    従来はフロントが project / messages / artifacts / active / current-run /
    execution-events を別々に 8〜12 本投げていた。ブラウザは並列に投げるが、
    スマホ（Vercel→トンネル→自宅PC）では1本ごとの中継コストが乗り、
    実測で部屋切替が数秒になっていた。ここでは全部をサーバー側で同時に取り、
    1本の応答にまとめる。各取得は独立して失敗してよい（欠けた項目は null）。
    実行イベントは「実行中の部屋」だけ同梱する（待機中の部屋には要らない）。
    """
    from app.services.project_service import ProjectService
    from app.services.run_service import RunService
    from app.services.chat_artifact_service import ChatArtifactService

    user_id = current_user.user_id

    async def _project():
        if not project_id or not include_project:
            return None
        return await ProjectService().get_project(project_id, user_id)

    async def _messages():
        msgs = await service.get_messages(room_id, user_id, limit=limit)
        return [m.model_dump(mode="json") for m in _message_responses(msgs)]

    async def _artifacts():
        svc = ChatArtifactService()
        # service.list は内部で同期 .execute() を呼ぶのでスレッドへ逃がす
        return await asyncio.to_thread(lambda: asyncio.run(svc.list(user_id, room_id=room_id)))

    async def _current_run():
        if not project_id:
            return None
        return await RunService().get_current_run(project_id, chat_only=True)

    timings: dict[str, int] = {}

    async def _timed(name: str, coro):
        t0 = time.perf_counter()
        try:
            return await coro
        finally:
            timings[name] = int((time.perf_counter() - t0) * 1000)

    t_all = time.perf_counter()
    results = await asyncio.gather(
        _timed("project", _project()), _timed("messages", _messages()), _timed("artifacts", _artifacts()),
        _timed("active", _active_session_status(room_id)), _timed("current_run", _current_run()),
        return_exceptions=True,
    )
    names = ("project", "messages", "artifacts", "active", "current_run")
    for name, r in zip(names, results):
        if isinstance(r, Exception):
            logger.warning("open_room: %s failed (room=%s): %s", name, room_id[:8], r)
    if isinstance(results[1], ValueError):
        raise HTTPException(status_code=403, detail=str(results[1]))
    project, messages, artifacts, active, current_run = [
        None if isinstance(r, Exception) else r for r in results
    ]

    execution_events = None
    is_running = (
        bool((active or {}).get("active"))
        or (current_run or {}).get("state") == "running"
        or bool((project or {}).get("has_active_run"))
    )
    if project_id and is_running:
        try:
            execution_events = await _timed("execution_events", ProjectService().get_execution_events(project_id, limit=500))
        except Exception as e:  # noqa: BLE001
            logger.warning("open_room: execution_events failed (project=%s): %s", project_id[:8], e)
    timings["total"] = int((time.perf_counter() - t_all) * 1000)

    return {
        "room_id": room_id,
        "timings_ms": timings,
        "project": project,
        "messages": messages,
        "artifacts": artifacts,
        "active": active,
        "current_run": current_run,
        "execution_events": execution_events,
    }


async def _active_session_status(session_id: str) -> dict:
    """セッションが実行中かの判定本体（/active と /open の共用）。"""

    from app.services.cancellation import CancellationRegistry
    from app.agent.cli_runner import is_cli_active

    # ターンの最後の答えを保存した後は、送信の後片付けが残っていても作業中ではない（2026-10-14）。
    # 次の送信・次のターンの始まりで印は外れる（turn_flow.turn_started）。
    from app.agent import turn_flow
    if turn_flow.is_answered(session_id):
        return {"active": False, "session_id": session_id, "started_at": None, "origin_message_id": None}

    from app.services.run_service import RunService
    active_run = await RunService().get_current_run_for_room(session_id, chat_only=True)
    origin_message_id = active_run.get("origin_message_id") if active_run else None
    info = CancellationRegistry.get_active_info(session_id)
    if info:
        return {
            "active": True,
            "session_id": session_id,
            "started_at": info["started_at"],
            "origin_message_id": origin_message_id,
        }

    # Registry にないが CLI プロセスがまだ動いている場合
    if is_cli_active(session_id):
        return {
            "active": True,
            "session_id": session_id,
            "started_at": None,
            "origin_message_id": origin_message_id,
        }

    # 常駐ストリーミングセッション（追い連絡経路）のターン実行中。
    # この経路は CancellationRegistry にも _active_processes にも載らないため、
    # 送信元のSSEが切れる（=チャットを閉じる）と上の2チェックは false になるが、
    # 処理は sink スレッドで続いている。ここを見ないと「開き直すと止まって見える」。
    try:
        from app.agent.streaming_session import streaming_enabled, get_session
        if streaming_enabled():
            _sess = get_session(session_id)
            if _sess is not None and _sess.is_turn_active():
                return {
                    "active": True,
                    "session_id": session_id,
                    "started_at": None,
                    "origin_message_id": origin_message_id,
                }
    except Exception:
        pass

    # The turn may run in another Core than the one answering here (the send went to one, this question came through the
    # gateway to another): none of the memory above knows it, and the screen showed nothing of work that went on for
    # minutes (2026-10-28, 22:58). The record in the database is shared, so it decides then.
    try:
        recorded = await _active_from_record(session_id, active_run)
    except Exception:
        logger.debug("active: record check failed (room=%s)", session_id[:8], exc_info=True)
        recorded = None
    if recorded:
        return {
            "active": True,
            "session_id": session_id,
            "started_at": recorded["started_at"],
            "origin_message_id": origin_message_id,
        }

    return {
        "active": False,
        "session_id": session_id,
        "started_at": None,
        "origin_message_id": None,
    }


# A turn records a step every few seconds and at most about a hundred apart (one long command); a room whose latest step is
# older than this has no turn running, whatever the run's state says (a run left behind by a dead process stays "running").
from app.services.run_service import RECORD_ACTIVE_WINDOW


def _latest_room_events(room_id: str, limit: int = 10) -> list[dict]:
    return (ChatService().supabase.table("execution_events").select("run_id,event_type,content,created_at")
            .eq("room_id", room_id).order("seq", desc=True).limit(limit).execute().data or [])


def _runs_by_id(run_ids: list[str]) -> dict[str, dict]:
    if not run_ids:
        return {}
    rows = (ChatService().supabase.table("agent_runs").select("id,state,created_at,metadata")
            .in_("id", run_ids).execute().data or [])
    return {r["id"]: r for r in rows}


def _seconds_ago(stamp) -> float:
    try:
        at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return float("inf")
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - at).total_seconds()


async def _active_from_record(room_id: str, active_run: Optional[dict]) -> Optional[dict]:
    """Is a chat turn running in this room, by the shared record? {"started_at": …} or None.

    - A step of the chat's own work (not a job handed to command_center) within RECORD_ACTIVE_WINDOW, not a "done": running.
      The run's state is not asked: a run is set "paused" when its send request ends while the work goes on.
    - A chat run started within the window that has no "done" yet: running (the gap before its first step, and the
      new turn after a message stopped the previous one with a "cancelled" done).
    - A "cancelled" done with no newer run: stopped by the owner (Esc), not running.
    """
    from app.services.run_service import background

    events = await asyncio.to_thread(_latest_room_events, room_id)
    runs = await asyncio.to_thread(_runs_by_id, sorted({e["run_id"] for e in events if e.get("run_id")}))
    chat_events = [e for e in events if not (e.get("run_id") in runs and background(runs[e["run_id"]]))]
    latest = chat_events[0] if chat_events else None
    if latest and latest.get("event_type") != "done" and _seconds_ago(latest.get("created_at")) <= RECORD_ACTIVE_WINDOW:
        run = runs.get(latest.get("run_id")) or {}
        return {"started_at": run.get("created_at") or (active_run or {}).get("created_at")}
    if active_run and not background(active_run) and _seconds_ago(active_run.get("created_at")) <= RECORD_ACTIVE_WINDOW:
        ended = any(e.get("run_id") == active_run.get("id") and e.get("event_type") == "done" for e in chat_events)
        if not ended:
            return {"started_at": active_run.get("created_at")}
    return None


@router.post("/dan/cancel")
async def cancel_dan_session(
    request: CancelRequest,
    current_user: TokenData = Depends(get_current_user),
):
    """
    実行中のセッションをキャンセル

    - CancellationRegistryにキャンセルフラグをセット
    - ブラウザのコマンドキューをクリア
    - 実行中のツールは次のチェックポイントで停止
    """
    from app.services.cancellation import CancellationRegistry
    from app.tools.browser import abort_executor_session
    from app.agent.cli_runner import kill_cli_process
    from app.services.run_service import RunService
    from app.services.chat_service import member_of_room_sync

    # 止める・取り消すのはこの部屋のメンバーだけ（送信と同じ部屋の権限）。データベースに聞けない時は、データベースを
    # 使わずに本人と確かめられる時だけ止める: この部屋で今動いている作業を、この Core で始めさせたのがこの人の時
    # （_started_running_work。送信の入口でメンバーと確かめてある）。確かめられない人はメンバー扱いにしない（503）。
    try:
        _member = await asyncio.to_thread(member_of_room_sync, ChatService().supabase, request.session_id, current_user.user_id)
    except Exception:
        if not _started_running_work(request.session_id, current_user.user_id):
            logger.warning("cancel: membership check failed and the caller is not the one running this room's work (room=%s)",
                           str(request.session_id)[:8], exc_info=True)
            raise HTTPException(status_code=503, detail="Temporary backend error. Please retry.")
        logger.warning("cancel: membership check failed (room=%s); stopping the work this caller started", str(request.session_id)[:8])
        _member = True
    if not _member:
        raise HTTPException(status_code=403, detail="Not a member of this room")

    was_running = False
    _sess, _active_turn, _pending_texts = None, None, []
    _deleted_text = request.cancelled_user_message_text
    # Has the turn running now done anything yet (a step recorded for its run)? If not, the message it answers is unread.
    turn_started = False
    try:
        _run_now = await RunService().get_current_run_for_room(request.session_id, chat_only=True)
        if _run_now:
            _steps = await asyncio.to_thread(lambda: ChatService().supabase.table("execution_events").select("id")
                                             .eq("run_id", _run_now["id"]).neq("event_type", "done").limit(1).execute().data or [])
            turn_started = bool(_steps)
    except Exception:
        pass
    try:
        from app.agent.cli_runner import is_cli_active
        from app.agent.streaming_session import streaming_enabled, get_session
        was_running = CancellationRegistry.is_active(request.session_id) or is_cli_active(request.session_id)
        _sess = get_session(request.session_id) if streaming_enabled() else None
        if _sess is not None:
            was_running = was_running or _sess.is_turn_active()
            if request.withdraw_unread:
                _pending_texts = list(getattr(_sess._pending, "queue", []))
                _sess.clear_pending()   # withdrawn follow-ups must not reach Dan at the next step
                _active_turn = getattr(_sess, "_turn", None) if _sess.is_turn_active() else None
    except Exception:
        pass
    from app.services.work_continuity import cancel_room
    await asyncio.to_thread(cancel_room, request.session_id, current_user.user_id)
    success = CancellationRegistry.cancel(request.session_id)
    # 「次に始まるターンを殺す予約」は、実際に送信を取り消している場合
    # （取消対象メッセージIDあり）のみ許可。空撃ちキャンセルでの武装は
    # 直後の正当な送信を闇討ちする地雷になる（2026-07-24 実測）。
    cli_killed = kill_cli_process(
        request.session_id,
        allow_arm_pending=bool(request.cancelled_user_message_id),
    )
    paused_runs = await RunService().pause_active_runs_for_room(request.session_id)
    deleted_user_message = False
    if request.cancelled_user_message_id:
        # 完全形: フロント発行のUUIDがそのまま行IDなので、IDで直接削除する。
        # まだ保存されていなければ削除は空振りする——その場合は墓標を残し、
        # 保存完了直後に照合して取り消す（到着順レースの唯一の残り）。
        _mid = request.cancelled_user_message_id
        try:
            # 【順序が本質】墓標を先に武装してから削除する。
            # 逆順（削除→空振り→武装）だと、削除(await)と武装の間の隙間に
            # 保存＋墓標照合が割り込んだ場合、照合時点では未武装なので素通りし、
            # 手遅れの武装だけが残って行が生き残る（2026-07-25 実測レース）。
            # 先に武装しておけば、削除が空振りしても保存直後の照合が必ず拾う。
            # 削除が成功したら墓標は用済みなので取り下げる。
            _arm_cancel_tombstone(request.session_id, _mid, current_user.user_id)
            delete_result = await asyncio.to_thread(
                lambda: ChatService()
                .supabase.table("chat_messages")
                .delete()
                .eq("id", _mid)
                .eq("room_id", request.session_id)
                .eq("sender_id", current_user.user_id)
                .eq("sender_type", "human")
                .execute()
            )
            deleted_user_message = bool(delete_result.data)
            _deleted_text = (delete_result.data[0].get("content") if delete_result.data else None) or request.cancelled_user_message_text
            logger.warning(
                "user-cancel delete: room=%s id=%s deleted=%s",
                request.session_id[:8], _mid[:8], deleted_user_message,
            )
            if deleted_user_message:
                # 行を消せた＝墓標は用済み。残すと同じUUIDの再保存（replace系）を
                # 誤って取り消しうるので取り下げる。
                _disarm_cancel_tombstone(request.session_id, _mid, current_user.user_id)
                # 一覧サムネの巻き戻し: プレビューは保存時の焼き込みコピーで、
                # 行削除では戻らない（取り消した文言が一覧に残り続ける）。
                # 実際に残っている本当の最新メッセージで書き直す。
                from app.services.chat_service import refresh_room_preview_sync
                await asyncio.to_thread(
                    refresh_room_preview_sync, ChatService().supabase, request.session_id
                )
            # 空振り時は事前武装済みの墓標が保存直後の照合で行を取り消す
        except Exception:
            logger.warning(
                "Failed to delete cancelled user message %s",
                request.cancelled_user_message_id,
                exc_info=True,
            )

    withdrawn: list = []
    if request.withdraw_unread:
        try:
            withdrawn, dan_worked = await asyncio.to_thread(_withdraw_unread, request.session_id, current_user.user_id,
                                                            _pending_texts, turn_started)
            if request.cancelled_user_message_id and not any(w["id"] == request.cancelled_user_message_id for w in withdrawn):
                withdrawn.append({"id": request.cancelled_user_message_id, "content": _deleted_text, "created_at": None})   # deleted above, or not saved yet (the tombstone takes it)
            if withdrawn and not turn_started:
                # Whatever path the turn answering these takes (a resident session not made yet, a fresh process), its
                # reply is not saved (cli_runner checks at the save).
                from app.agent.cli_runner import note_withdrawn
                note_withdrawn(request.session_id, [w.get("content") for w in withdrawn])
            if _sess is not None and withdrawn and not turn_started:
                # The turn answering a withdrawn message (running, or about to start) keeps nothing it produces (cli_runner).
                if _active_turn is not None:
                    _sess._discard_turn = _active_turn
                else:
                    _sess.discard_next_turn()
            if was_running and turn_started:
                # The work Dan had begun stops here; the room says so at this moment.
                await ChatService().send_message(request.session_id, current_user.user_id, "停止しました", sender_type="system")
        except Exception:
            logger.warning("withdraw on cancel failed room=%s", request.session_id, exc_info=True)

    # ブラウザセッションも停止
    abort_executor_session()
    # What each cancel did, to trace a cancel that left the message and let the turn run (2026-10-01).
    logger.info("[CANCEL] room=%s message_id=%s registry=%s cli_killed=%s paused_runs=%s deleted_message=%s",
                request.session_id[:8], (request.cancelled_user_message_id or "-")[:8], success, cli_killed,
                paused_runs, deleted_user_message)

    return {
        "success": success or cli_killed or paused_runs > 0 or deleted_user_message,
        "session_id": request.session_id,
        "paused_runs": paused_runs,
        "deleted_user_message": deleted_user_message,
        "withdrawn": withdrawn,
    }


# ==================== Proposal Routes (2G) ====================

@router.get("/proposals", response_model=ProposalsListResponse)
async def get_proposals(
    status: Optional[str] = None,
    limit: int = 50,
    types: Optional[str] = None,
    exclude_types: Optional[str] = None,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """
    ダンからの提案一覧を取得

    - status: フィルター（pending, approved, rejected, expired）
    - limit: 取得件数（デフォルト50）
    - types: この type のみ（カンマ区切り。例: reply,action）
    - exclude_types: この type を除外（カンマ区切り。例: observation で情報通知を除く）
    """
    try:
        type_list = [t.strip() for t in types.split(",") if t.strip()] if types else None
        exclude_list = [t.strip() for t in exclude_types.split(",") if t.strip()] if exclude_types else None
        proposals = await service.get_proposals(
            current_user.user_id, status=status, limit=limit,
            types=type_list, exclude_types=exclude_list,
        )
        pending_count = await service.get_pending_proposals_count(
            current_user.user_id, exclude_types=exclude_list,
        )
        return ProposalsListResponse(
            proposals=[ProposalResponse(**p) for p in proposals],
            total_count=len(proposals),
            pending_count=pending_count,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/proposals/{proposal_id}")
async def get_proposal(
    proposal_id: str,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """提案の詳細を取得。.htmlファイルはHTMLとして直接サーブ"""
    if proposal_id.endswith(".html"):
        proposals_dir = Path(_PROPOSALS_DIR)
        html_path = proposals_dir / proposal_id
        if html_path.exists() and html_path.is_file():
            return HTMLResponse(content=html_path.read_text(encoding="utf-8"))
        raise HTTPException(status_code=404, detail="HTML file not found")
    proposal = await service.get_proposal(proposal_id, current_user.user_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return ProposalResponse(**proposal)


@router.post("/proposals/{proposal_id}/respond", response_model=ProposalResponse)
async def respond_to_proposal(
    proposal_id: str,
    request: ProposalActionRequest,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """
    提案に対応する

    - action: approve（承認）, reject（却下）, edit（編集して承認）
    - edited_content: action=editの場合、編集後の内容
    """
    try:
        proposal = await service.respond_to_proposal(
            proposal_id,
            current_user.user_id,
            request.action,
            request.edited_content,
            choice=request.choice,
        )
        return ProposalResponse(**proposal)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class InstructRequest(BaseModel):
    """提案へのユーザー自由指示"""
    instruction: str


# ── 送信案カード（compose_message）: 編集オートセーブ / 送信 / 破棄 ──
# ダンの compose_message(action="send") と同じ OutboundMessageService を通るので、
# 誰が送っても部屋の履歴とダンの記憶に同じ形で残る。

class OutboundDraftUpdateRequest(BaseModel):
    expected_body: Optional[str] = None
    expected_subject: Optional[str] = None
    body: Optional[str] = None
    subject: Optional[str] = None
    to: Optional[str] = None
    # collab: 名義（"dan" | "owner"）
    sender: Optional[str] = None
    # collab: ダンが用意した新版（pending_update）を採用する
    apply_update: Optional[bool] = None


@router.patch("/proposals/{proposal_id}/draft", response_model=ProposalResponse)
async def update_outbound_draft(
    proposal_id: str,
    request: OutboundDraftUpdateRequest,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """送信案カードの本文/件名/宛先をオートセーブする（DB が唯一の正）。"""
    from app.services.outbound_message_service import OutboundMessageService
    try:
        await asyncio.to_thread(
            OutboundMessageService().update_draft, proposal_id, current_user.user_id,
            body=request.body, subject=request.subject, to=request.to,
            sender=request.sender, apply_update=bool(request.apply_update),
            expected_body=request.expected_body, expected_subject=request.expected_subject,
        )
        proposal = await service.get_proposal(proposal_id, current_user.user_id)
        return ProposalResponse(**proposal)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/proposals/{proposal_id}/send", response_model=ProposalResponse)
async def send_outbound_draft(
    proposal_id: str,
    expected_revision: Optional[str] = None,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """送信ボタン。直接送信するか、承認したカードをロックして元の部屋へ渡す。"""
    from app.services.outbound_message_service import OutboundMessageService
    try:
        await OutboundMessageService().send(proposal_id, current_user.user_id, sent_by="user",
                                            expected_revision=expected_revision)
        proposal = await service.get_proposal(proposal_id, current_user.user_id)
        return ProposalResponse(**proposal)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("outbound send failed %s", proposal_id)
        raise HTTPException(status_code=500, detail=f"送信に失敗しました: {e}")


@router.post("/proposals/{proposal_id}/discard", response_model=ProposalResponse)
async def discard_outbound_draft(
    proposal_id: str,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    from app.services.outbound_message_service import OutboundMessageService
    try:
        await asyncio.to_thread(OutboundMessageService().discard, proposal_id, current_user.user_id, by="user")
        proposal = await service.get_proposal(proposal_id, current_user.user_id)
        return ProposalResponse(**proposal)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/proposals/outbound-for-collab/{collab_room_id}")
async def list_outbound_proposals_for_collab(
    collab_room_id: str,
    current_user: TokenData = Depends(get_current_user),
):
    """コラボルーム宛の送信案カード一覧。

    コミュニケーションタブのオーナー画面が、その窓口宛の pending カードを
    インライン表示するために使う（承認・編集・破棄は既存の proposals API と同じ）。
    """
    import asyncio as _aio
    from app.services.supabase_client import get_supabase_client

    def _q():
        return (
            get_supabase_client().client.table("dan_proposals")
            .select("id,status,created_at")
            .eq("type", "outbound")
            .eq("user_id", current_user.user_id)
            .eq("action_data->reply_to->>collab_room_id", collab_room_id)
            .order("created_at", desc=True)
            .limit(10)
            .execute()
        )

    r = await _aio.to_thread(_q)
    return {"proposals": r.data or []}


@router.post("/proposals/{proposal_id}/instruct")
async def instruct_proposal(
    proposal_id: str,
    request: InstructRequest,
    current_user: TokenData = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    """
    提案にユーザーが自由な指示を出す。
    - 「もっと丁寧に」「料金表を添えて」等 → 返信案を書き換えて返す(mode=revise)
    - 「○○さんにこの件でメールして」等 → ダンのメインチャットで実行(mode=delegate)
    - 質問 → その場で回答(mode=answer)
    """
    try:
        return await service.instruct_proposal(
            proposal_id, current_user.user_id, request.instruction.strip(),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ==================== WebSocket ====================

class ConnectionManager:
    """WebSocket接続マネージャー"""
    
    def __init__(self):
        # room_id -> {user_id -> WebSocket}
        self.active_connections: dict[str, dict[str, WebSocket]] = {}
    
    def add_connection(self, room_id: str, user_id: str, websocket: WebSocket):
        """WebSocket接続を追加する"""
        if room_id not in self.active_connections:
            self.active_connections[room_id] = {}
        self.active_connections[room_id][user_id] = websocket
    
    def disconnect(self, room_id: str, user_id: str):
        """WebSocket接続を解除する"""
        if room_id in self.active_connections:
            self.active_connections[room_id].pop(user_id, None)
            if not self.active_connections[room_id]:
                del self.active_connections[room_id]
    
    async def send_personal_message(self, message: dict, websocket: WebSocket):
        """特定のWebSocketにメッセージを送信"""
        await websocket.send_json(message)

    def get_connection(self, room_id: str, user_id: str) -> Optional[WebSocket]:
        """指定ユーザーの接続を取得"""
        return self.active_connections.get(room_id, {}).get(user_id)

    def is_connected(self, room_id: str, user_id: str) -> bool:
        """ユーザーが接続中か確認"""
        return self.get_connection(room_id, user_id) is not None
    
    async def broadcast_to_room(self, room_id: str, message: dict, exclude_user_id: str = None):
        """ルーム内の全員にメッセージをブロードキャスト"""
        if room_id in self.active_connections:
            for user_id, connection in self.active_connections[room_id].items():
                if exclude_user_id and user_id == exclude_user_id:
                    continue
                try:
                    await connection.send_json(message)
                except Exception:
                    pass  # 接続が切れている場合は無視


# ==================== プロフィール ====================

@router.post("/profile")
async def update_profile(
    request: Request,
    current_user: TokenData = Depends(get_current_user),
):
    """自分の表示名を変更する（コラボ窓口などで相手に見える名前）。"""
    data = await request.json()
    display_name = (data.get("display_name") or "").strip()
    if not display_name:
        raise HTTPException(status_code=422, detail="display_name required")
    from app.services.supabase_client import get_supabase_client
    import asyncio as _aio
    def _upd():
        return (get_supabase_client().client.table("users")
                .update({"display_name": display_name[:60]})
                .eq("id", current_user.user_id).execute())
    await _aio.to_thread(_upd)
    return {"display_name": display_name[:60]}


# ==================== コラボチャット着信（sandbox → core） ====================

@router.post("/internal/collab-inbound")
async def collab_inbound(request: Request):
    """コラボルームのゲスト発言を、紐付いた本体チャットルームでダンを起こして届ける。

    sandbox(collab_routes) から localhost 経由で呼ばれる。wake を予約できなければ
    通知タブ（dan_proposals）へフォールバックして取りこぼさない。
    """
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="Internal only")

    payload = await request.json()
    collab_room_id = (payload.get("collab_room_id") or "").strip()
    message = payload.get("message") or {}
    # 添付だけのメッセージは本文が空。ダンには本文＋添付（画像はローカルパス）を渡す
    from app.services.collab_wakeup import _text_for_dan
    text_for_dan = _text_for_dan(message)
    if not collab_room_id or not text_for_dan.strip():
        raise HTTPException(status_code=422, detail="collab_room_id and message.content required")

    sender_type = message.get("sender_type")
    is_owner_private = (
        sender_type == "owner"
        and ((message.get("metadata") or {}).get("visibility") == "owner_only")
    )
    is_owner_public = sender_type == "owner" and not is_owner_private
    if sender_type != "guest" and not is_owner_private and not is_owner_public:
        return {"status": "ignored", "reason": "not_guest"}

    from app.services.collab_service import CollabService
    svc = CollabService()
    room = await svc.get_room(collab_room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Collab room not found")
    origin_room_id = room.get("origin_chat_room_id")
    if not origin_room_id:
        return {"status": "ignored", "reason": "no_origin_link"}

    # ユーザーの私的メッセージ（相談への返答・ダンへの指示）は即時に origin ダンへ
    if is_owner_private:
        from app.services.collab_wakeup import schedule_owner_instruction
        thread_root = (((message.get("metadata") or {}).get("reply_to")) or {}).get("id")
        # カード上の「ダンへ」から来た発言なら、その下書きを話題として添える
        about = (message.get("metadata") or {}).get("about_proposal")
        ok = schedule_owner_instruction(collab_room_id, text_for_dan,
                                        thread_root=thread_root,
                                        about_proposal=str(about) if about else None)
        return {"status": "owner_instruction_scheduled" if ok else "ignored"}

    # ユーザーの公開発言: ダン宛てかどうかはダンが判断し、宛てられていれば公開の場で直接返答
    if is_owner_public:
        from app.services.collab_wakeup import schedule_owner_instruction
        ok = schedule_owner_instruction(collab_room_id, text_for_dan,
                                        public=True)
        return {"status": "owner_public_scheduled" if ok else "ignored"}

    # 連投対応: 1メッセージ=1起動ではなく、窓口ごとのアグリゲータに通知する。
    # 60秒静かになるまで待って未処理分をまとめて1ターンで処理する（collab_wakeup 参照）。
    from app.services.collab_wakeup import schedule_collab_wakeup
    if schedule_collab_wakeup(collab_room_id):
        return {"status": "wake_scheduled", "origin_room_id": origin_room_id}
    proposal = await svc.notify_origin_chat_of_guest_message(collab_room_id, message)
    return {"status": "proposal_created" if proposal else "ignored"}


# ==================== 整理オブザーバー（スケジューラー用） ====================

@router.post("/internal/observer-cleanup")
async def run_observer_cleanup(request: Request):
    """整理オブザーバーを実行する内部エンドポイント。localhostからのみ呼び出し可。"""
    # localhostチェック
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="Internal only")

    # オーナーのuser_idを取得
    try:
        from app.services.supabase_client import get_supabase_client
        sb = get_supabase_client().client
        result = sb.table("users").select("id").limit(1).execute()
        if not result.data:
            raise HTTPException(status_code=500, detail="No user found")
        user_id = result.data[0]["id"]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    observer_dir = Path(__file__).parent.parent.parent / ".claude"
    checklist_path = observer_dir / "observer_cleanup.md"

    if not checklist_path.exists():
        return {"status": "skipped", "reason": "observer_cleanup.md not found"}

    logger.info("[Observer:整理] Starting scheduled cleanup")
    cleanup_result = await _run_single_observer(
        room_id="__cleanup",
        user_id=user_id,
        observer_name="整理",
        checklist_path=checklist_path,
        conversation_text="",
    )

    # 変更があれば通知
    summary = cleanup_result["summary"]

    def _is_meaningful(text: str) -> bool:
        if not text.strip():
            return False
        skip = ["変更なし", "該当なし", "特になし", "no change", "nothing"]
        return not any(s in text.lower() for s in skip)

    if _is_meaningful(summary):
        try:
            sb.table("dan_proposals").insert({
                "user_id": user_id,
                "type": "observation",
                "title": "観察者: 記録を整理しました",
                "content": f"【整理】{summary}",
                "status": "pending",
            }).execute()
        except Exception as e:
            logger.error(f"[Observer:整理] Failed to create notification: {e}")
        logger.info(f"[Observer:整理] Completed with changes: {summary}")
        return {"status": "completed", "changes": summary, "files": cleanup_result["files"]}
    else:
        logger.info("[Observer:整理] Completed with no changes")
        return {"status": "completed", "changes": None}


# グローバルな接続マネージャー
manager = ConnectionManager()


@router.websocket("/ws/chat")
async def websocket_chat(websocket: WebSocket):
    """
    WebSocketチャットエンドポイント
    
    接続時: { "type": "auth", "token": "JWT_TOKEN" }
    ルーム参加: { "type": "join", "room_id": "..." }
    メッセージ送信: { "type": "message", "room_id": "...", "content": "..." }
    退出: { "type": "leave", "room_id": "..." }
    """
    user_id = None
    current_room_id = None
    service = None
    
    try:
        # まず接続を受け入れる
        await websocket.accept()
        
        # サービスを初期化
        service = ChatService()
        
        # 認証を待つ
        auth_data = await websocket.receive_json()
        if auth_data.get("type") != "auth" or "token" not in auth_data:
            await websocket.send_json({"type": "error", "message": "Authentication required"})
            await websocket.close()
            return
        
        # トークン検証
        token_data = decode_access_token(auth_data["token"])
        if not token_data:
            await websocket.send_json({"type": "error", "message": "Invalid or expired token"})
            await websocket.close()
            return
        
        user_id = token_data.user_id
        await websocket.send_json({"type": "auth_success", "user_id": user_id})
        
        # メッセージループ
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type")
            
            if msg_type == "join":
                # ルームに参加
                room_id = data.get("room_id")
                if not room_id:
                    await websocket.send_json({"type": "error", "message": "room_id required"})
                    continue
                
                # ルームメンバーか確認
                is_member = await service.is_room_member(room_id, user_id)
                if not is_member:
                    await websocket.send_json({"type": "error", "message": "Not a member of this room"})
                    continue
                
                # 以前のルームから退出
                if current_room_id:
                    manager.disconnect(current_room_id, user_id)
                
                # 新しいルームに参加
                current_room_id = room_id
                manager.add_connection(room_id, user_id, websocket)
                
                await websocket.send_json({"type": "joined", "room_id": room_id})
                
                # 他のメンバーに通知
                await manager.broadcast_to_room(
                    room_id,
                    {"type": "user_joined", "user_id": user_id, "room_id": room_id},
                    exclude_user_id=user_id
                )
            
            elif msg_type == "message":
                # メッセージ送信
                room_id = data.get("room_id") or current_room_id
                content = data.get("content")

                if not room_id or not content:
                    await websocket.send_json({"type": "error", "message": "room_id and content required"})
                    continue

                # メッセージをDBに保存
                try:
                    message = await service.send_message(room_id, user_id, content)

                    # ルーム内の全員にブロードキャスト
                    await manager.broadcast_to_room(
                        room_id,
                        {
                            "type": "new_message",
                            "message": {
                                "id": message["id"],
                                "room_id": message["room_id"],
                                "sender_id": message["sender_id"],
                                "sender_name": message["sender_name"],
                                "sender_type": message["sender_type"],
                                "content": message["content"],
                                "created_at": message["created_at"],
                            }
                        }
                    )
                except ValueError as e:
                    await websocket.send_json({"type": "error", "message": str(e)})
                except Exception as e:
                    await websocket.send_json({"type": "error", "message": f"Server error: {str(e)}"})
            
            elif msg_type == "leave":
                # ルームから退出
                room_id = data.get("room_id") or current_room_id
                if room_id:
                    manager.disconnect(room_id, user_id)
                    await manager.broadcast_to_room(
                        room_id,
                        {"type": "user_left", "user_id": user_id, "room_id": room_id}
                    )
                    if current_room_id == room_id:
                        current_room_id = None
                    await websocket.send_json({"type": "left", "room_id": room_id})
            
            elif msg_type == "ping":
                # キープアライブ
                await websocket.send_json({"type": "pong"})
    
    except WebSocketDisconnect:
        # 接続切断時の処理
        if current_room_id and user_id:
            manager.disconnect(current_room_id, user_id)
            await manager.broadcast_to_room(
                current_room_id,
                {"type": "user_left", "user_id": user_id, "room_id": current_room_id}
            )
    except Exception as e:
        # エラー時の処理
        if current_room_id and user_id:
            manager.disconnect(current_room_id, user_id)



def _auto_timeline_refs(room_id: str, explicit: list | None) -> list:
    """Explicit chat mention wins; otherwise, when the native video editor is open on
    this room, attach its content so a plain "ここ直して" reaches the timeline tools
    with the editor's playhead/selection (see app.services.timeline_live)."""
    if explicit:
        return list(explicit)
    try:
        from app.services import editor_rooms as _er
        from app.services import timeline_live as _tl

        info = _er.room_info(room_id)
        if info:
            # 作品の部屋（エディターで作品を開いた画面の「ダンと制作」）は、いつもその作品を直せる
            if info.get("content_id"):
                return [{"content_id": str(info["content_id"]), "room_id": info["asset_room_id"]}]
            room_id = info["asset_room_id"]   # ライブラリの部屋: 本体の部屋のエディターの状態を見る
        st = _tl.editor_state(room_id, max_age_s=600.0)
        if st and st.get("content_id"):
            return [{"content_id": str(st["content_id"]), "room_id": room_id}]
    except Exception:  # noqa: BLE001
        pass
    return []


# ==================== 成果物の登録・公開の唯一の入口（core 内部） ====================
#
# 成果物は「登録した＝公開を保証する」。その保証を果たす処理は、再起動しない
# dan-core の中でだけ動く。フック（Claude Code PostToolUse）や CLI 補助スクリプト、
# サンドボックス側のルーターなど、寿命の短い／再起動するプロセスは自分で公開を
# 走らせず、ここへパスか artifact_id を渡すだけにする（collab-inbound と同じ規律）。

def _require_loopback(request: Request) -> None:
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="Internal only")


@router.post("/internal/runs")
async def internal_run_changed(request: Request) -> dict:
    """A run's state was written outside this process (the sandbox, a poller): tell the room's screens."""
    _require_loopback(request)
    from app.services.room_feed import publish_run
    return {"ok": True, "delivered": await asyncio.to_thread(publish_run, await request.json())}


_STARTED = time.time()


@router.post("/internal/restarting")
async def internal_restarting(request: Request) -> dict:
    """scripts/restart_dan_core.py is about to stop this process: tell every open screen. They show "restarting" from
    this moment until /alive answers from a newer process, instead of looking broken for a minute (2026-10-13)."""
    _require_loopback(request)
    from app.services.room_feed import publish_all
    return {"ok": True, "delivered": publish_all({"type": "restarting", "started": _STARTED})}


@router.get("/alive")
async def alive() -> dict:
    """What a screen showing "restarting" asks once a second. The core answers by answering; `started` tells a new
    process from the one that announced; `sandbox` is whether room lists and room info answer yet. No database."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=1.5) as client:
            port = os.environ.get("DAN_SANDBOX_PORT", "8000")
            sandbox = (await client.get(f"http://127.0.0.1:{port}/health")).status_code == 200
    except Exception:  # noqa: BLE001
        sandbox = False
    return {"core": True, "sandbox": sandbox, "started": _STARTED}


@router.post("/internal/agent/turn")
async def internal_agent_turn(request: Request):
    """Execute shared scheduler work using this release's room model and failover."""
    _require_loopback(request)
    if not os.environ.get('DAN_GENERATION'):
        raise HTTPException(status_code=503, detail='Use an active release for agent work')
    import inspect
    from app.agent.cli_runner import process_message_cli, _process_message_cli_with_failover
    from starlette.responses import StreamingResponse
    arguments = await request.json()
    try:
        inspect.signature(_process_message_cli_with_failover).bind(**arguments)
    except TypeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    async def events():
        async for event in process_message_cli(**arguments):
            yield json.dumps(event, ensure_ascii=False) + '\n'
    return StreamingResponse(events(), media_type='application/x-ndjson')


@router.post("/internal/rooms/{room_id}/messages")
async def internal_room_message(room_id: str, request: Request) -> dict:
    """部屋ログへの追記／配信の内部入口（loopback 限定）。

    core の外（MCP 子プロセス・サンドボックス・ポーラー）が部屋にメッセージを
    出す時はここに頼む。core が insert して押し込みフィードへ流すので、画面は
    一覧を取り直さなくても即座に知る。`already_saved` 付きなら insert 済みの行を
    配信だけする（room_feed が core 外から自動転送してくる経路）。
    """
    _require_loopback(request)
    payload = await request.json()
    from app.services.room_feed import publish_message, _slim_message

    if payload.get("already_saved"):
        msg = payload.get("message") or {}
        if not msg.get("id"):
            raise HTTPException(status_code=400, detail="message.id is required")
        delivered = await asyncio.to_thread(publish_message, room_id, msg)
        return {"ok": True, "saved": False, "delivered": delivered}

    content = str(payload.get("content") or "")
    if not content.strip():
        raise HTTPException(status_code=400, detail="content is required")
    sender_type = str(payload.get("sender_type") or "ai")
    sender_id = payload.get("sender_id") or None

    from app.services.room_log import append_local

    row = await asyncio.to_thread(append_local, room_id, content, sender_type, sender_id)
    return {"ok": True, "saved": True, "message": _slim_message(row)}


@router.post("/internal/rooms/{room_id}/work-note")
async def internal_room_work_note(room_id: str, request: Request) -> dict:
    """部屋の受け口（room_receiver）が、作業中のダンに「届いた連絡で作業の前提が変わった」と伝える内部入口（loopback 限定）。
    作業中のターンに追い連絡として入り、次の区切りで作業中のダンが読んで向きを変える。作業中でなければ何もしない
    （受け口の報告が部屋に出るので、それで足りる）。"""
    _require_loopback(request)
    payload = await request.json()
    text = str(payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    from app.agent.streaming_session import is_turn_active_or_preparing, submit_room_followup
    if not is_turn_active_or_preparing(room_id):
        return {"ok": True, "delivered": False, "reason": "idle"}
    where = await asyncio.to_thread(
        submit_room_followup, room_id,
        "[作業中に届いた連絡で、今の作業の前提が変わりました（部屋の受け口から。本人の発言ではありません）]\n"
        + text[:2000] + "\n今の作業の区切りでこれを取り込み、必要なら向きを変えて作業を続ける。本人への連絡の報告は受け口が済ませている。")
    logger.info("[receiver] work note -> room=%s (%s)", room_id[:8], where)
    return {"ok": True, "delivered": where}


@router.post("/internal/artifacts/register")
async def internal_register_artifacts(request: Request) -> dict:
    """書かれた page.tsx のパスから成果物カードを登録し、専用サイトの公開を予約する。"""
    _require_loopback(request)
    payload = await request.json()
    room_id = str(payload.get("room_id") or "").strip()
    project_id = str(payload.get("project_id") or "").strip()
    written_paths = [str(p) for p in (payload.get("written_paths") or []) if p]
    if not (room_id and project_id and written_paths):
        raise HTTPException(status_code=400, detail="room_id, project_id, written_paths are required")

    from app.services.supabase_client import get_supabase_client

    owner = (
        get_supabase_client().client.table("projects")
        .select("user_id")
        .eq("id", project_id)
        .limit(1)
        .execute()
    )
    if not owner.data:
        raise HTTPException(status_code=404, detail="project not found")
    user_id = str(owner.data[0]["user_id"])

    from app.services.chat_artifact_registration import register_written_chat_artifacts

    created = await register_written_chat_artifacts(written_paths, room_id, project_id, user_id)
    slugs = [row.get("slug") for row in created]
    logger.info("[artifact-register] room=%s created=%s paths=%d", room_id[:8], slugs, len(written_paths))
    return {"ok": True, "created": slugs}


@router.post("/internal/artifacts/{artifact_id}/publish")
async def internal_publish_artifact(artifact_id: str, request: Request) -> dict:
    """登録済み成果物の専用サイトを（再）公開する。連打はスケジューラ側で畳まれる。"""
    _require_loopback(request)
    from app.services.supabase_client import get_supabase_client

    row = (
        get_supabase_client().client.table("chat_artifact")
        .select("id,created_by")
        .eq("id", artifact_id)
        .limit(1)
        .execute()
    )
    if not row.data or not row.data[0].get("created_by"):
        raise HTTPException(status_code=404, detail="artifact not found")

    from app.services.artifact_publication_service import schedule_dedicated_deploy

    schedule_dedicated_deploy(artifact_id, str(row.data[0]["created_by"]))
    return {"ok": True, "scheduled": artifact_id}
