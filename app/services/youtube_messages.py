"""One foreground Google Messages preview during a YouTube phone check.

Opt-in per paired phone. No notification access, unlocking, inbox navigation,
background listener or upload. Switching apps ends this attempt. Only an
in-memory change marker survives the request click, never message contents.
"""

import asyncio
import os
import re
import time
from urllib.parse import urlsplit

from app.services import phone_control

MESSAGES = "com.google.android.apps.messaging"
_attempt = None
TTL = 100


def verify_url(url):
    if not isinstance(url, str):
        return False
    target = urlsplit(url)
    return (
        target.scheme == "https"
        and target.netloc in ("youtube.com", "www.youtube.com")
        and target.path.rstrip("/") == "/verify"
    )


def _scope():
    return (
        os.getenv("DAN_COMMAND_JOB_ID"),
        os.getenv("DAN_BROWSER_ROOM"),
        os.getenv("DAN_SESSION_ID"),
        os.getenv("DAN_USER_ID"),
    )


def preview(serial):
    # The owner sometimes attaches the phone to a second local device server.
    for endpoint in (5037, 5039):
        try:
            parts = phone_control.foreground_parts(serial, endpoint, MESSAGES)
        except Exception:
            continue
        if not parts:
            continue
        if not any(rid == "conversation_name" for rid, _ in parts):
            return None
        sender = None
        matches = []
        for index, (rid, text) in enumerate(parts):
            if rid == "conversation_name":
                sender = text
            elif rid == "conversation_snippet":
                if sender in ("Google", "YouTube") and "youtube" in text.lower():
                    # Do not turn an older thread that scrolled into view into a new arrival.
                    stamp = next(
                        (
                            value
                            for key, value in parts[index + 1 : index + 3]
                            if key == "conversation_timestamp"
                        ),
                        "",
                    )
                    matches.append((text, stamp))
                sender = None
        if len(matches) > 1:
            return None
        return matches[0] if matches else ("", "")
    return None


def youtube_code(text):
    match = re.fullmatch(
        r"(?:お客様の\s*)?YouTube\s*(?:の\s*)?確認コードは\s*([0-9]{6})\s*です[。.]?"
        r"|(?:Your\s+)?YouTube verification code is[: ]+([0-9]{6})[.]?",
        text,
        flags=re.IGNORECASE,
    )
    return (match[1] or match[2]) if match else None


async def prepare(page, serial):
    """Prepare only an explicitly requested foreground read before dispatch."""
    global _attempt
    _attempt = None
    if not isinstance(serial, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{4,64}", serial):
        return
    try:
        from app.services import work_locks

        owner = work_locks.current_owner()
        if owner and await asyncio.to_thread(
            work_locks.acquire, "device:phone", owner, "YouTubeの電話確認", limit=0
        ):
            return
        if not verify_url(page.url) or not await page.evaluate("""() =>
            Array.from(document.querySelectorAll('input')).some(e =>
              e.getClientRects().length && e.value.replace(/\\D/g,'').length >= 9 &&
              ['tel','text','number'].includes(e.type))"""):
            return
        previous = await asyncio.wait_for(asyncio.to_thread(preview, serial), 3)
        if previous is not None:
            _attempt = (serial, time.monotonic(), hash(previous[0]), _scope())
            return True
    except Exception:
        return


async def wait(page, url, sms_wait, timeout):
    """Use at most one new message for the same verification and leave ordinary SMS intact."""
    global _attempt
    attempt, _attempt = _attempt, None
    if not attempt or not verify_url(url) or attempt[3] != _scope():
        return await sms_wait
    serial, start, previous, _ = attempt
    until = min(start + TTL, time.monotonic() + timeout)
    sms = asyncio.create_task(sms_wait)
    try:
        while time.monotonic() < until and page.url == url:
            if sms.done():
                return sms.result()
            try:
                current = await asyncio.wait_for(asyncio.to_thread(preview, serial), 3)
            except asyncio.TimeoutError:
                break
            if current is None:
                break
            text, stamp = current
            if text and hash(text) != previous:
                if not re.fullmatch(
                    r"今|たった今|[01]\s*分(?:前)?|now|just now|1 min(?: ago)?",
                    stamp,
                    re.I,
                ):
                    break
                code = youtube_code(text)
                if code and time.monotonic() < until and page.url == url:
                    return sms.result() if sms.done() and sms.result() else code
                break
            await asyncio.wait(
                {sms}, timeout=min(1.5, max(0, until - time.monotonic()))
            )
        return await sms
    finally:
        if not sms.done():
            sms.cancel()
            await asyncio.gather(sms, return_exceptions=True)
