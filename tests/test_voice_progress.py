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


def test_with_no_new_fact_nothing_is_said_not_the_site_nor_that_it_still_goes():
    # 12/17 20:38: 「今は「スマートEX」を見ている。まだ答えは出ていない。」 five times came out as 「待っててね、ごめんね」
    clock = [0.0]
    p = pacer(clock)
    page = {'text': 'URL: https://smart-ex.jp/\nタイトル: スマートEX'}
    job = running([mark(1, '【途中】スマートEXで同じ便の予約がないかと、13号車3番C席の隣と後ろの空きを確認します。'),
                   mark(2, '【途中】今は13号車3番C席を6480円で購入し、乗車用のモバイルSuicaを確認している。')],
                  last_observation=page)
    p.observe(job, job['events'])
    for _ in range(10):
        clock[0] += 30
        assert p.due(job) == ''


def test_what_the_work_will_do_next_is_said_only_with_what_it_found():
    assert vp.fact_of('【途中】今は新幹線の空席と撮影場所までの経路を確認している。') == ''
    assert vp.fact_of('【途中】スマートEXで6480円の予約が完了しました。予約一覧でモバイルSuicaを確認します。')
    assert vp.fact_of('【途中】同じ便の予約はなく、3番B席と2番C席はどちらも空いていました。')


def test_a_result_given_holds_the_next_update():
    # 12/17 20:51: a result and an update in the same second were said as one long 「ごめんね、待っててね」
    clock = [100.0]
    p = pacer(clock)
    job = running([mark(1, '【途中】13号車3番C席の隣と真後ろは空いていた')])
    p.observe(job, job['events'])
    clock[0] += vp.FIRST_S
    p.told()
    assert p.due(job) == ''
    clock[0] += vp.GAP_S
    assert '13号車3番C席' in p.due(job)


def test_dans_own_pages_finished_work_and_what_was_marked_before_the_call_are_not_news():
    clock = [100.0]
    p = pacer(clock)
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
