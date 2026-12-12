"""Identify the current send request for routing only. Never grant permission."""

import re

from app.services import command_job_state as jobs


def wants_send(words):
    # This is a destination hint, never evidence of authorization. Use the last
    # answer, not a quoted question or a transcript appended to the handoff.
    text = re.sub(r"\s+", "", words.split("本人の答え:")[-1])
    if re.search(
        r"送(?:信)?(?:らない|しない|るな|しなくて|らず)|送るの[はを]?(?:待|やめ)|保留|取り消|送って(?:ない|ほしくない|いい[？?])",
        text,
    ):
        return False
    return bool(
        re.search(
            r"(?:送って(?:おいて)?|送っといて|送れ|送信して(?:おいて)?|送信しろ|送信しといて|送信お願い|返信して|送付して)"
            r"(?:ください|下さい|くれ|します)?(?:よ|ね|や|って)?[。！!、,.]*$",
            text,
        )
    )


def words_for(row):
    text = (row.get("draft_context") or {}).get("instruction") or row.get("task") or ""
    if text.startswith("通話で残った依頼の候補"):
        text = text.partition("\n")[2].split("まず本人")[0]
    return text.split("\n\n通話のここまで")[0].split("参考の直前会話")[0].strip()


def send_jobs(rows, session):
    return [
        j
        for j in rows
        if j.get("from_call")
        and j.get("state") not in jobs.TERMINAL
        and (j.get("draft_context") or {}).get("session") == session
        and (j.get("call_send") or wants_send(words_for(j)))
    ]
