"""機械照合で確実に当たらなかった受信を、内容判定(LLM)で振り分ける漏れ拾い層。

email_poller が通知や部屋の起動の前に呼ぶ。
ダンが本文を読んで判断する:
  - existing: 既存のどれかのチャットの件 → そのルームに紐づけて返信案(reply)
  - new:      全くの新規の用件        → ルーム非紐づけの返信案(フォームと同じ扱い)
  - ignore:   メルマガ/自動通知/対応不要 → 提案を作らない(inboxに残るだけ)

弱い機械一致(送信者+直近)があっても、内容判定の結論を優先する（別件の取り違え防止）。
判定失敗は未処理のまま次回に回す。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

from app.services.external_message_routing import _extract_email, _pick

logger = logging.getLogger(__name__)

_CANDIDATE_LIMIT = 15
_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def _recent_rooms(user_id):
    from app.services.inbox import _recent_rooms as projects
    return [{"id": r["room_id"], "name": r["title"]} for r in projects(user_id)]


def _parse_json(raw: Optional[str]) -> Optional[dict]:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        m = _JSON_RE.search(raw)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return None
    return None


def _classify(detected_message: dict, rooms: list[dict], weak_room_id: Optional[str]) -> Optional[dict]:
    """run_oneshot_cli で分類。{"decision","room_index","reason"} を返す。"""
    try:
        from app.agent.cli_runner import run_oneshot_cli
    except Exception:
        return None

    from app.services import inbox, prompt_store, user_prefs

    user_id = detected_message["user_id"]
    sender_info = detected_message.get("sender_info") or {}
    watches = inbox._mail_watches(user_id)
    # A sender alone may also send unrelated bulk announcements.
    watch = inbox.watch_hit(detected_message, watches)
    context = {
        "preferences": [row["text"] for row in user_prefs.items(user_id, ("連絡", "全般"))],
        "watch": watch,
        "rooms": [dict(index=i, name=r.get("name"), preview=(r.get("last_message_preview") or "")[:60])
                  for i, r in enumerate(rooms, 1)],
        "related_room_index": next((i for i, room in enumerate(rooms, 1) if room["id"] == weak_room_id), None),
        "message": {"from": _pick(sender_info.get("from"), sender_info.get("email")),
                    "subject": detected_message.get("subject"), "body": (detected_message.get("content") or "")[:5000]},
    }
    prompt = prompt_store.text("work/inbound-notification") + "\n" + json.dumps(context, ensure_ascii=False)
    raw = run_oneshot_cli(prompt, "sonnet", 90)
    data = _parse_json(raw)
    if not isinstance(data, dict) or type(data.get("show")) is not bool or type(data.get("reply")) is not bool:
        return None
    index = data.get("room_index")
    if not data["show"]:
        decision = "ignore"
    elif not data["reply"]:
        decision = "notify"
    elif type(index) is int and 1 <= index <= len(rooms):
        decision = "existing"
    else:
        decision = "new"
    return {"decision": decision, "room_index": index, "reason": data.get("reason", "")}


async def classify_and_route(
    detected_message: dict[str, Any],
    svc,
    weak_match=None,
) -> Optional[dict[str, Any]]:
    """Return the routing outcome, or None for an ignored item. Classification errors are retried by the poller."""
    import asyncio

    channel = str(detected_message.get("source") or "").lower()
    if channel not in ("gmail", "email", "icloud"):
        return None  # メール以外は内容判定の対象外（今は）

    sb = svc.supabase
    weak_room_id = weak_match.route["origin_room_id"] if weak_match else None
    from app.services.inbound_wakeup import docs_comment_file, take_docs_comment_notice
    if docs_comment_file(detected_message):
        if await asyncio.to_thread(take_docs_comment_notice, detected_message, weak_room_id):
            return None  # The document handles its own comments.
    rooms = await asyncio.to_thread(_recent_rooms, detected_message["user_id"])

    data = await asyncio.to_thread(_classify, detected_message, rooms, weak_room_id)

    if data is None:
        raise RuntimeError("Inbound notification decision unavailable")

    decision = data["decision"]
    if decision == "ignore":
        logger.info("[content-route] ignore: %s", data.get("reason"))
        return None

    from app.services.external_message_routing import STRONG_REASONS
    if weak_match and weak_match.reason in STRONG_REASONS and decision in ("new", "existing"):
        return await svc.apply_match(detected_message, weak_match)

    # 既存ルーム解決
    room_id = None
    if decision == "existing":
        idx = data.get("room_index")
        if isinstance(idx, int) and 1 <= idx <= len(rooms):
            room_id = rooms[idx - 1]["id"]
        elif weak_room_id:
            room_id = weak_room_id
        else:
            decision = "new"  # 番号不正なら新規扱い

    # 既存案件のルームが特定できたら、通知タブではなくそのルームでダンを起動する。
    # 草案は wake されたダンがルーム文脈込みで自分で書くので、ここでは作らない。
    if decision == "notify" and weak_room_id:
        room_id = weak_room_id
    if decision == "new" or (decision == "notify" and not room_id):
        from app.services.inbox import home_room
        room_id = await home_room(detected_message["user_id"])
    if decision in ("existing", "new") and room_id:
        try:
            from app.services.inbound_wakeup import schedule_room_wakeup
            woke = schedule_room_wakeup(detected_message, room_id, reason=f"content:{decision}")
        except Exception:
            logger.exception("[content-route] room wakeup scheduling failed")
            woke = False
        if woke:
            now = datetime.now(timezone.utc).isoformat()
            pr = {**(detected_message.get("processing_result") or {}),
                  "routing_attempted": True,
                  "content_decision": decision,
                  "content_reason": data.get("reason"),
                  "wakeup": True}

            def _mark_woken():
                return sb.table("detected_messages").update({
                    "processing_result": pr,
                    "routed_at": now,
                    "routed_room_id": room_id,
                    "routing_reason": f"content:{decision}",
                }).eq("id", detected_message["id"]).execute()

            await asyncio.to_thread(_mark_woken)
            logger.info("[content-route] decision=%s room=%s (room wakeup)", decision, room_id)
            return {"decision": decision, "room_id": room_id, "proposal": None, "wakeup": True}
        if decision == "new":
            raise RuntimeError("Could not queue actionable mail in home room")
        # wake できなければ従来の提案フローに落ちる

    # 概要（reply の場合は返信草案も）を生成
    sender_info = detected_message.get("sender_info") or {}
    sender = _pick(sender_info.get("from"), sender_info.get("email"), "不明")
    sender_email = _extract_email(sender) or _pick(sender_info.get("email"))
    subject = detected_message.get("subject") or "(件名なし)"
    body = detected_message.get("content") or ""
    summary, draft = await svc._draft_email_reply(sender, subject, body, detected_message.get("user_id"))

    if decision == "notify":
        # 返信不要だが知らせるべき重要情報 → 通知のみ（返信案なし）
        logger.info("[content-route] notify: %s", data.get("reason"))
        from app.services.inbox import say
        import uuid
        line = summary or f'{sender}から「{subject}」の連絡が届きました。'
        message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'dan:mail-notice:' + detected_message['id']))
        posted = await say(detected_message['user_id'], room_id, line, message_id=message_id)
        if posted:
            await asyncio.to_thread(lambda: sb.table("detected_messages").update({
                "routed_room_id": room_id, "routed_at": datetime.now(timezone.utc).isoformat(),
                "routing_reason": "content:notify",
                "processing_result": {**(detected_message.get("processing_result") or {}), "routing_attempted": True}
            }).eq("id", detected_message["id"]).execute())
            return {"decision": "notify", "room_id": room_id, "proposal": None}
        title = "確認してください"
        content = summary or f"{sender} から「{subject}」のメールが届いています。"
        action_data = {
            "action": "inbound_notify",
            "summary": summary,
            "from_sender": sender,
            "original_body": body[:2000],
            "detected_message_id": detected_message["id"],
            "routing_reason": "content:notify",
        }
        ptype = "notify"
    elif not sender_email or not draft:
        logger.info("[content-route] 返信先メール無し or 草案失敗 → 通知のみ")
        title = "対応してください"
        content = f"差出人: {sender}\n件名: {subject}\n\n{body[:1200]}"
        action_data = {
            "action": "inbound_email_no_reply",
            "summary": summary,
            "from_sender": sender,
            "detected_message_id": detected_message["id"],
        }
        ptype = "action"
    else:
        reply_subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"
        title = "返信しますか？"
        content = draft
        action_data = {
            "action": "send_email_reply",
            "channel": "email",
            "to": sender_email,
            "subject": reply_subject,
            "summary": summary,
            "from_sender": sender,
            "original_body": body[:2000],
            "detected_message_id": detected_message["id"],
            "routing_reason": f"content:{decision}",
        }
        ptype = "reply"

    def _insert():
        row = {
            "user_id": detected_message["user_id"],
            "type": ptype,
            "title": title,
            "content": content,
            "status": "pending",
            "action_data": action_data,
        }
        if room_id:
            row["source_room_id"] = room_id
        return sb.table("dan_proposals").insert(row).execute()

    result = await asyncio.to_thread(_insert)
    proposal = result.data[0] if result.data else None

    # detected_messages を routed として印付け（再処理防止）
    now = datetime.now(timezone.utc).isoformat()
    pr = {**(detected_message.get("processing_result") or {}),
          "routing_attempted": True,
          "content_decision": decision,
          "content_reason": data.get("reason")}
    upd = {"processing_result": pr, "routed_at": now}
    if room_id:
        upd["routed_room_id"] = room_id
        upd["routing_reason"] = f"content:{decision}"

    def _mark():
        return sb.table("detected_messages").update(upd).eq("id", detected_message["id"]).execute()

    await asyncio.to_thread(_mark)
    logger.info("[content-route] decision=%s room=%s proposal=%s", decision, room_id, bool(proposal))
    return {"decision": decision, "room_id": room_id, "proposal": proposal}
