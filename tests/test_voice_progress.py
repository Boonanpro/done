"""How the call's work goes, told without being asked (voice_progress, 2026-12-17 the owner's salon call)."""
from types import SimpleNamespace

from app.services import voice_progress as vp


def pacer(clock):
    return vp.Pacer(lambda job: job.get('title', ''), now=lambda: clock[0])


def text(p, job):
    return p.due(job)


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
    assert text(p, job) == ''
    clock[0] = vp.FIRST_S
    assert text(p, job) == '途中経過（美容院の予約）: SHUNさんは今日・明日とも満席。指名なしなら今日の15時が空いている。'
    job['events'].append(mark(3, '【途中】mihiroさんは19日16時が最短'))
    p.observe(job, job['events'])
    clock[0] += 2
    assert text(p, job) == ''   # too soon after the last update
    clock[0] += vp.GAP_S
    assert 'mihiroさんは19日16時が最短' in text(p, job)
    assert text(p, job) == ''


def test_where_the_work_is_is_told_once_a_site_with_nothing_about_the_answer_not_being_there():
    # 12/17 20:38: 「今は「スマートEX」を見ている。まだ答えは出ていない。」 five times (Google Maps and スマートEX in turn)
    # came out as 「待っててね、ごめんね」. The owner (21:33): the site is worth telling, do not drop it.
    clock = [0.0]
    p = pacer(clock)
    smart = {'text': 'URL: https://smart-ex.jp/\nタイトル: スマートEX'}
    maps = {'text': 'URL: https://www.google.com/maps/place/x\nタイトル: Google マップ'}
    job = running([mark(1, '【途中】スマートEXで同じ便の予約がないかと、13号車3番C席の隣と後ろの空きを確認します。')],
                  last_observation=smart)
    p.observe(job, job['events'])
    clock[0] = vp.QUIET_S - 1
    assert text(p, job) == ''   # not yet quiet: Dan has just acknowledged it
    clock[0] = vp.STATUS_QUIET_S
    told = text(p, job)
    assert told == '途中経過（美容院の予約）: 今は「スマートEX」（smart-ex.jp）を見ている。'
    assert 'まだ' not in told
    said = [told]
    for page in (maps, smart, maps, smart, smart):
        job['last_observation'] = page
        clock[0] += 30
        said.append(text(p, job))
    said = [t for t in said if t]
    assert len(said) == 2 and 'Google マップ' in said[1]   # each site once, however often the work goes back
    for _ in range(5):
        clock[0] += 60
        assert text(p, job) == ''   # nothing new: no 「まだ続けている」


def test_what_the_work_says_it_does_is_told_once_and_a_fact_comes_first():
    clock = [0.0]
    p = pacer(clock)
    doing = {'seq': 2, 'kind': 'tool', 'text': 'progress', 'activity': '空席の画面で13号車を選んでいます'}
    job = running([doing])
    p.observe(job, job['events'])
    clock[0] = vp.STATUS_QUIET_S
    assert text(p, job) == '途中経過（美容院の予約）: 今は空席の画面で13号車を選んでいる。'
    clock[0] += 40
    assert text(p, job) == ''
    job['events'].append(mark(3, '【途中】13号車3番C席の隣は空いていた'))
    job['last_observation'] = {'text': 'URL: https://smart-ex.jp/'}
    p.observe(job, job['events'])
    clock[0] += vp.GAP_S
    assert text(p, job).endswith('13号車3番C席の隣は空いていた。')   # a fact, not the site


def test_dans_own_screens_are_not_a_site():
    assert vp.site_of({'last_observation': {'text': 'URL: https://dan.paina.info/preview/x'}}) == ('', '')
    assert vp.site_of({'last_observation': {'text': 'URL: http://localhost:3000/'}}) == ('', '')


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
    assert text(p, job) == ''
    clock[0] += vp.GAP_S
    assert '13号車3番C席' in text(p, job)


def test_dans_own_pages_finished_work_and_what_was_marked_before_the_call_are_not_news():
    clock = [100.0]
    p = pacer(clock)
    old = running([mark(1, '【途中】昨日の分は満席')], id='old')
    p.observe(old, old['events'], catch_up=True)
    clock[0] += vp.GAP_S
    assert text(p, old) == ''
    done = running([mark(1, '【途中】空きがあった')], id='done')
    p.observe(done, done['events'])
    done['state'] = 'completed'
    p.observe(done, done['events'])
    clock[0] += vp.GAP_S
    assert text(p, done) == ''


def test_nothing_is_told_while_either_side_talks():
    now = 1000.0
    assert vp.calm(SimpleNamespace(speaking_until=0, heard_at=0, routing_until=0), now)
    assert not vp.calm(SimpleNamespace(speaking_until=now + 1, heard_at=0, routing_until=0), now)
    assert not vp.calm(SimpleNamespace(speaking_until=0, heard_at=now - .5, routing_until=0), now)
    assert not vp.calm(SimpleNamespace(speaking_until=0, heard_at=0, routing_until=now + 1), now)


def test_an_empty_page_title_is_not_read_from_the_next_line():
    """12/18 test call: 「今は「画面の本文:」（shinkansen2.jr-central.co.jp）を見ている」 was said as the site's name."""
    from app.services.voice_progress import site_of
    job = {'last_observation': {'text': 'URL: https://shinkansen2.jr-central.co.jp/RSV_P/\nタイトル:\n画面の本文:\nスマートEX'}}
    assert site_of(job) == ('shinkansen2.jr-central.co.jp', 'shinkansen2.jr-central.co.jp')


def test_where_the_work_is_waits_for_the_whole_call_to_be_quiet():
    """12/18 12:28: 21 of Dan's 23 turns in ten minutes came from updates. The same day, giving where the work is
    silently (thinking) still had Dan speak within a second of each of five. So it is given only after the whole call
    has been quiet for STATUS_QUIET_S: no update about any job, and nobody speaking."""
    clock = [0.0]
    p = pacer(clock)
    page = lambda host: {'text': f'URL: https://{host}/x\nタイトル: {host}'}
    salon = running(last_observation=page('beauty.hotpepper.jp'))
    esim = running(id='k', title='eSIM', last_observation=page('item.rakuten.co.jp'))
    for job in (salon, esim):
        p.observe(job, job['events'])
    clock[0] = vp.STATUS_QUIET_S
    assert p.due(salon, idle=5) == ''   # the owner spoke five seconds ago
    assert 'hotpepper' in p.due(salon, idle=vp.STATUS_QUIET_S)
    assert p.due(esim, idle=vp.STATUS_QUIET_S) == ''   # one place at a time across the call
    clock[0] += vp.STATUS_QUIET_S
    assert 'rakuten' in p.due(esim, idle=vp.STATUS_QUIET_S)
    salon['events'].append(mark(1, '【途中】SHUNさんは22日14時が空いている'))
    p.observe(salon, salon['events'])
    clock[0] += vp.GAP_S
    assert 'SHUNさんは22日14時' in p.due(salon, idle=1)   # a fact does not wait for a quiet call


def test_after_the_owner_asks_for_quiet_nothing_on_the_way_is_given_until_he_speaks_again():
    """12/18 12:36:30 「うるさい」, Dan 「黙ってるね」, and six seconds later an update had him talking again."""
    quiet = SimpleNamespace(history=[{'role': 'user', 'text': 'ちょっとうるさい'}, {'role': 'assistant', 'text': '黙ってるね'}])
    assert vp.hushed(quiet)
    quiet.history.append({'role': 'user', 'text': '美容院どうなった？'})
    assert not vp.hushed(quiet)
    assert not vp.hushed(SimpleNamespace(history=[{'role': 'user', 'text': '眉毛も予約して'}]))
    clock = [0.0]
    p = pacer(clock)
    job = running([mark(1, '【途中】SHUNさんは22日14時が空いている')])
    p.observe(job, job['events'])
    clock[0] = vp.FIRST_S
    assert p.due(job, hush=True) == ''
    assert 'SHUNさん' in p.due(job)
