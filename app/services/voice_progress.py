"""How the call's work goes, told without being asked (2026-12-17, the owner).

Why: in the owner's salon call of 12/17 11:17 the speech model was given what the work wrote for him on the way (【途中】)
the moment it was written, as the work wrote it: 「了解、mihiroさんの眉毛ワックスだけで探すね」 came right after Dan's own
「うん、探すね」, and 「いつものお店とメニューで、今日か明日に両方行けるか見てみるね」 repeated what he had just said. Then for
almost three minutes (11:18:52 -> 11:21:45) nothing was said at all while the work had the salon's booking site open. The
owner: ChatGPT's voice says 「今○○を見てるところだよ」「ここまで分かったよ。次に○○を調べてるからもうちょっと待ってね」
by itself, without being asked, and that is what makes it good. Answering only 「どう？」 is not enough.

So the call is given facts about the work, never lines (the speech model says them in its own words; live-delegation:
"Send an update when something useful changes: a step finishes, a delay matters"), and this decides when:
- what the work marked for the owner (【途中】: a fact found, what it looks at next), held until the conversation is quiet,
  several put together, at most one update every GAP_S across the call's work, none in the first FIRST_S of a job
  (Dan has just acknowledged it himself), and none that is only an acknowledgement (「了解」「探すね」);
- with nothing marked for QUIET_S, the site the work's browser moved to (read from the tool layer, voice_parts), once a
  site, or what the work said it is doing now (its own status line, the tool layer's 'activity'), once each;
- with nothing told for STILL_S, that it is still going and what it does, at most STILL_TIMES a job.
A job that has finished is not told about on the way: its result follows (voice_sideband.job_feed).
"""
import re
import time

FINDING = '【途中】'
FIRST_S = 6.0       # GPT-Live has just said its own 「見てみるね」
GAP_S = 10.0        # between two updates of the call's work (FLINTERS: 3 s or more, 1-2 lines)
CALM_S = 1.5        # after the last words of either side
QUIET_S = 20.0      # nothing marked or told for this long: where the work is now may be told
STILL_S = 45.0      # nothing told about a running job for this long: that it is still going
STILL_TIMES = 2
FACTS = 2           # facts put together into one update
ACK_ONLY = re.compile(r'^(?:了解|りょうかい|わかった|分かった|OK|オッケー|はい|うん|承知)[、。!！,\s]')
PROMISE = re.compile(r'(?:するね|見るね|探すね|調べるね|確認するね|みるね|しておくね|やるね)[。!！]?$')
RUNNING = ('queued', 'running')


def fact_of(text):
    """The fact of a line the work marked for the owner, or '' for one that only acknowledges or promises."""
    text = str(text or '').strip()
    if not text.startswith(FINDING):
        return ''
    fact = (text[len(FINDING):].strip().splitlines() or [''])[0].strip()
    if not fact or ACK_ONLY.match(fact + ' ') or (PROMISE.search(fact) and not re.search(r'\d|満席|空き|空いて|見つか|分かっ|なかった|あった', fact)):
        return ''
    return fact


def site_of(job):
    """(site, how to say it) of the page the job's browser is on, from the tool layer; ('', '') when none."""
    text = str((job.get('last_observation') or {}).get('text') or '')
    url = re.search(r'URL:\s*(\S+)', text)
    if not url:
        return '', ''
    host = re.sub(r'^https?://(www\.)?([^/]+).*$', r'\2', url.group(1))
    if not host or host in ('localhost', '127.0.0.1') or host.startswith(('localhost:', '127.0.0.1:')) or host.endswith('paina.info'):
        return '', ''   # Dan's own pages and screens are not news
    title = re.search(r'タイトル:\s*([^\n]{1,60})', text)
    name = title.group(1).strip() if title else ''
    return host, f'「{name}」（{host}）' if name and name != host else host


def doing_of(job, events):
    """What the work says it is doing now, in its own status line (dan_job's progress tool, recorded as a tool event
    'progress' with its 'activity'), as a plain sentence; '' when none. The tool layer's own words for other tools
    (「メールを見ています」「コードや資料から該当箇所を探しています」) are steps, not news: replayed on the salon call they
    were said every 20 s."""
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
        self.site = ''         # the last site told
        self.doing = ''        # the last 「doing」 told
        self.still = 0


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

    def due(self, job, events=None):
        """What to tell about this job now ('' for nothing), and marks it told. The caller checks the conversation."""
        j = self.jobs.get(job['id'])
        now = self.now()
        if j is None or job.get('state') not in RUNNING or now - j.born < FIRST_S or now - self.last_told < GAP_S:
            return ''
        title = self.title_of(job)
        head = f'途中経過（{title}）: ' if title else '途中経過: '
        if j.facts:
            facts, j.facts = j.facts[-FACTS:], []
            j.told_facts.update(facts)
            text = head + '。'.join(f.rstrip('。') for f in facts) + '。'
        else:
            host, place = site_of(job)
            doing = doing_of(job, (job.get('events') or []) if events is None else events)
            quiet = now - j.marked_at >= QUIET_S and now - j.told_at >= QUIET_S
            if quiet and host and host != j.site:
                j.site = host
                text = head + f'今は{place}を見ている。まだ答えは出ていない。'
            elif quiet and doing and doing != j.doing:
                j.doing = doing
                text = head + f'今は{doing}。まだ答えは出ていない。'
            elif now - j.told_at >= STILL_S and j.still < STILL_TIMES:
                j.still += 1
                now_doing = f'{place}を見ている' if place else doing
                told = (host and host == j.site) if place else (doing and doing == j.doing)
                j.site, j.doing = host or j.site, (doing if not place else j.doing)
                text = head + 'まだ続けている。' + (f'今は{now_doing}。' if now_doing and not told else '')
            else:
                return ''
        j.told_at = self.last_told = now
        return text


def calm(dialogue, now=None):
    """Neither side is talking and nobody has just stopped."""
    if dialogue is None:
        return True
    now = time.monotonic() if now is None else now
    return (now >= getattr(dialogue, 'speaking_until', 0) + CALM_S - 1.2   # speaking_until runs 1.2 s past Dan's words
            and now - getattr(dialogue, 'heard_at', 0) >= CALM_S
            and now >= getattr(dialogue, 'routing_until', 0))
