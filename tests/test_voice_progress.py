"""How the call's work goes, told without being asked (voice_progress, 2026-12-17 the owner's salon call)."""
from types import SimpleNamespace

from app.services import voice_progress as vp


def pacer(clock):
    return vp.Pacer(lambda job: job.get('title', ''), now=lambda: clock[0])


def running(events=(), **more):
    return {'id': 'j', 'state': 'running', 'title': '美容院の予約', 'events': list(events), **more}


def mark(seq, text):
    return {'seq': seq, 'kind': 'progress', 'text': text}


def test_only_facts_are_told_not_the_works_acknowledgements():
    assert vp.fact_of('【途中】了解、mihiroさんの眉毛ワックスだけで探すね') == ''
    assert vp.fact_of('【途中】いつものお店とメニューで、今日か明日に両方行けるか見てみるね。') == ''
    assert vp.fact_of('【途中】SHUNさんは今日・明日とも満席。次は指名なしの空きを見る') == 'SHUNさんは今日・明日とも満席。次は指名なしの空きを見る'
    assert vp.fact_of('前回のSHUNさんの予約を見る') == ''   # not marked for the owner


def test_facts_wait_for_the_first_seconds_and_come_together_one_update_at_a_time():
    clock = [0.0]
    p = pacer(clock)
    job = running([mark(1, '【途中】SHUNさんは今日・明日とも満席'), mark(2, '【途中】指名なしなら今日の15時が空いている')])
    p.observe(job, job['events'])
    assert p.due(job) == ''
    clock[0] = vp.FIRST_S
    assert p.due(job) == '途中経過（美容院の予約）: SHUNさんは今日・明日とも満席。指名なしなら今日の15時が空いている。'
    job['events'].append(mark(3, '【途中】mihiroさんは19日16時が最短'))
    p.observe(job, job['events'])
    clock[0] += 2
    assert p.due(job) == ''   # too soon after the last update
    clock[0] += vp.GAP_S
    assert 'mihiroさんは19日16時が最短' in p.due(job)
    assert p.due(job) == ''


def test_a_quiet_job_is_told_by_the_site_its_browser_moved_to_then_that_it_still_goes():
    clock = [0.0]
    p = pacer(clock)
    page = {'text': 'URL: https://beauty.hotpepper.jp/slnH000123/\nタイトル: SHUN 予約'}
    job = running(last_observation=page)
    p.observe(job, [])
    clock[0] = vp.QUIET_S
    assert p.due(job) == '途中経過（美容院の予約）: 今は「SHUN 予約」（beauty.hotpepper.jp）を見ている。まだ答えは出ていない。'
    clock[0] += vp.QUIET_S
    assert p.due(job) == ''   # the same site is not news
    clock[0] += vp.STILL_S
    assert p.due(job).startswith('途中経過（美容院の予約）: まだ続けている。')
    clock[0] += vp.STILL_S
    assert p.due(job)
    clock[0] += vp.STILL_S
    assert p.due(job) == ''   # said twice is enough


def test_dans_own_pages_finished_work_and_what_was_marked_before_the_call_are_not_news():
    clock = [100.0]
    p = pacer(clock)
    own = running(last_observation={'text': 'URL: http://localhost:3000/chat\nタイトル: Dan'})
    p.observe(own, [])
    clock[0] += vp.QUIET_S
    assert p.due(own) == ''
    old = running([mark(1, '【途中】昨日の分は満席')], id='old')
    p.observe(old, old['events'], catch_up=True)
    clock[0] += vp.GAP_S
    assert p.due(old) == ''
    done = running([mark(1, '【途中】空きがあった')], id='done')
    p.observe(done, done['events'])
    done['state'] = 'completed'
    p.observe(done, done['events'])
    clock[0] += vp.GAP_S
    assert p.due(done) == ''


def test_nothing_is_told_while_either_side_talks():
    now = 1000.0
    assert vp.calm(SimpleNamespace(speaking_until=0, heard_at=0, routing_until=0), now)
    assert not vp.calm(SimpleNamespace(speaking_until=now + 1, heard_at=0, routing_until=0), now)
    assert not vp.calm(SimpleNamespace(speaking_until=0, heard_at=now - .5, routing_until=0), now)
    assert not vp.calm(SimpleNamespace(speaking_until=0, heard_at=0, routing_until=now + 1), now)
