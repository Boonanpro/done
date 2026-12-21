"""How the call's work goes, told without being asked: only when the work found something new (2026-12-17, the owner).

Why: in the owner's salon call of 12/17 11:17 the speech model was given what the work wrote for him on the way (【途中】)
the moment it was written, as the work wrote it: 「了解、mihiroさんの眉毛ワックスだけで探すね」 came right after Dan's own
「うん、探すね」. Then for almost three minutes nothing was said while the work had the salon's booking site open. The
owner: ChatGPT's voice says 「ここまで分かったよ」 by itself, without being asked. So the work's facts are told as they come
(PR1358). That first version also told, when no fact came for a while, the site the work's browser moved to, what the
work said it was doing, and 「まだ続けている」. In the owner's Shinkansen call of 12/17 20:38 that was 16 of 24 updates
(「今は「スマートEX」を見ている。まだ答えは出ていない。」5 times, the work went back and forth between Google Maps and
the booking site), and every one came out as 「もうちょっと待ってね、ごめんね、すぐ言うからね」 strung together: the same
site told again each time the work came back to it, each update ending on 「まだ答えは出ていない」, and 「まだ続けている」 with
nothing in it. The owner: 「ごめんね・待っててねって言うな」 is a patch; and then (12/17 21:33) 「見てるサイトの名前とかを共有
するのは大事だから禁止するなよ」. So where the work is (the site, what it says it does) is told again, as a fact and once:
a site once a job however often the work goes back to it, the same doing once, nothing about the answer not being there yet,
and no 「まだ続けている」.

So the call is given facts about the work, never lines (the speech model says them in its own words; live-delegation:
"Send an update when something useful changes: a step finishes, a delay matters"), and this decides when:
- what the work marked for the owner (【途中】) that holds a fact: not an acknowledgement (「了解」「探すね」), not only
  what it will look at next (「〜を確認します」);
- with nothing marked or told about the job for QUIET_S, the site the work's browser is on (read from the tool layer), once
  a site a job, or what the work says it is doing now (its own status line), once each;
- held until the conversation is quiet, several put together, at most one update every GAP_S across the call (anything
  given counts, a result too: `told`), none in the first FIRST_S of a job (Dan has just acknowledged it himself).
With nothing new, nothing is said. A job that has finished is not told about on the way: its result follows
(voice_sideband.job_feed).

Fewer updates (2026-12-18). In the owner's 12/18 12:28 call 21 of Dan's 23 turns in ten minutes came from updates,
against 6 of the owner's, four jobs running; with nothing found and nothing to ask, a turn ended on 「待っててね」 and grew
into 「ごめんね、待っててね、急ぐからね」 strung many times in one turn, and six seconds after his 「うるさい」 and Dan's
「黙ってるね」 the next update had him talking again. Giving where the work is silently (thinking, as OpenAI's delegation
guide puts background progress) was tried in a test call the same day: Dan spoke within a second of each of the five
(「今はホットペッパービューティーで…見てるところ」); the guide itself says silence is not guaranteed, and voice_say's rule
holds (what is given is said). So what is given is what may be said, and less of it:
- a new fact as it comes (GAP_S apart);
- where the work is only when the whole call has been quiet for STATUS_QUIET_S (no update, nobody speaking), one at a
  time across all jobs;
- after the owner told Dan to be quiet (HUSH), nothing on the way until he speaks again. Results, questions and failures
  are not this file's (voice_sideband.job_feed) and are said.
"""
import re
import time

FINDING = '【途中】'
FIRST_S = 6.0       # GPT-Live has just said its own 「見てみるね」
GAP_S = 10.0        # between two things given about the call's work (FLINTERS: 3 s or more, 1-2 lines)
CALM_S = 1.5        # after the last words of either side
QUIET_S = 20.0      # nothing marked or told about a job for this long: where the work is now may be told
STATUS_QUIET_S = 30.0   # and nothing given or said in the whole call for this long (12/18: one site after another)
FACTS = 2           # facts put together into one update
ACK_ONLY = re.compile(r'^(?:了解|りょうかい|わかった|分かった|OK|オッケー|はい|うん|承知)[、。!！,\s]')
PROMISE = re.compile(r'(?:するね|見るね|探すね|調べるね|確認するね|みるね|しておくね|やるね)[。!！]?$')
# A sentence about what the work will do or is doing, not what it found: 「13号車3番C席の隣と後ろの空きを確認します」
# (12/17 20:49, given alone, said as 「確認するから待っててね」).
NEXT = re.compile(r'(?:確認|調べ|探|検索|見|比べ|選|照合|開|進)[^。]{0,8}(?:します|する|しています|している|中|ます|る)$')
# A finding can be the reason for a next step in the same sentence. Require an
# assertion, not numbers, seat names or an open question like 「空きがないか」.
ASSERTED = re.compile(r'(?:ない|無い|ある|あった|なかった|ありません|ました|だった|でした|です|満席|休業|完了|見つかった)'
                      r'(?:ため|ので|から|けど|が|一方|で[、,]|[、,])')
RUNNING = ('queued', 'running')
# The owner asked Dan to be quiet (12/18 12:36:30 「うるさい」). Until he says something else, nothing about the work on
# the way is given (facts wait; results are still said).
HUSH = re.compile(r'うるさい|黙って|だまって|静かにして|しずかにして|喋らないで|しゃべらないで|話しかけないで|口を?閉じて')


def hushed(dialogue):
    """The owner's last words asked Dan to be quiet."""
    for turn in reversed(getattr(dialogue, 'history', None) or []):
        if turn.get('role') == 'user':
            return bool(HUSH.search(str(turn.get('text') or '')[-60:]))
    return False


def sentences(text):
    return [s.strip() for s in re.split(r'(?<=[。！？!?])', text) if s.strip(' 　。')]


def fact_of(text):
    """The fact of a line the work marked for the owner, or '' for one that only acknowledges, promises or says what it
    will look at next."""
    text = str(text or '').strip()
    if not text.startswith(FINDING):
        return ''
    fact = (text[len(FINDING):].strip().splitlines() or [''])[0].strip()
    if ACK_ONLY.match(fact + ' '):
        fact = ACK_ONLY.sub('', fact, count=1).strip() if ASSERTED.search(fact) else ''
    if not fact:
        return ''
    if all((NEXT.search(s.rstrip('。')) or PROMISE.search(s)) and not ASSERTED.search(s)
           for s in sentences(fact) or [fact]):
        return ''
    return fact


def site_of(job):
    """(site, how to say it) of the page the job's browser is on, from the tool layer; ('', '') when none."""
    text = str((job.get('last_observation') or {}).get('text') or '')
    url = re.search(r'URL:\s*(\S+)', text)
    if not url:
        return '', ''
    host = re.sub(r'^https?://(www\.)?([^/]+).*$', r'\2', url.group(1))
    if not host or host.startswith(('localhost', '127.0.0.1')) or host.endswith('paina.info'):
        return '', ''   # Dan's own pages and screens are not news
    title = re.search(r'タイトル:[ \t]*([^\n]{1,60})', text)   # an empty title is not the next line (12/18:「画面の本文:」)
    name = title.group(1).strip() if title else ''
    if name.endswith((':', '：')):
        name = ''
    return host, f'「{name}」（{host}）' if name and name != host else host


def doing_of(events):
    """What the work says it is doing now in its own status line (dan_job's progress tool, recorded as a tool event
    'progress' with its 'activity'), as a plain sentence; '' when none. The tool layer's own words for other tools
    (「メールを見ています」) are steps, not news."""
    for e in reversed(events):
        if e.get('kind') != 'tool' or e.get('text') != 'progress':
            continue
        activity = str(e.get('activity') or '').strip().rstrip('。')
        if activity.endswith(('ています', 'でいます')) and len(activity) <= 80:
            return activity[:-2] + 'る'
        return ''
    return ''


class Job:
    def __init__(self, born):
        self.born = born
        self.seen = 0          # the last event seq taken in
        self.facts = []        # marked by the work, not told yet
        self.told_facts = set()
        self.marked_at = born  # when the work last marked something (or began)
        self.told_at = born    # when anything about it was last told (its start counts: Dan acknowledged it)
        self.sites = set()     # sites told (20:38: Google Maps and スマートEX in turn, スマートEX told 5 times)
        self.doings = set()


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
                j.marked_at = self.now()
                fact = fact_of(e.get('text'))
                if fact and fact not in j.told_facts and fact not in j.facts:
                    j.facts.append(fact)
        if job.get('state') not in RUNNING:
            j.facts.clear()   # its result says the rest

    def told(self):
        """Something about the call's work was given now (a result): the next update waits GAP_S from here."""
        self.last_told = self.now()

    def due(self, job, events=None, hush=False, idle=None):
        """What to tell about this job now ('' for nothing), and marks it told. `hush`: the owner asked for quiet.
        `idle`: seconds since either side last spoke (None: not known). The caller checks the conversation is calm."""
        j = self.jobs.get(job['id'])
        now = self.now()
        if hush or j is None or job.get('state') not in RUNNING or now - j.born < FIRST_S or now - self.last_told < GAP_S:
            return ''
        title = self.title_of(job)
        head = f'途中経過（{title}）: ' if title else '途中経過: '
        if j.facts:
            facts, j.facts = j.facts[-FACTS:], []
            j.told_facts.update(facts)
            text = head + '。'.join(f.rstrip('。') for f in facts) + '。'
        elif (now - j.marked_at >= QUIET_S and now - j.told_at >= QUIET_S and now - self.last_told >= STATUS_QUIET_S
              and (idle is None or idle >= STATUS_QUIET_S)):
            host, place = site_of(job)
            doing = doing_of((job.get('events') or []) if events is None else events)
            if host and host not in j.sites:
                j.sites.add(host)
                text = head + f'今は{place}を見ている。'
            elif doing and doing not in j.doings:
                j.doings.add(doing)
                text = head + f'今は{doing}。'
            else:
                return ''
        else:
            return ''
        j.told_at = self.last_told = now
        return text


def idle(dialogue, now=None):
    """Seconds since either side last spoke."""
    now = time.monotonic() if now is None else now
    return now - max(getattr(dialogue, 'speaking_until', 0) - 1.2, getattr(dialogue, 'heard_at', 0))


def calm(dialogue, now=None):
    """Neither side is talking and nobody has just stopped."""
    if dialogue is None:
        return True
    now = time.monotonic() if now is None else now
    return (now >= getattr(dialogue, 'speaking_until', 0) + CALM_S - 1.2   # speaking_until runs 1.2 s past Dan's words
            and now - getattr(dialogue, 'heard_at', 0) >= CALM_S
            and now >= getattr(dialogue, 'routing_until', 0))
