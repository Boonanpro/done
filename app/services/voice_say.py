"""The one place that gives the call's speech model anything while the call runs (2026-11-07, the owner).

Why: the speech model talks about whatever it is given, silent context (thinking) and commentary alike. In the owner's
12:22 call the state of the work, given silently every few seconds as 「作業「…」の今（12:25:07）: …」, came out in three
unrelated replies (「今の時刻は12時25分7秒です」, the last one to 「電話切れ」); on 11/6 21:33 it was 「今、午後九時三十四分に
依頼内容を確認しています」. From 10/31 each fix had added one more place that pushed something into the call. The owner:
渡されたものは全部読んじゃうのは弱点ではなくそういう仕様。逆手に取って設計すればいい.

So only what is fine to be said as it is gets given, of the kinds below, and only from here. Everything else (what the
work is doing step by step, the clock, a report's full text, page addresses) is not given: the speech model reads it
through its backend when it wants it (voice_router: 'status' reads the work and its full results, 'clock' the time).
How the speech model words and times what it is given is its own (voice_plain); nothing here tells it what to say.
"""
import asyncio
import contextvars
import re
import sys
import time

# Who gave the speech model what it is about to say (2026-12-15 the owner: どこが何を渡して、Live はそれを読み上げてるのか
# 自分の言葉で喋ってるのか見えるように). The call's send records each given text with this (voice_sideband._run).
GIVER = contextvars.ContextVar('voice_giver', default=None)

KINDS = {
    'answer': 'the answer to what the speech model handed to the backend',
    'started': 'work began for what the speech model handed over (said only before Dan has acknowledged it himself)',
    'result': 'a piece of the call\'s work finished',
    'note': 'something the work wanted the owner to know on the way (voice_router.CALL_JOB_NOTE)',
    'problem': 'the work or the backend failed',
    'question': 'the work needs the owner to decide or answer',
    'summon': 'why Dan called the owner',
    'chat': 'what the owner sent to the room\'s chat during the call',
    'touch': 'what the owner pressed on the call\'s screen (a pin, a photo card, a frame; 2026-11-12)',
    'heard': 'the owner\'s own words the speech model did not hear itself (a whisper the server heard, voice_whisper)',
}
# Nothing is given while the owner is speaking: what is given is said at once, over his words. On 11/16 11:18 the answer to
# a delegation made 4 s into 「2本目の編集も始めたいですね」 was given while he went on talking (the owner: 話し終わる前に
# 割り込まない). The call (voice_sideband) puts `owner_speaking` on its send; it is held until he has been quiet a moment.
HOLD_MAX_S = 15.0
SHORT = 300    # one append is limited to 500 tokens; Japanese runs at about a token a character
LONG = 1200    # an answer to the owner's own question may say more, in several appends
LONG_KINDS = ('answer', 'chat')
CODE_KINDS = ('summon', 'question', 'answer')
# A number read digit by digit: a code, not an amount. 「802227」 went in whole and was said 「8、0、2、2、7」 (11/7 12:23).
CODE = re.compile(r'(?<![\d,.¥$＄/:-])(\d{4,8})(?![\d,.:/-]|\s*(?:円|年|月|日|時|分|秒|件|人|枚|個|回|歳|万|千|億|%|％|km|ｍ|m|g|kg|mm|cm|kcal|ml|h))')
SECONDS_CLOCK = re.compile(r'[（(]?\d{1,2}:\d{2}:\d{2}[）)]?')
# A place in a video, 「0:55.8」 or 「0:47」: said 「五五点ハチ」 on 11/17 (the editor's call). Read as 「55秒」 / 「3分47秒」.
# A time of day (14:05) has neither the leading 0: nor tenths, and is left as it is.
VIDEO_TIME = re.compile(r'(?<![\d:])(\d{1,2}):(\d{2})(\.\d+)?(?![\d:])')


def video_time(match):
    minutes, seconds, tenths = int(match.group(1)), int(match.group(2)), match.group(3)
    if not tenths and minutes != 0:
        return match.group(0)
    return f'{seconds}秒' if minutes == 0 else f'{minutes}分{seconds}秒'


def spaced_digits(match):
    digits = match.group(1)
    return '・'.join(digits) + f'（{len(digits)}桁）'


def site_of(url):
    from urllib.parse import urlparse
    host = urlparse(url if '://' in url else 'https://' + url).hostname or ''
    return host.removeprefix('www.') or 'ページ'


def speakable(kind, text):
    """The text as it may be said: no page addresses, no clock to the second, no thousands separators, codes digit by
    digit, and not longer than the kind allows (the first sentences of a long one)."""
    from app.services.voice_lookup import unspoken_urls
    from app.services.voice_lookup import URL_TEXT
    text = ' '.join(str(text or '').split())
    text = re.sub(r'\[([^\]]+)\]\((?:https?://|/)[^)\s]*\)', r'\1', text)   # 「[25番線発](https://…)」 left its brackets (12/17)
    if kind == 'chat':   # what the owner sent: Dan knows a link came and from where, and does not read it out
        text = URL_TEXT.sub(lambda m: f'（{site_of(m.group(0))}のリンク）', text)
    text = unspoken_urls(text)
    text = SECONDS_CLOCK.sub('', text)
    text = VIDEO_TIME.sub(video_time, text)
    text = re.sub(r'(?<=\d),(?=\d{3})', '', text)   # 14,320円 was read as 「十四、三百二十円」 (2026-09-22)
    if kind in CODE_KINDS:
        text = CODE.sub(spaced_digits, text)
    limit = LONG if kind in LONG_KINDS else SHORT
    if len(text) > limit:
        sentences = re.split(r'(?<=[。！？!?])', text)
        kept = ''
        for s in sentences:
            if len(kept) + len(s) > limit: break
            kept += s
        text = kept or text[:limit]
    return text.strip()


def pieces(text, size=SHORT):
    while text:
        cut = len(text) if len(text) <= size else max(text.rfind('。', 0, size) + 1, text.rfind('、', 0, size) + 1) or size
        yield text[:cut]
        text = text[cut:].lstrip()


async def say(send, kind, text, record=None, delegation_id=None, quiet=False, *, verbatim=False):
    """Give the speech model one thing of a known kind. `quiet`: the answer to a delegation after Dan has already
    acknowledged it (the API asks him to by itself after voice_router.ACK_DELAY_MS) goes in as thinking, so he does not
    say 「調べるね」 and then 「調べ始めた」; it is still a sentence that may be said. Returns what was given."""
    if kind not in KINDS:
        raise ValueError(f'not a kind the call is given: {kind}')
    if verbatim:
        # The typed owner turn may contain a URL, an exact timestamp or >300 characters.
        said = text
    else:
        try:
            from app.services.voice_furigana import annotate
            text = annotate(text)
        except Exception:
            pass
        said = speakable(kind, text)
    speaking = getattr(send, 'owner_speaking', None)
    if callable(speaking):
        held = time.monotonic()
        while speaking() and time.monotonic() - held < HOLD_MAX_S:
            await asyncio.sleep(.1)
        if record is not None and time.monotonic() - held > .15:
            record('call_given_held', kind=kind, ms=round((time.monotonic() - held) * 1000))
    channel = 'session.thinking.append' if quiet else 'session.commentary.append'
    if verbatim:
        parts = [said[i:i+SHORT] for i in range(0, len(said), SHORT)]
    else:
        parts = list(pieces(said)) or ([''] if delegation_id else [])   # answer even an empty delegation
    token = GIVER.set({'kind': kind, 'by': sys._getframe(1).f_code.co_name})
    try:
        for part in parts:
            await send({'type': channel, 'event_id': f'dan-{time.time_ns()}', 'delegation_id': delegation_id, 'content': part})
    finally:
        GIVER.reset(token)
    if record is not None and parts:
        record('call_given', kind=kind, chars=len(said), quiet=bool(quiet), **({'delegation': True} if delegation_id else {}))
    return said
