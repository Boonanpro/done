"""How the call's work goes, told without being asked: only when the work found something new (2026-12-17, the owner).

Why: in the owner's salon call of 12/17 11:17 the speech model was given what the work wrote for him on the way (【途中】)
the moment it was written, as the work wrote it: 「了解、mihiroさんの眉毛ワックスだけで探すね」 came right after Dan's own
「うん、探すね」. Then for almost three minutes nothing was said while the work had the salon's booking site open. The
owner: ChatGPT's voice says 「ここまで分かったよ」 by itself, without being asked. So the work's facts are told as they come
(PR1358). That first version also told, when no fact came for a while, the site the work's browser moved to, what the
work said it was doing, and 「まだ続けている」. In the owner's Shinkansen call of 12/17 20:38 that was 16 of 24 updates
(「今は「スマートEX」を見ている。まだ答えは出ていない。」5 times, the work went back and forth between Google Maps and
the booking site), and every one came out as 「もうちょっと待ってね、ごめんね、すぐ言うからね」 strung together: an update
with no news in it gives the speech model nothing to say but the wait. The owner: 「ごめんね・待っててねって言うな」 is a
patch; tell only what is new.

So the call is given facts about the work, never lines (the speech model says them in its own words; live-delegation:
"Send an update when something useful changes: a step finishes, a delay matters"), and this decides when:
- what the work marked for the owner (【途中】) that holds a fact: not an acknowledgement (「了解」「探すね」), not only
  what it will look at next (「〜を確認します」);
- held until the conversation is quiet, several put together, at most one update every GAP_S across the call (anything
  given counts, a result too: `told`), none in the first FIRST_S of a job (Dan has just acknowledged it himself).
With no new fact nothing is said. A job that has finished is not told about on the way: its result follows
(voice_sideband.job_feed).
"""
import re
import time

FINDING = '【途中】'
FIRST_S = 6.0       # GPT-Live has just said its own 「見てみるね」
GAP_S = 10.0        # between two things given about the call's work (FLINTERS: 3 s or more, 1-2 lines)
CALM_S = 1.5        # after the last words of either side
FACTS = 2           # facts put together into one update
ACK_ONLY = re.compile(r'^(?:了解|りょうかい|わかった|分かった|OK|オッケー|はい|うん|承知)[、。!！,\s]')
PROMISE = re.compile(r'(?:するね|見るね|探すね|調べるね|確認するね|みるね|しておくね|やるね)[。!！]?$')
# A sentence about what the work will do or is doing, not what it found: 「13号車3番C席の隣と後ろの空きを確認します」
# (12/17 20:49, given alone, said as 「確認するから待っててね」).
NEXT = re.compile(r'(?:確認|調べ|探|検索|見|比べ|選|照合|開|進)[^。]{0,8}(?:します|する|しています|している|中|ます|る)$')
FOUND = re.compile(r'\d|満席|空き|空いて|見つか|分かっ|わかっ|なかった|あった|でした|だった|ました|完了|でき|無い|ない|ある|誤り|間違')
RUNNING = ('queued', 'running')


def sentences(text):
    return [s.strip() for s in re.split(r'(?<=[。！？!?])', text) if s.strip(' 　。')]


def fact_of(text):
    """The fact of a line the work marked for the owner, or '' for one that only acknowledges, promises or says what it
    will look at next."""
    text = str(text or '').strip()
    if not text.startswith(FINDING):
        return ''
    fact = (text[len(FINDING):].strip().splitlines() or [''])[0].strip()
    if not fact or ACK_ONLY.match(fact + ' '):
        return ''
    if all(NEXT.search(s.rstrip('。')) or (PROMISE.search(s) and not FOUND.search(s)) for s in sentences(fact) or [fact]):
        return ''
    return fact


class Job:
    def __init__(self, born):
        self.born = born
        self.seen = 0          # the last event seq taken in
        self.facts = []        # marked by the work, not told yet
        self.told_facts = set()


class Pacer:
    def __init__(self, title_of, now=time.monotonic):
        self.title_of = title_of
        self.now = now
        self.jobs = {}
        self.last_told = float('-inf')

    def observe(self, job, events, catch_up=False):
        """Take in a job as the feed read it (all its events; those already taken are skipped). `catch_up`: a job that
        was already running when the call began; what it marked before is not news."""
        j = self.jobs.get(job['id'])
        if j is None:
            j = self.jobs[job['id']] = Job(self.now())
            if catch_up:
                j.seen = max([e.get('seq', 0) for e in events] or [0])
        for e in events:
            seq = e.get('seq', 0)
            if seq <= j.seen:
                continue
            j.seen = seq
            if e.get('kind') == 'progress' and str(e.get('text') or '').strip().startswith(FINDING):
                fact = fact_of(e.get('text'))
                if fact and fact not in j.told_facts and fact not in j.facts:
                    j.facts.append(fact)
        if job.get('state') not in RUNNING:
            j.facts.clear()   # its result says the rest

    def told(self):
        """Something about the call's work was given now (a result): the next update waits GAP_S from here."""
        self.last_told = self.now()

    def due(self, job, events=None):
        """What to tell about this job now ('' for nothing), and marks it told. The caller checks the conversation."""
        j = self.jobs.get(job['id'])
        now = self.now()
        if (j is None or not j.facts or job.get('state') not in RUNNING or now - j.born < FIRST_S
                or now - self.last_told < GAP_S):
            return ''
        title = self.title_of(job)
        facts, j.facts = j.facts[-FACTS:], []
        j.told_facts.update(facts)
        self.last_told = now
        return (f'途中経過（{title}）: ' if title else '途中経過: ') + '。'.join(f.rstrip('。') for f in facts) + '。'


def calm(dialogue, now=None):
    """Neither side is talking and nobody has just stopped."""
    if dialogue is None:
        return True
    now = time.monotonic() if now is None else now
    return (now >= getattr(dialogue, 'speaking_until', 0) + CALM_S - 1.2   # speaking_until runs 1.2 s past Dan's words
            and now - getattr(dialogue, 'heard_at', 0) >= CALM_S
            and now >= getattr(dialogue, 'routing_until', 0))
