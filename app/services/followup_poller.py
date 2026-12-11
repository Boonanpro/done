# -*- coding: utf-8 -*-
"""Background poller that fires Dan's watches (旧: deferred follow-ups).

Runs as a single asyncio task inside dan-core. Every POLL_INTERVAL it claims due
rows from pending_followups and acts by kind:

  - "at"    (one-shot): wake Dan in the room to check + report, then done.
  - "every" (recurring): wake Dan, then advance fire_at by interval_seconds.
  - "mail"  (condition): check IMAP; wake Dan only when matching mail arrived,
            then advance fire_at to the next check. The watch itself stays alive.

Wakes go through the normal process_message_cli path (NOT skip_save), resuming
the room's session so Dan remembers the surrounding context. This poller is the
machinery that lets a turn-based agent keep promises about the future — the
promise itself must live in the DB (the watch row), never only in Dan's head.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

POLL_INTERVAL = 20          # seconds between poll cycles
MAX_PER_CYCLE = 5           # cap fires per cycle so one busy cycle can't pile up
MAX_INFLIGHT = 4            # wakes running at once (each in its own room); the rest wait for a later cycle
MAIL_ERROR_LIMIT = 30       # consecutive check failures before a mail watch gives up
EMPTY_WAKE_RETRY_SECONDS = 300  # a wake that never ran is tried again this much later
EMPTY_WAKE_LIMIT = 3        # wakes in a row that never ran before the room is told instead

_started = False
_task: Optional["asyncio.Task"] = None

_SYNTH_PROMPT = (
    "[システム自動再開 / scheduled follow-up]\n"
    "これはユーザーの新規メッセージではなく、あなた自身が予約した続報の自動トリガーです。\n\n"
    "あなたは少し前に、次のために続報を予約しました:\n"
    "「{note}」\n\n"
    "今、その作業の結果を実際に確認してください。\n"
    "- 完了していて、本人が知って役に立つこと（できたこと・できなかったこと・本人がすること・URL）があれば、"
    "人が話すくらい短く日本語で伝える。どう確かめたか、裏の仕組みの状態（版・入れ替え・反映待ち・モデル名・"
    "試しの部屋）、部屋どうしの取り決めは書かない。\n"
    "- まだ完了していなければ、schedule_followup で短い遅延（60〜120秒）で再予約し、本人には何も書かない"
    "（本文は下の印だけ）。途中経過は伝えず、仕上がってから1回だけ伝える。\n"
    "- 本人に伝える新しいことが無い時（この部屋で既に伝えた内容と同じ、裏の確認だけ、部屋どうしの連絡だけ）は、"
    "本文を正確に「WATCH_NO_CHANGE」とだけ書くこと（保存されず、本人には何も表示されない。"
    "余計な語を足すと本人に届いてしまう）。\n"
    "余計な前置きや内部思考は出さず、ユーザーへの報告本文だけを書くこと。"
)

_NO_CHANGE_SENTINEL = "WATCH_NO_CHANGE"

_RETRY_NOTE = (
    "\n\n（注: この起動は、前回の起動で作業が始まらないまま終わったための再実行です。"
    "この部屋の直近の会話でこの回の作業がすでに済んでいる場合は、繰り返さず、"
    "本文を正確に「WATCH_NO_CHANGE」とだけ書くこと。）"
)

_EMPTY_WAKE_NOTICE = (
    "予約していた作業を{count}回起こしましたが、作業が始まらないまま終わりました。"
    "この回は実行されていません。\n\n"
    "予約の内容:\n「{note}」\n\n"
    "必要なら「今やって」と送ってください。"
)

_HANDOFF_PROMPT = (
    "[システム自動再開 / 別チャットからの引き継ぎ]\n"
    "これはユーザーの新規メッセージではありません。ユーザーが別のチャットで"
    "「この話は新しいチャットで話そう」と言ったため、あなた自身がこの新しいチャットを作りました。"
    "ここからはこの話題だけをこの部屋で続けます。\n\n"
    "元のチャットからの引き継ぎメモ:\n"
    "「{note}」\n\n"
    "今すぐこの部屋での一言目を書いてください:\n"
    "- まず「別のチャットから引き継いだ話題」であることが分かるよう、要点を2〜4行で短く再掲する。\n"
    "- 引き継ぎメモに『次にやること』が書かれていればそれを実行または着手し、"
    "質問が残っていればユーザーに聞く。\n"
    "- 元のチャットの本題（別の話題）には触れない。この部屋はこの話題専用。\n"
    "余計な前置きや内部思考は出さず、ユーザーへの本文だけを書くこと。"
)

_EVERY_PROMPT = (
    "[システム自動再開 / 定期見張り]\n"
    "これはユーザーの新規メッセージではなく、あなたが登録した定期見張りの定刻トリガーです。\n\n"
    "見張りの内容:\n「{note}」\n\n"
    "今、実際に実行・確認してください。\n"
    "- 見張りの内容が定期業務（資料作成・送信・振込準備など）なら、それを実際に実行する。"
    "不可逆な操作（送金の実行・外部への送信など）は、見張りの内容に「承認不要・実行して報告のみ」等の"
    "事前承認が明記されていればそのまま実行して結果を報告し、明記が無ければ準備まで進めて承認を求める。\n"
    "- 本人が知って役に立つ変化・結果があれば、人が話すくらい短く日本語で伝える（どう確かめたかや裏の仕組みの話は書かない）。\n"
    "- 特筆すべき変化がなければ、本文を正確に「WATCH_NO_CHANGE」とだけ書くこと"
    "（保存されず、本人には何も表示されない。余計な語を足すと本人に届いてしまう）。\n"
    "この見張りは継続中です。再登録は不要（二重登録になるので watch を新規作成しないこと）。"
    "もう不要だと判断できる明確な根拠がある場合のみ watch(action=\"cancel\") で止めてよい。"
)

_MAIL_PROMPT = (
    "[システム自動再開 / メール見張り]\n"
    "これはユーザーの新規メッセージではなく、あなたが登録したメール見張りが新着を検知した自動トリガーです。\n\n"
    "見張りの内容:\n「{note}」\n\n"
    "{mails}\n\n"
    "内容をユーザーに日本語で報告し、次に何をすべきか提案してください。"
    "期限が書かれていれば必ず日付を明示する。"
    "見張りの内容に事前承認（「承認不要・実行してよい」等）が明記されていない限り、"
    "ユーザーの承認なしに返信・送信・外部への働きかけをしてはいけない（報告と提案まで）。\n"
    "この見張りは継続中です。再登録は不要。"
)


def _resolve_project_id(room_id: str) -> Optional[str]:
    try:
        from app.services.supabase_client import get_supabase_client
        r = (
            get_supabase_client().client.table("projects")
            .select("id").eq("room_id", room_id).limit(1).execute()
        )
        return r.data[0]["id"] if r.data else None
    except Exception:
        return None


def _room_busy(room_id: str) -> bool:
    """True if a turn is already running for this room — defer the follow-up so
    we never interleave with the user's live turn."""
    try:
        from app.agent.streaming_session import get_session
        s = get_session(room_id)
        if s and s.is_turn_active():
            return True
    except Exception:
        pass
    try:
        from app.agent.cli_runner import is_cli_active
        if is_cli_active(room_id):
            return True
    except Exception:
        pass
    return False


async def _wake_turn(room_id: str, user_id: str, content: str) -> Tuple[str, bool]:
    """Drive one full Dan turn in the room with a synthetic system message.

    Returns (text, landed). `landed` is False when the turn ended without a
    result — its session was stopped under it, or it errored before answering —
    so the work the wake was for did not run. (2026-09-25: a monthly watch's
    turn ended 2 seconds in with nothing done and the watch moved on a month.)"""
    from app.agent.cli_runner import process_message_cli
    from app.services import room_receiver

    # Never a follow-up into the owner's running work (2026-11-10: an hourly watch stopped 中村さん's script twice).
    current = await room_receiver.wait_turn(room_id)
    if current == "wait":
        return "", False
    if current == "receiver":
        await room_receiver.hand_over(room_id, user_id, content)
        return "", True
    project_id = _resolve_project_id(room_id)
    result = ""
    landed = False
    with room_receiver.background(room_id):
        async for _ev in process_message_cli(
            room_id=room_id,
            user_id=user_id,
            content=content,
            project_id=project_id,
            run_id=None,
            answer_shapes=True,   # the report lands in the room's chat screen
        ):
            if _ev.get("type") == "result":
                result = _ev.get("text") or result
                landed = True
            elif _ev.get("type") == "cancelled":
                landed = True   # stopped by the user: their decision, not a lost wake
            elif _ev.get("type") == "error":
                result = "作業中にエラーが発生しました: " + str(_ev.get("message") or "詳細不明")
    return result, landed


async def _wake(room_id: str, user_id: str, content: str) -> str:
    return (await _wake_turn(room_id, user_id, content))[0]


async def _defer_empty_wake(row: Dict[str, Any], kind: str, note: str, spec: Dict[str, Any]) -> bool:
    """The wake did not run. Keep the watch due again shortly rather than
    counting it as fired; after EMPTY_WAKE_LIMIT in a row, say so in the room
    and let the caller move on. Returns True when a retry was scheduled (the
    caller must not advance the watch)."""
    from app.services.followups import reschedule_watch

    count = int(spec.get("empty_wakes") or 0) + 1
    if count < EMPTY_WAKE_LIMIT:
        logger.warning("[watch] %s wake did not run room=%s (%d/%d); retrying",
                       kind, row["room_id"][:8], count, EMPTY_WAKE_LIMIT)
        await asyncio.to_thread(
            reschedule_watch, row["id"], kind, note, {**spec, "empty_wakes": count},
            datetime.now(timezone.utc) + timedelta(seconds=EMPTY_WAKE_RETRY_SECONDS))
        return True
    logger.error("[watch] %s wake did not run room=%s %d times; telling the room",
                 kind, row["room_id"][:8], count)
    try:
        from app.agent.cli_runner import _save_ai_message_sync
        await asyncio.to_thread(
            _save_ai_message_sync, row["room_id"],
            _EMPTY_WAKE_NOTICE.format(count=count, note=note[:300]))
    except Exception as e:  # noqa: BLE001
        logger.error("[watch] empty-wake notice failed room=%s: %s", row["room_id"][:8], e)
    return False


async def _fire_at(row: Dict[str, Any]) -> None:
    """One-shot wake ('at' / legacy plain-note followups)."""
    from app.services.followups import mark_status

    note = row.get("plain_note") or ""
    spec = dict(row.get("spec") or {})
    logger.info("[watch] at fires room=%s note=%r", row["room_id"][:8], note[:40])
    wake_start_iso = datetime.now(timezone.utc).isoformat()
    prompt = _SYNTH_PROMPT.format(note=note) + (_RETRY_NOTE if spec.get("empty_wakes") else "")
    landed = False
    try:
        from app.services.work_continuity import execute, key_for
        _, landed = await execute(key=key_for("followup", row["room_id"], row["id"]),
            room_id=row["room_id"], user_id=row.get("user_id") or "", prompt=prompt, source="followup")
        # Work is durable even if this turn did not run. The work dispatcher owns retries.
        landed = True
        if await _discard_no_change_report(row["room_id"], wake_start_iso):
            logger.info("[watch] at no-change (silent) room=%s", row["room_id"][:8])
    except Exception as e:  # noqa: BLE001
        logger.error("[watch] at fire failed room=%s: %s", row["room_id"], e)
    # A wake that never ran gets a bounded number of retries, then the room is
    # told; a hard error therefore cannot loop forever.
    if not landed and await _defer_empty_wake(row, "at", note, spec):
        return
    await asyncio.to_thread(mark_status, row["id"], "done")


async def _discard_no_change_report(room_id: str, since_iso: str) -> bool:
    """定期見張りの「変化なし」ターンを無言にする: 起床ターンが番兵文字列
    (WATCH_NO_CHANGE) だけを返した場合、その保存済みAIメッセージを削除して
    ユーザーに何も見せない。報告に値する内容はそのまま残る。"""
    def _do() -> bool:
        from app.services.supabase_client import get_supabase_client
        sb = get_supabase_client().client
        rows = (
            sb.table("chat_messages").select("id,content")
            .eq("room_id", room_id).eq("sender_type", "ai")
            .gte("created_at", since_iso)
            .order("created_at", desc=True).limit(3).execute().data or []
        )
        deleted_count = 0
        for m in rows:
            from app.agent.reply_text import is_silent_reply
            if is_silent_reply(m.get("content")):   # 本文が印だけの時だけ（印について話す返事は消さない）
                sb.table("chat_messages").delete().eq("id", m["id"]).execute()
                deleted_count += 1
        if deleted_count:
            # 部屋一覧のプレビューは保存時に焼き込まれるコピーなので、消した
            # 番兵文言（WATCH_NO_CHANGE）が一覧に残り続ける。実在する最新
            # メッセージで書き直す（2026-08-26 実測）。
            from app.services.chat_service import refresh_room_preview_sync
            refresh_room_preview_sync(sb, room_id)
            # 未読バッジも保存時に加算済みのコピーなので巻き戻す。これを忘れると
            # 「数字が3出てるのに開いたら何もない」が起きる（2026-08-27 実測）。
            members = (
                sb.table("chat_room_members").select("id,unread_count")
                .eq("room_id", room_id).execute().data or []
            )
            for mem in members:
                cur = mem.get("unread_count") or 0
                if cur > 0:
                    sb.table("chat_room_members").update({
                        "unread_count": max(0, cur - deleted_count),
                    }).eq("id", mem["id"]).execute()
        return deleted_count > 0

    try:
        return await asyncio.to_thread(_do)
    except Exception as e:  # noqa: BLE001
        logger.warning("[watch] discard no-change failed room=%s: %s", room_id[:8], e)
        return False


async def _fire_every(row: Dict[str, Any]) -> None:
    from app.services.followups import mark_status, reschedule_watch

    note = row.get("plain_note") or ""
    spec = dict(row.get("spec") or {})
    interval = int(spec.get("interval_seconds") or 3600)
    now = datetime.now(timezone.utc)

    logger.info("[watch] every fires room=%s note=%r", row["room_id"][:8], note[:40])
    wake_start_iso = now.isoformat()
    prompt = _EVERY_PROMPT.format(note=note) + (_RETRY_NOTE if spec.get("empty_wakes") else "")
    landed = False
    try:
        _, landed = await _wake_turn(row["room_id"], row.get("user_id") or "", prompt)
        if await _discard_no_change_report(row["room_id"], wake_start_iso):
            logger.info("[watch] every no-change (silent) room=%s", row["room_id"][:8])
    except Exception as e:  # noqa: BLE001
        logger.error("[watch] every fire failed room=%s: %s", row["room_id"], e)
    if not landed and await _defer_empty_wake(row, "every", note, spec):
        return
    spec.pop("empty_wakes", None)

    until = spec.get("until")
    if until:
        try:
            if now >= datetime.fromisoformat(until.replace("Z", "+00:00")):
                await asyncio.to_thread(mark_status, row["id"], "done")
                return
        except (ValueError, TypeError):
            pass
    spec["fire_count"] = int(spec.get("fire_count") or 0) + 1
    from app.services.followups import next_calendar_fire
    next_at = next_calendar_fire(spec, now) or (now + timedelta(seconds=interval))
    await asyncio.to_thread(reschedule_watch, row["id"], "every", note, spec, next_at)


async def _fire_mail(row: Dict[str, Any]) -> None:
    from app.services.followups import mark_status, reschedule_watch
    from app.services.mail_watch import check_mail_watch, format_mails

    note = row.get("plain_note") or ""
    spec = dict(row.get("spec") or {})
    interval = int(spec.get("interval_seconds") or 600)
    now = datetime.now(timezone.utc)

    from app.services import inbox
    if inbox.enabled() and (row.get("user_id") or "") in inbox.users():
        # The user's mail comes through the inbox, which checks every mail against this watch (what Dan waits for).
        # The watch stays as that mark; it no longer opens a mailbox of its own.
        await asyncio.to_thread(
            reschedule_watch, row["id"], "mail", note, spec, now + timedelta(days=1))
        return

    try:
        new_spec, mails = await asyncio.to_thread(check_mail_watch, spec)
        new_spec.pop("consecutive_errors", None)
    except Exception as e:  # noqa: BLE001
        errors = int(spec.get("consecutive_errors") or 0) + 1
        logger.error("[watch] mail check failed room=%s (%d/%d): %s",
                     row["room_id"][:8], errors, MAIL_ERROR_LIMIT, e)
        if errors >= MAIL_ERROR_LIMIT:
            # Persistent failure (e.g. revoked app password): surface it once,
            # then stop instead of erroring silently forever.
            try:
                await _wake(
                    row["room_id"], row.get("user_id") or "",
                    f"[システム自動再開 / メール見張りエラー] 見張り「{note}」のメール確認が"
                    f"{errors}回連続で失敗したため停止しました。最後のエラー: {e}。"
                    "ユーザーに報告し、原因（パスワード失効など）の対処を提案してください。")
            except Exception:  # noqa: BLE001
                pass
            await asyncio.to_thread(mark_status, row["id"], "done")
            return
        spec["consecutive_errors"] = errors
        await asyncio.to_thread(
            reschedule_watch, row["id"], "mail", note, spec, now + timedelta(seconds=interval))
        return

    if mails:
        # One mail wakes a room once (room_mail_once): a mail another road (the reply routing, another watch of this
        # room) already woke the room for is passed over; the watch still moves past it.
        from app.services import room_mail_once
        by = "watch:" + str(row["id"])
        taken = [m for m in mails if await asyncio.to_thread(
            room_mail_once.claim, row["room_id"], m.get("message_id") or "", by)]
        if len(taken) < len(mails):
            logger.info("[watch] mail already woke room=%s: %d of %d passed over",
                        row["room_id"][:8], len(mails) - len(taken), len(mails))
        mails = taken
    if mails:
        logger.info("[watch] mail hit room=%s count=%d", row["room_id"][:8], len(mails))
        new_spec["fire_count"] = int(new_spec.get("fire_count") or 0) + len(mails)
        landed = False
        try:
            sender = " ".join(m.get("sender") or "" for m in mails)
            others = await asyncio.to_thread(
                room_mail_once.watch_notes, row["room_id"], sender, " ".join(m.get("subject") or "" for m in mails),
                skip=row["id"])
            _, landed = await _wake_turn(
                row["room_id"], row.get("user_id") or "",
                _MAIL_PROMPT.format(note=note, mails=format_mails(mails))
                + ("\n\n" + room_mail_once.notes_block(others) if others else ""))
        except Exception as e:  # noqa: BLE001
            logger.error("[watch] mail wake failed room=%s: %s", row["room_id"], e)
        # Retrying with the spec from before the check finds the same mail again.
        if not landed:
            if await _defer_empty_wake(row, "mail", note, spec):
                return
            for m in mails:   # given up: another road may still wake the room for it
                await asyncio.to_thread(room_mail_once.release, row["room_id"], m.get("message_id") or "", by)
        new_spec.pop("empty_wakes", None)
    await asyncio.to_thread(
        reschedule_watch, row["id"], "mail", note, new_spec, now + timedelta(seconds=interval))


async def _fire_handoff(row: Dict[str, Any]) -> None:
    """One-shot wake in a freshly split room: Dan speaks first with the
    handoff memo. No no-change discard here — the first message in the new
    room is always new information."""
    from app.services.followups import mark_status

    if (row.get("spec") or {}).get("command_center"):
        from app.services.command_handoff import start
        await start(row)
        return
    note = row.get("plain_note") or ""
    logger.info("[watch] handoff fires room=%s note=%r", row["room_id"][:8], note[:40])
    spec = row.get("spec") or {}
    is_command = bool(spec.get("command_center") and spec.get("origin_project_id"))
    try:
        prompt = ("[司令塔からの作業依頼]\n" + note) if is_command else _HANDOFF_PROMPT.format(note=note)
        result, landed = await _wake_turn(row["room_id"], row.get("user_id") or "", prompt)
        if not landed and await _defer_empty_wake(row, "handoff", note, spec):
            return
        if is_command:
            from app.services.command_center import execute, report_id
            await execute({"action": "report", "project_id": spec["origin_project_id"],
                "task": (result or "作業ターンは終了しましたが、結果を取得できませんでした。作業の部屋を確認してください。")[:2800]},
                row["room_id"], row.get("user_id") or "", report_message_id=report_id(row['id']))
    except Exception as e:  # noqa: BLE001
        logger.error("[watch] handoff fire failed room=%s: %s", row["room_id"], e)
        if is_command:
            try:
                from app.services.command_center import execute, report_id
                await execute({"action": "report", "project_id": spec["origin_project_id"],
                    "task": "作業または結果の取得に失敗しました。完了は確認できていません。作業の部屋を確認してください。"},
                    row["room_id"], row.get("user_id") or "", report_message_id=report_id(row['id']))
            except Exception:
                logger.exception("[watch] command center failure report could not be saved")
    await asyncio.to_thread(mark_status, row["id"], "done")


async def _fire(row: Dict[str, Any]) -> None:
    from app.services.followups import decode_watch_row

    d = decode_watch_row(row)
    kind = d.get("kind") or "at"
    if kind == "command_report":
        from app.services.command_handoff import deliver
        await deliver(d)
    elif kind == "mail":
        await _fire_mail(d)
    elif kind == "every":
        await _fire_every(d)
    elif kind == "handoff":
        await _fire_handoff(d)
    elif kind == "reply":
        await _fire_reply(d)
    elif kind == "page":
        from app.services import feeds
        await feeds.fire(d)
    else:
        await _fire_at(d)


async def _fire_reply(row: Dict[str, Any]) -> None:
    """A reply watch reached its end without the reply (the inbox ends it when the reply comes): one quiet line, done."""
    from app.services.followups import mark_status
    spec = row.get("spec") or {}
    await asyncio.to_thread(mark_status, row["id"], "done")
    try:
        from app.services import inbox
        await inbox.say(row.get("user_id") or "", row["room_id"],
                        f"{spec.get('from') or '相手'}からの返事は期限までに来なかったので、返事待ちを終えました（{row.get('plain_note') or ''}）"[:300],
                        push=False)
    except Exception:  # noqa: BLE001
        logger.exception("[watch] reply end note failed")


BURST_QUIET = 60     # seconds: a one-shot wake waits while another one for the same room is due this soon
BURST_LIMIT = 180    # seconds: but never longer than this after it was due

_BURST_HEAD = (
    "[続けて届いた知らせ: {n}件]\n"
    "同じ部屋に、続けて{n}件の知らせが届きました。全部を読んでから動き、本人への報告は1つにまとめます。"
    "1件ごとに報告しません。\n\n"
)


def _is_one_shot(row: Dict[str, Any]) -> bool:
    from app.services.followups import decode_watch_row
    d = decode_watch_row(row)
    spec = d.get("spec") or {}
    return d.get("kind") == "at" and spec.get("engine") != "steerable_cli" and not spec.get("command_center")


def _seconds_ago(iso: str) -> float:
    import re
    text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], str(iso or "").replace("Z", "+00:00"))
    try:   # Supabase gives 1–6 fraction digits; Python 3.10's fromisoformat takes only 3 or 6
        return (datetime.now(timezone.utc) - datetime.fromisoformat(text)).total_seconds()
    except (TypeError, ValueError):
        return 0.0


async def _hold_for_burst(row: Dict[str, Any]) -> bool:
    """Put a one-shot wake back while another one for the same room is due within BURST_QUIET, so a burst of
    notices (2026-11-10: five Chatwork messages from 中村さん in five minutes) is read in one turn."""
    from app.services.followups import mark_status, pending_room_rows
    if _seconds_ago(row.get("fire_at")) > BURST_LIMIT:
        return False
    soon = (datetime.now(timezone.utc) + timedelta(seconds=BURST_QUIET)).isoformat()
    now = datetime.now(timezone.utc)
    later = [r for r in await asyncio.to_thread(pending_room_rows, row["room_id"], soon)
             if r["id"] != row["id"] and _is_one_shot(r) and _seconds_ago(r.get("fire_at")) < 0]
    if not later:
        return False
    logger.info("[watch] at held for a burst room=%s (%d more due soon)", row["room_id"][:8], len(later))
    await asyncio.to_thread(mark_status, row["id"], "pending")
    return True


async def _merge_burst(row: Dict[str, Any], raw: Dict[str, Any], cycle: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """One wake for all the one-shot wakes of this room that are due now: the others are folded into this one's note
    and closed. Returns the row to fire."""
    from app.services.followups import claim_row, decode_watch_row, encode_watch_note, mark_status, pending_room_rows
    if not _is_one_shot(raw):
        return raw
    now_iso = datetime.now(timezone.utc).isoformat()
    others = [r for r in (cycle or []) if r["id"] != raw["id"] and r["room_id"] == raw["room_id"] and _is_one_shot(r)]
    for r in await asyncio.to_thread(pending_room_rows, raw["room_id"], now_iso):
        if r["id"] != raw["id"] and _is_one_shot(r) and await asyncio.to_thread(claim_row, r["id"]):
            others.append(r)
    if not others:
        return raw
    notes = [row.get("plain_note") or ""] + [decode_watch_row(r).get("plain_note") or "" for r in others]
    body = _BURST_HEAD.format(n=len(notes)) + "\n\n".join(f"【{i}】\n{n}" for i, n in enumerate(notes, 1))
    for r in others:
        await asyncio.to_thread(mark_status, r["id"], "done")
        if cycle is not None and r in cycle:
            cycle.remove(r)
    logger.info("[watch] %d one-shot wakes merged room=%s", len(notes), raw["room_id"][:8])
    return {**raw, "note": encode_watch_note("at", body, row.get("spec") or {})}


# Wakes the poller started, room -> task. A wake is a whole Dan turn and can run for many minutes; the poller does not
# wait for it (2026-11-10: a 20-minute follow-up turn in one room held every room's watches past due, because _tick
# awaited each fire in turn). One wake per room at a time; the room's other due rows stay pending until it ends.
_inflight: Dict[str, "asyncio.Task"] = {}


def _waking_rooms() -> set:
    from app.services import room_receiver
    return {r for r, t in _inflight.items() if not t.done()} | set(room_receiver._background)


async def _fire_logged(row: Dict[str, Any]) -> None:
    try:
        await _fire(row)
    except Exception as e:  # noqa: BLE001
        logger.error("[watch] fire failed room=%s: %s", str(row.get("room_id"))[:8], e)


def _launch(row: Dict[str, Any]) -> "asyncio.Task":
    room = row["room_id"]
    task = asyncio.create_task(_fire_logged(row))
    _inflight[room] = task
    task.add_done_callback(lambda t, room=room: _inflight.pop(room, None) if _inflight.get(room) is t else None)
    return task


async def _tick() -> None:
    from app.services.followups import claim_due_followups, mark_status
    from app.services.command_job_runner import dispatch_pending

    await dispatch_pending()
    from app.services.work_continuity import dispatch as dispatch_work
    await dispatch_work()

    running = len([t for t in _inflight.values() if not t.done()])
    if running >= MAX_INFLIGHT:
        return
    rows = await asyncio.to_thread(claim_due_followups, min(MAX_PER_CYCLE, MAX_INFLIGHT - running), _waking_rooms())
    for row in list(rows):
        if row not in rows:
            continue   # folded into an earlier wake of the same room (_merge_burst)
        if row["room_id"] in _waking_rooms():
            await asyncio.to_thread(mark_status, row["id"], "pending")   # this cycle already woke the room
            continue
        from app.services.followups import decode_watch_row
        decoded = decode_watch_row(row)
        if decoded.get("kind") != "command_report" and decoded.get('spec',{}).get('engine') != 'steerable_cli':
            from app.services import room_receiver
            # The room's own check (_room_busy) cannot see a turn running in a release core; lane() can. The owner's
            # running work is not waited for: the wake goes to the room's receiver (_wake_turn / work_continuity).
            if await room_receiver.lane(row["room_id"]) == "wait":
                await asyncio.to_thread(mark_status, row["id"], "pending")
                continue
            if _is_one_shot(row) and await _hold_for_burst(decoded):
                continue
            row = await _merge_burst(decoded, row, rows)
        _launch(row)


async def poller_loop() -> None:
    from app.services.command_job_runner import recover
    await recover()
    logger.info("[watch] poller started (interval=%ss)", POLL_INTERVAL)
    while True:
        try:
            await _tick()
        except Exception as e:  # noqa: BLE001
            logger.error("[watch] tick error: %s", e)
        await asyncio.sleep(POLL_INTERVAL)


def start_poller() -> Optional["asyncio.Task"]:
    """Start the poller once. Safe to call from a FastAPI lifespan startup."""
    global _started, _task
    if _started:
        return _task
    _started = True
    _task = asyncio.create_task(poller_loop())
    return _task
