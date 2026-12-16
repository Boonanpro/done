"""The owner's 「切って」 ends the call even while the backend is busy (2026-11-03).

Why: in the 13:35 call the owner said 「ちょっと電話切って」 while the backend was still redoing a product page. The speech
model hands work to one backend turn at a time, so the hang-up never reached end_call; Dan said 「うん、切るね」 and then
「切れたよ」 to 「切れますか」, and the owner answered 「切れてないよ電話」. Here the server hears the owner's words itself: words
that may be a hang-up (a cheap pattern first) are judged by Jev in the conversation's context, and a request to end THIS
call ends it the way end_call does, without waiting for a separate spoken answer. Nothing is said into the call.

Switch: DAN_VOICE_HANGUP=0.
"""
import asyncio
import os
import re
import time

SETTLE_S = .7        # the owner's words settle before they are judged
QUIET_S = 2.0        # Dan's goodbye has ended when no words of his came this long (his words run a little ahead of his voice)
MAX_GOODBYE_S = 6.0  # the call closes at the latest this long after the request
# 「電話切れ」 came out at .71 with .8 needed and the call went on (11/7 12:25); a question whether it was cut, or cutting a
# video, stays under .2 (measured 11/7 with the criteria below).
ENOUGH = .7
CUE = re.compile(r'切[っらりるれろ]|きって|きる[ねよ]|電話.*(終|おわ)|通話.*(終|おわ)|終わりに|おわりに|終わろ|おわろ|バイバイ|ばいばい|またね|じゃあね|失礼します')


# Only explicit requests about this call. Leave questions, quotations and ambiguous cuts to Jev.
DIRECT = re.compile(
    r'(?:ダン|ねえ|じゃあ?|もう|はい|オッケー|おっけー|OK|ありがとう|お疲れ(?:さま)?|ちょっと|一旦|いったん|とりあえず)*'
    r'(?:この|今の)?(?:電話|通話)を?(?:切って|きって|終わらせて|終了して)(?:ください|下さい|ね)?', re.I)


def direct_request(text):
    compact = re.sub(r'[、。！!，,．.\s]', '', text)
    # Allow a trailing request after a separate clause. Don't treat quoted speech as an order.
    if re.search(r'[「」『』“”"？?]', text):
        return False
    tail = re.split(r'から(?=とりあえず|一旦|いったん|じゃあ)', compact)[-1]
    return bool(DIRECT.fullmatch(tail))


def enabled():
    return os.environ.get('DAN_VOICE_HANGUP', '1') != '0'


class HangUp:
    def __init__(self, user_id, dialogue, record, end, judge=None):
        """`end()` ends the call (marks it ending and closes it); `judge(text, turns)` -> True for a hang-up request."""
        self.user_id, self.dialogue, self.record, self.end = user_id, dialogue, record, end
        self.judge = judge or self._jev
        self._timer, self._judged, self.done = None, '', False
        self._decisions = None
        self._owner_text = ''
        self._last_delta = 0.0

    def heard(self, delta=None):
        if self.done: return
        # Input may be split across two turns by simultaneous assistant speech.
        now = time.monotonic()
        if delta is not None and now - self._last_delta < .9:
            self._owner_text = (self._owner_text + delta)[-512:]
        else:
            self._owner_text = self.latest()
        self._last_delta = now
        if self._timer is not None: self._timer.cancel()
        self._timer = asyncio.ensure_future(self._after())

    def latest(self):
        for t in reversed(self.dialogue.turns):
            if t['role'] == 'user': return t['text'].strip()
        return ''

    async def _after(self):
        text = self.latest()
        direct = direct_request(self._owner_text)
        await asyncio.sleep(.32 if direct else SETTLE_S)
        if text != self.latest(): return
        if direct and not self.done:
            self.done = True
            self.record('hangup_judged', asked=True, by='direct_request')
            await self.end()
            return
        if self.done or not text or text == self._judged or not CUE.search(text[-40:]): return
        self._judged = text
        try: asked = await self.judge(text[-200:], self.dialogue.turns[-8:])
        except Exception: asked = False
        self.record('hangup_judged', asked=bool(asked))
        if asked and not self.done:
            self.done = True
            await self.end()

    async def close(self):
        self.done = True
        if self._timer is not None: self._timer.cancel()
        if self._decisions is not None:
            try: await self._decisions.__aexit__()
            except Exception: pass

    async def _jev(self, text, turns):
        if self._decisions is None:
            from app.services.jev_decisions import Decisions
            self._decisions = Decisions(self.user_id, timeout=1.5, max_calls=40, retry_transient_after=10)
        got = await self._decisions.choose({'caller_words': text, 'conversation': [dict(t) for t in turns]}, {'hangup': {
            'type': 'choice', 'criteria': {
                'end': '本人が、今のこの通話（電話）を終えてほしい・切ってほしいと頼んでいる、または別れのあいさつで通話を終えようとしている。「電話切れ」は「電話を切れ」という命令。',
                'other': 'それ以外。文章や動画を切る・短くする話、作業を終わらせる話、通話が切れたかどうかの確認、通話を終えるかの相談、または曖昧。'},
            'instructions': '通話の文脈で、本人が今この通話を終えたいのかだけを判断する。'}})
        answer = (got.get('answers') or {}).get('hangup') or {}
        return bool(got.get('available') and answer.get('choice') == 'end' and (answer.get('probabilities') or {}).get('end', 0) >= ENOUGH)


async def after_goodbye(last_spoke, close, started=None):
    """Close once no words of Dan came for QUIET_S (his 「切るね」 is not cut off), at the latest MAX_GOODBYE_S."""
    started = time.monotonic() if started is None else started
    await asyncio.sleep(QUIET_S)
    while time.monotonic() - started < MAX_GOODBYE_S and time.monotonic() - last_spoke() < QUIET_S:
        await asyncio.sleep(.2)
    await close()
