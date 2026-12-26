"""Where a request made on a call goes, chosen by Jev from a fixed list (2026-11-05, the owner's 「進めて」).

Why: in the owner's call of 2026-11-05 0:59 (10 min 49 s) the speech model handed each request to a backend model
(gpt-6-luna, Responses delegation) that took 3-6 s a round only to pick a tool, and picked the wrong one: checking the
free slots of two salons on their booking sites went to the short web lookup, which could not do it and said 「確認できな
かった」 three times; from 1:04 to 1:09 nothing ran at all. The same request in the chat took chat Dan 1 min 54 s.
「今どういう状況？」 took a 6 s round to read a job file and was answered twice (the speech model's own 「確認してる」, then
the backend's 「まだ確認できてない」).

So the call uses client delegation (live-delegation: the application answers) and this module answers it:
- Jev chooses where the request goes from options written by where and with what the work is done (ROUTES), and, in the
  same call, what the words do to each piece of work running in the call (WORK: its status, stop, change). About 0.15 s.
- The status of the call's work is answered here from the job files and the lookups at once (status_text).
- Reading the web, a map, saved information or past records goes to the background lookup (voice_lookup).
- Work on sites, apps, Dan's artifacts or Dan itself goes to chat Dan (a parallel job of the room, engine 'make'), with
  the call's transcript, so chat Dan reads the conditions itself and nobody rewrites them.
- Messages, documents and pictures on the stage (writing and approving), and anything Jev is unsure of, go to the earlier
  backend: gpt-6-luna with the call's tools, run here (Router.luna).
Quick answers go straight to the delegation. A slow backend request releases it after Live's own acknowledgement,
and its result returns as independent commentary so the owner can keep talking.

Switch: DAN_VOICE_ROUTER=0 returns to the Responses delegation. Logged as metadata only (route, probability, times).
"""
import asyncio
from contextlib import nullcontext
from copy import copy
import json
import os
import re
import time
from app.services import prompt_store, call_flow
from app.services.call_send import send_jobs, wants_send

ACK_DELAY_MS = 800        # the longest wait the API allows before it asks the speech model for an acknowledgement itself
SETTLE_S = .35            # the owner's last words may still be arriving when the delegation is created
SETTLE_MAX_S = 1.2
CONFIDENT = .6            # below this, the request goes to Router.luna
JEV_BYTES = 22000         # Jev takes 24,000 bytes a request (jev_decisions); ten long turns of a call are 18,000
JEV_TIMEOUT_S = 2.5
JEV_CALLS = 600           # a call's Jev questions: every settled turn of the owner is one (watch_heard)
LUNA_ROUNDS = 8
LUNA_SECONDS = 90
TRANSCRIPT = '\n\n通話のここまでの文字起こし'   # the job's task head (the owner's words) is what the room's chat shows

# ROUTES: the text is ~/.dan/workspace/prompts/call/router-routes.md (seed app/prompts/seed/), read at each use (prompt_store).
TO_CHAT_DAN = ('site', 'app', 'make', 'dan', 'work')
# Jev chooses among places where the request is handled differently, not among kinds of work (2026-12-16, the owner:
# 「Jevの使い方がおかしいんじゃないの？」). Until then eight of the options (lookup, site, app, make, document, dan, message,
# other) all went to chat Dan: 「スカイダイブってChatGPTが出した機能ってどういうもの？」 split 50% between lookup and other,
# missed the 60% bar, and went to chat Dan anyway, as 「決めきれず」. They are one option now, 'work'. The old names still
# arrive from older prompt files and records and go where they went.
TO_PARALLEL = TO_CHAT_DAN + ('lookup', 'document', 'message', 'other')
TO_LUNA = ('contact', 'rooms')
# A short fact one or two searches settle goes to the lookup (DeepSeek Flash) again (2026-12-22, the owner: 「進めて」): from
# 12/16 Jev had no option for it, so 「今日の天気は」 took Astra 29 s where the lookup takes 4-7 s. What the lookup cannot settle
# it hands to Astra with what it found (voice_lookup.hand_over); a request Jev is unsure of goes to Astra as before.
TO_SEEK = ('quick',)
# Where each option of Jev's is handled is the owner's to change (2026-12-17, the owner: 「Jevの選択肢を可視化しよう。必要なら中身を
# 自分で書き換えたり挙動の調整できるようにしたい」): ~/.dan/workspace/prompts/call/router-places.md, one 「option: place」 a line.
# here = answered by the program on the Mac mini (only the options that have such an answer), seek = the short lookup
# (DeepSeek Flash, voice_lookup), luna = Router.luna, astra = the room's parallel work. An option he adds to router-routes
# goes where this file says (astra when it says nothing).
HERE = ('status', 'clock', 'calendar', 'show', 'end', 'none')
PLACES = ('here', 'seek', 'luna', 'astra')
LOCKED = {'end': ('here',), 'none': ('here',)}   # ending the call cannot wait for a model; nothing to do is done nowhere
# none (12/17): no request at all. When 'work' took every request (12/16) it took 「もしもし、聞こえてる？」 too: the ear read
# it as work at 94%, the router started work from it on its own, and the work said 「うん、聞こえてるよ」 again (4 times in
# a 4-minute test call). It starts nothing, whoever asked (12/18 below).
#
# Only Jev decides whether work starts (2026-12-18, the owner: 「ちゃんと動作するようになったなら安全策はいらない。バグの温床に
# なるし美しくない」, then 「進めて」). Until then the speech model decided too: what it delegated became work even when Jev
# said none, a promise in Dan's own words (「見てみるね」) started work, and the ear's catch (heard) started what the speech
# model had not delegated. In the test call of 12/17 run3 the speech model answered 「さっきの1軒目、駅から何分だっけ？」
# itself (「徒歩4分だよ」) and the catch started work on the same words. Now the owner's settled words reach Jev once, by
# whichever comes first: the speech model's delegation (at once), his typed words (at once) or the ear (after he and Dan
# are quiet). Jev reads the conversation and chooses; the speech model only talks.
# Since 12/21 the ear is the only door (TURN_QUIET_S): the speech model's delegation no longer hands anything.
RESERVED = ('reply', 'stop', 'change', 'new', 'other', 'editor', 'flow', 'explain', 'revise', 'lookup', 'site', 'app',
            'make', 'dan', 'document', 'message')   # names the program already gives another meaning


def default_place(key):
    return 'here' if key in HERE else 'luna' if key in TO_LUNA else 'seek' if key in TO_SEEK else 'astra' if key in TO_PARALLEL else ''


def allowed_places(key):
    return LOCKED.get(key) or (PLACES if key in HERE else ('seek', 'luna', 'astra'))


def parse_places(value):
    out = {}
    for line in str(value or '').splitlines():
        key, sep, place = line.partition(':')
        if sep and key.strip() and place.strip():
            out[key.strip()] = place.strip()
    return out


def places():
    try:
        return parse_places(prompt_store.text('call/router-places'))
    except Exception:
        return {}


def place_of(route, chosen_places=None):
    """Where Jev's option is handled now ('' for a route that is no option of Jev's, such as reply or stop:…)."""
    key = str(route or '').split(':')[0]
    if ':' in str(route or '') or key in ('reply', 'editor', 'flow', 'explain', 'revise'):
        return ''
    table = places() if chosen_places is None else chosen_places
    place = table.get(key) or default_place(key) or ('astra' if key in route_keys() else '')
    if not place:
        return ''
    return place if place in allowed_places(key) else default_place(key) or 'astra'


def route_keys():
    try:
        return list(_PROMPTS['ROUTES']())
    except Exception:
        return []
# ASK: the text is ~/.dan/workspace/prompts/call/router-ask.md (seed app/prompts/seed/), read at each use (prompt_store).
# WORK: the text is ~/.dan/workspace/prompts/call/router-work.md (seed app/prompts/seed/), read at each use (prompt_store).
# The owner's words only answer what Dan asked of him (a summons, a button to press): 「はい、押したよ」 after the LINE code
# was routed as a new site job named 「はい、押したよ」, and a second job then did the same work (11/7 12:25).
# REPLY: the text is ~/.dan/workspace/prompts/call/router-reply.md (seed app/prompts/seed/), read at each use (prompt_store).
# CALENDAR: the text is ~/.dan/workspace/prompts/call/router-calendar.md (seed app/prompts/seed/), read at each use (prompt_store).
ASKING = re.compile(r'(？|\?|くれる|ですか|でしょうか|かな|どれ|どの|合ってる|いい[？?]?$)')
# One entry (2026-12-21, the owner: 「取りこぼし防ぎの仕組みとかは結局仕組ごと消さないとバグの温床になりそう？」, then 「進めて」).
# Until then the owner's words reached Jev by two doors: the speech model's delegation and the ear's catch of the words no
# delegation took. Each door had to know what the other had handed, and in the call of 12/21 15:44 (ふるさと納税) the catch
# started a third job on 「金額含めて教えてください」 while the first job was doing exactly that. Now every settled turn of
# the owner reaches Jev from here, once, and only here: TURN_QUIET_S after his last words (typed words at once). The
# speech model's delegation starts nothing (Router.delegated); it only talks.
TURN_QUIET_S = 1.6
STARTS = ('astra', 'seek', 'luna')   # the places where something starts (here answers on the spot or does nothing)
BACKCHANNEL = re.compile(r'(?:[んうンウンー〜、。,.!！?？\s]|はい|ええ|そう|もしもし|おっけー|オッケー|なるほど|聞こえ(?:てる|ますか))')
LABEL_ABOUT = 80          # the characters of the request Jev reads for each running work (Router.running)
STARTS = ('astra', 'seek', 'luna')   # the places where something starts (here answers on the spot or does nothing)
ANSWER_CHARS = 30         # the owner's words this short, after Dan asked back, answer that question: the earlier request goes with them
LOOK_ASKED = re.compile(r'画面(?:を|も)?(?:見て|みて|見える|見えて|見ながら|確認して)|(?:これ|ここ)(?:を)?見て')
DECLINED = re.compile(r'(?:出さ|見せ|開か|要ら|いら)(?:ない|なく|ん)|出すな|開くな|じゃなく|ではなく')   # not opened before he has finished
ASKS_TO_SEE = re.compile(r'(?:出し|見せ|みせ|開い|ひらい|映し|写し|表示し)て(?:くれ(?:る|ない|ます|ません)?か?|ほしい|欲しい|ください|もらえる|もらっていい|よ|ね|みて)*[。、!?！？\s]*$')
MADE_BEFORE = re.compile(r'(?:この前|こないだ|さっき|前に|昨日|今朝|先週)|(?:作っ|出し|直し)て(?:くれた|もらった|あった|ある)|作った')
NO_LOOK = ('status', 'clock', 'reply', 'end', 'stop:')   # answered from the call's own state: nothing on the screen helps
FILLERS = re.compile(r'^(?:えっと|えーと|えー|あの|あのー|あー|なんか|ちょっと|で|じゃあ|うん|まあ|そう|ねえ|おい|ダン)[、,。\s]*')


def enabled():
    from app.services import voice_responses
    return os.environ.get('DAN_VOICE_ROUTER', '1') != '0' and voice_responses.background()


def session_delegation():
    return {'type': 'client', 'acknowledgement_delay_ms': ACK_DELAY_MS}


def label_of(text, limit=24):
    """A short name for the request, from the owner's words (said back in 「…」 by the speech model)."""
    text = spoken_text(text)
    for _ in range(4):
        text = FILLERS.sub('', text)
    text = re.split(r'(?<=[。？！?!])', text)[0].strip('、。 ')
    return (text[:limit] + '…') if len(text) > limit else text


def spoken_text(text):
    """The owner's words as one line. The transcript arrives in pieces cut inside words (「してなかったん\\nで、し\\nないと」):
    pieces are joined without a space unless both sides are Latin letters or digits, and a stray mark that opens it
    (「?、どーんな感じ」) goes. The running work of 12/21 15:44 was named 「?」 and 「ふるさと納税してなかったん で、し ないといけな…」,
    and Jev did not see that the next words were about the same thing."""
    parts = [p for p in re.split(r'\s+', str(text or '')) if p]
    out = ''
    for p in parts:
        out += (' ' if out and re.match(r'[A-Za-z0-9]', p) and re.search(r'[A-Za-z0-9]$', out) else '') + p
    return re.sub(r'^[?？!！、。,.\s]+', '', out)


def given_text(state, limit=3000):
    """What Jev read to choose the route, as lines (「会話の流れ」 shows it, 2026-12-16)."""
    lines = [f"{t.get('role')}: {t.get('text')}" for t in (state.get('conversation') or [])]
    if state.get('running_work'):
        lines.append('動いている作業: ' + '、'.join(map(str, state['running_work'])))
    if state.get('screen'):
        lines.append('画面: ' + str(state['screen']))
    if state.get('call_place'):
        lines.append('見ている所: ' + str(state['call_place'])[:300])
    return chr(10).join(lines)[:limit]


def route_options(dialogue, routes=None):
    options = dict(_PROMPTS['ROUTES']() if routes is None else routes)
    if getattr(dialogue, 'standalone_call', False):
        flow = prompt_store.sections('call/flow')
        options['flow'] = flow['flow']
        if getattr(dialogue, 'flow_open', False):
            options.update(explain=flow['explain'], revise=flow['revise'])
        if getattr(dialogue, 'opener', None) is None:   # with every room's things listed, a timeline is one of them ('show')
            options['editor'] = prompt_store.sections('call/show-editor')['editor']
    return options


def settle(answers, short, words, route):
    """(route, row, how sure, the rows that fit). Showing is undone by the next word, so the nearest thing opens unless
    nothing on the list fits; a job of minutes for 「出して」 is what the owner waited on (12/26)."""
    spread = (answers.get('target') or {}).get('probabilities') or {}
    nothing = spread.get('none', 0.0)
    near = sorted(((p, k) for k, p in spread.items() if k in short), reverse=True)
    if not near or not near[0][0]: return route, None, 0.0, []
    top, key = near[0]
    second = near[1][0] if len(near) > 1 else 0.0
    fits = nothing < .65 and top / max(1e-6, 1 - nothing) >= .5 and top >= 1.5 * second
    if route not in ('show', 'editor') and ASKS_TO_SEE.search(words):
        if top >= .7 or (fits and MADE_BEFORE.search(words)): route = 'show'
    if route in ('show', 'editor') and fits: return route, short[key], max(top, CONFIDENT), []
    maybe = [short[k] for p, k in near if p >= .08][:6] if nothing < .65 else []
    if not maybe and ASKS_TO_SEE.search(words) and top >= .15 and (route in ('show', 'editor', 'other') or MADE_BEFORE.search(words)):
        route, maybe = 'show', [short[k] for p, k in near if p >= .05][:6]   # what is near is listed, not looked for over minutes
    elif maybe and route == 'other' and ASKS_TO_SEE.search(words) and top >= .15: route = 'show'
    elif maybe and route in TO_CHAT_DAN and ASKS_TO_SEE.search(words) and MADE_BEFORE.search(words) and top >= .15: route = 'show'
    return route, (short[key] if top >= CONFIDENT else None), top, maybe


def questions(running, targets, dialogue=None, routes=None, ask=None, shown=''):
    """The route, the calendar span, the page to show, and for each running piece of work what the owner's
    words do to it. Asked as one more question per work: as route options, corrections such as 「ホットペッパーで確認するんだって」
    went to a new site job, and 「でもこれ四十キロじゃん」 to a lookup (scripts/voice_route_eval.py, 38 of 50 at first)."""
    out = {'route': {'type': 'choice', 'criteria': route_options(dialogue, routes), 'instructions': _PROMPTS['ASK']() if ask is None else ask},
           'reply': {'type': 'choice', 'criteria': _PROMPTS['REPLY'](), 'instructions': '最後の本人の言葉は、ダンにしてほしいことがあるのか、ダンに頼まれたことへの返事・報告だけか。'},
           'calendar': {'type': 'choice', 'criteria': _PROMPTS['CALENDAR'](), 'instructions': '予定を聞いている時、どの期間か。'},
           'look': look_question()}
    for i, work in enumerate(running):
        about = f'（この作業への頼み:「{work["about"]}」）' if work.get('about') and work['about'] != work['label'] else ''
        out[f'work_{i}'] = {'type': 'choice', 'criteria': {k: v.format(label=work['label']) for k, v in _PROMPTS['WORK']().items()},
                            'instructions': f'最後の本人の言葉が、今動いている作業「{work["label"]}」{about}について何を言っているか。'
                                            '同じ物の続き・条件・言い直し・結果を聞いているなら新しい作業ではない。'}
    if targets:
        out['target'] = {'type': 'choice', 'criteria': {**targets, 'none': '上のどれでもない・分からない'},
                         'instructions': prompt_store.text('call/show-target')}
    if shown:
        out['about'] = {'type': 'choice', 'criteria': prompt_store.sections('call/show-about'),
                        'instructions': f'最後の本人の言葉は、いま画面に出ている「{shown[:60]}」の話か。'}
    return out


def unavailable_reason(code):
    return {
        'disabled': 'Jevが無効になっています。',
        'decision_budget': 'この通話の利用制限または以前の失敗によりJevの呼び出しを見送りました。',
        'state_too_large': '渡す内容が大きすぎるためJevを呼び出せませんでした。',
        'invalid_questions': '問いの形式に誤りがあり、Jevを呼び出せませんでした。',
        'not_configured': 'Jevの接続情報を取得できませんでした。',
        'approved_budget_unavailable': '承認済みの利用枠を確保できませんでした。',
    }.get(code, 'Jevから判断が返りませんでした。')


def look_question():
    """Does the request need what is on the owner's screen? (2026-11-25, the owner: 「Jevが『今は画面を見た方が良い』と判断したら
    その時は見させる」). Only then the router fetches the screen he shares and gives it to the work; the speech model is told
    nothing about the screen either way (voice_owner_screen)."""
    return {'type': 'choice', 'criteria': _PROMPTS['LOOK'](), 'instructions': _PROMPTS['LOOK_ASK']()}


def looks(answers, words, threshold=CONFIDENT):
    """True when Jev says the request needs the screen, or he asked Dan to look (「画面見て」 always looks)."""
    if LOOK_ASKED.search(words or ''):
        return True
    choice, p = chosen(answers, 'look')
    return choice == 'look' and p >= threshold


def decide(answers, running, threshold=CONFIDENT):
    """(route, probability) from Jev's answers: what the words do to a running work first, then the route."""
    route, probability, _, _ = route_choice(answers, running, threshold)
    return route, probability


def destination(route, chosen_places=None):
    """Where a route of Jev's list is handled (run): options with the same place count as one choice. Each option answered
    on the Mac mini (here) is its own place: the clock and the calendar are different answers."""
    key = str(route or '').split(':')[0]
    place = place_of(key, chosen_places)
    return {'astra': 'parallel', 'luna': 'luna', 'seek': 'seek'}.get(place, key)


def place_probability(answers, name, route, chosen_places=None):
    """The probability Jev gave to every option handled where `route` is handled."""
    probabilities = ((answers or {}).get(name) or {}).get('probabilities') or {}
    place = destination(route, chosen_places)
    return sum(float(p or 0) for option, p in probabilities.items() if destination(option, chosen_places) == place)


def starts(event, chosen_places=None):
    """How sure the ear's Jev was that the owner's words start something (work, a lookup, Luna), its options summed."""
    if 'starts' in event:
        return float(event.get('starts') or 0)
    return float(event.get('probability') or 0) if place_of(event.get('route'), chosen_places) in STARTS else 0.0


def starting(answers, chosen_places=None):
    probabilities = ((answers or {}).get('route') or {}).get('probabilities') or {}
    table = places() if chosen_places is None else chosen_places
    return round(sum(float(p or 0) for key, p in probabilities.items() if place_of(key, table) in STARTS), 3)


def route_choice(answers, running, threshold, chosen_places=None):
    """Return the effective route and the precise question/option that determined it."""
    # Asking to see a timeline is not a revision of a running editing job.
    choice, confidence = chosen(answers, 'route')
    if choice in ('editor', 'flow', 'explain', 'revise') and confidence >= threshold:
        return choice, confidence, 'route', choice
    best = None
    statuses = []
    for i, work in enumerate(running):
        question = f'work_{i}'
        what, p = chosen(answers, question)
        if what in ('stop', 'change') and p >= threshold:
            if best is not None:
                # One route cannot express two edits. The general backend can read
                # the actual requests and address each job by its stable ID.
                return 'other', 0.0, question, what
            best = (f'{what}:{work["kind"]}:{work["id"]}', p, question, what)
        if what == 'status' and p >= threshold:
            statuses.append(('status', p, question, what))
    if best is not None:
        return best
    route, probability = chosen(answers, 'route')
    replied, sure = chosen(answers, 'reply')
    if replied == 'reply' and sure >= threshold and route not in ('status', 'end', 'clock', 'calendar'):
        return 'reply', sure, 'reply', replied
    if statuses and route != 'end':
        return max(statuses, key=lambda item: item[1])
    if route and probability < threshold:
        # Jev split between two options handled in the same place (an older prompt file with lookup and other): the place is sure.
        together = place_probability(answers, 'route', route, chosen_places)
        if together >= threshold:
            route, probability = route, together
    # New work or more for running work: Jev chooses between the two, not against a bar for one of them (12/21 15:44:
    # the owner's 「冷凍の鯖とか鮭で…」 went on from the ふるさと納税 work running, Jev did not put 「change」 at 60%, and a
    # second job did the same thing). Where the words start something and a running job is more likely changed than left
    # alone, they go to it.
    # Jev undecided between options (it would go to new work as 「決めきれず」) is decided the same way: in the rerun of
    # that call 「どんな感じ？金額含めて教えて」 split status 49% / work and started a second job.
    undecided = not (route and probability >= threshold)
    if running and (undecided or destination(route, chosen_places) in ('parallel', 'seek')):
        best = None
        for i, work in enumerate(running):
            probabilities = ((answers or {}).get(f'work_{i}') or {}).get('probabilities') or {}
            new = float(probabilities.get('new') or 0)
            for what in (('change', 'status') if undecided else ('change',)):
                p = float(probabilities.get(what) or 0)
                if p > new and (best is None or p > best[1]):
                    best = (f'change:{work["kind"]}:{work["id"]}' if what == 'change' else 'status', p, f'work_{i}', what)
        if best is not None:
            return best
    # 'other' here is no option of Jev's: Jev could not decide, and chat Dan reads the whole call itself
    return (route if route and probability >= threshold else 'other'), probability, 'route', route


def fit(state, asked):
    """Keep the request to Jev under its size: older turns go first, then the pages to name."""
    size = lambda: len(json.dumps({'state': state, 'questions': asked}, ensure_ascii=False).encode('utf-8'))
    while size() > JEV_BYTES and len(state['conversation']) > 2:
        state['conversation'].pop(0)
    if size() > JEV_BYTES:
        asked.pop('target', None)
    while size() > JEV_BYTES and state['conversation'] and len(state['conversation'][0]['text']) > 100:
        state['conversation'][0]['text'] = state['conversation'][0]['text'][-len(state['conversation'][0]['text']) // 2:]
    return state


def chosen(answers, name):
    answer = (answers or {}).get(name) or {}
    choice = answer.get('choice')
    return choice, float((answer.get('probabilities') or {}).get(choice, 0) or 0)


def turns_text(turns, limit=12000):
    text = chr(10).join(('本人' if t['role'] == 'user' else 'ダン') + ': ' + str(t.get('text') or '').strip() for t in turns if str(t.get('text') or '').strip())
    return text if limit is None else text[-limit:]



NAMED = re.compile(r'([一-龥ぁ-んァ-ヶーA-Za-z]{1,20}?)(?:さん|様|さま|先生|社長|くん|君|ちゃん|氏)')

NOT_NAMES = {'たく', '客', 'みな', '皆', 'お客', '奥', 'お父', 'お母', 'お兄', 'お姉', 'おじ', 'おば', '誰', '誰か', 'じい', 'ばあ', 'おじい', 'おばあ'}


def named_person(words):
    """The person the owner named in 「中村さんから連絡来てる？」 (「中村」), else ''. Only a name with an honorific counts."""
    found = NAMED.findall(str(words or '')[-200:])
    if not found:
        return ''
    name = found[-1]
    name = re.sub(r'の$', '', name)              # 「税理士の先生」 -> 税理士 (also in the office's name of the mails)
    if re.search(r'[一-龥ァ-ヶA-Za-z]', name):   # 「あの中村さん」「公式LINEに高橋さん」: the words before the name go
        name = re.split(r'[ぁ-ん]', name)[-1] or name
    return '' if name in NOT_NAMES else name

class Router:
    """The delegations of one call (voice_sideband creates it when this server owns the call)."""
    def __init__(self, session_id, user_id, room_id, dialogue, send, record, spoke, backend=None, stage=None, end_call=None, *, observe_only=False):
        self.session_id, self.user_id, self.room_id = session_id, user_id, room_id
        self.dialogue, self.send, self.record, self.spoke = dialogue, send, record, spoke
        self.backend = backend      # the Responses spec the earlier delegation used (voice_responses.delegation)
        self.stage = stage
        self.direct_results = []
        self.end_call = end_call
        self.judge = None
        self.mark = (0, 0)          # where the call's words stood at the last delegation (turn, characters): the owner's words since are the request
        self.jobs = {}              # job id -> label, the chat Dan work started from this call
        self.abouts = {}            # job id -> the owner's words that started it (Jev reads them with the label)
        self.targets = None         # artifact name -> path, read once
        self.look = False           # Jev said the request being routed needs the owner's screen (look_question)
        self.seen = []              # the pictures of his shared screen fetched for it (voice_owner_screen.Screen.look)
        self.tasks = set()
        self.send_lock = asyncio.Lock()   # shared by the transcript windows of one call
        self.stage_requests = asyncio.Lock()   # a revision uses the draft made by the preceding request
        self.closed = False
        self.answering = {}         # delegation id -> (label, started): requests the earlier backend (luna) is working on now
        self.last_words = ''        # the request of the last delegation (an answer to Dan's question goes on from it)
        self.marked_at = 0.0        # when the mark was last moved (time.monotonic())
        self.heard_handed = 0.0     # the owner's words (Dialogue.heard_at) last handed to Jev (watch_heard)
        self.found, self.early, self.picked, self.maybe, self.about = [], None, None, [], ''   # call_catalog rows
        if observe_only:
            self.warming = self.watching = None
            return
        try:   # Jev's key and the owner's artifacts are read now, not on the first request (the first route took 415 ms)
            self.warming = asyncio.ensure_future(self.warm())
            self.watching = asyncio.ensure_future(self.watch_heard())
        except RuntimeError:
            self.warming = self.watching = None

    def route_judge(self):
        from app.services.jev_decisions import Decisions
        if self.judge is None:
            self.judge = Decisions(self.user_id, timeout=JEV_TIMEOUT_S, max_calls=JEV_CALLS,
                                   retry_transient_after=10, independent_timeouts=True)
        return self.judge

    async def warm(self):
        try:
            await self.route_judge()._credential()
            await self.targets_now()
            await self.find_all(True)
        except Exception:
            pass
        # The call's next work waits ~1.4 s less with a runner made ready now (job_process.keep_spare, 12/17). Looked at
        # again each minute: a spare ends itself after 15 minutes and a long call gets a new one.
        from app.services import job_process
        while not self.closed:
            try:
                await job_process.keep_spare(self.room_id)
            except Exception as exc:
                self.record('spare_failed', error_type=type(exc).__name__)
                return
            await asyncio.sleep(60)

    # -- the one entry -------------------------------------------------------------------------------------------
    async def watch_heard(self):
        """Every settled turn of the owner goes to Jev from here, once (TURN_QUIET_S). The only door to work."""
        while not self.closed:
            await asyncio.sleep(.2)
            try:
                why = self.settled()
                if why:
                    self.heard_handed = self.dialogue.heard_at
                    self.hand(why)
            except Exception as exc:
                self.record('heard_watch_failed', error_type=type(exc).__name__)

    def settled(self):
        """'typed' or 'heard' when the owner's words since the last hand-over are whole: typed words at once, said words
        TURN_QUIET_S after the last of them. '' otherwise."""
        d = self.dialogue
        now = time.monotonic()
        if not d.history or d.heard_at <= 0 or self.heard_handed >= d.heard_at or d.routing_until > now:
            return ''
        if not any(t['role'] == 'user' and t['text'].strip() for t in self.since_mark()):
            return ''
        if getattr(d, 'typed_at', None) == d.heard_at:
            return 'typed'
        return 'heard' if now - d.heard_at >= TURN_QUIET_S else ''

    def hand(self, why):
        created = time.monotonic()
        self.dialogue.routing_until = created + ACK_DELAY_MS / 1000 + SETTLE_MAX_S
        call_flow.observe(self.dialogue, 'heard', 'dispatch', call_flow.NODES['heard'][1])
        self.record('heard_handed', why=why)
        task = asyncio.ensure_future(self.answer('auto-' + str(time.time_ns()), created, entry=why))
        self.tasks.add(task); task.add_done_callback(self.tasks.discard)

    def only_backchannel(self):
        """The owner's words since the mark are only 「うん」「はい」 and the like, and Dan asked him nothing before them."""
        turns = self.since_mark()
        said = ''.join(t['text'] for t in turns if t['role'] == 'user')
        if BACKCHANNEL.sub('', spoken_text(said)):
            return False
        history = self.dialogue.history
        last = max((i for i, t in enumerate(history) if t['role'] == 'user'), default=-1)
        asked = next((t['text'] for t in reversed(history[:max(last, 0)]) if t['role'] == 'assistant' and t['text'].strip()), '')
        return not ASKING.search(asked.strip()[-60:])   # what Dan said before his words

    def quiet_only(self):
        # A request for silence by itself controls progress (voice_progress.hushed).
        # Never let a preliminary guess or a second classifier veto a correction.
        from app.services.voice_progress import HUSH
        said = ''.join(t['text'] for t in self.since_mark() if t['role'] == 'user')
        compact = re.sub(r'[、。！？!?,.\s]', '', said)
        return re.fullmatch(r'(?:ちょっと|もう|少し|一旦|今は|しばらく|ねえ|ダン)*'
                            r'(?:' + HUSH.pattern + r')(?:て|おいて|いて|ください|ね|よ)*', compact)

    def delegated(self, delegation_id):
        """The speech model handed the owner's words on. It starts nothing: the same words reach Jev from watch_heard.
        Nothing is answered, so the API asks the speech model for its own words (ACK_DELAY_MS)."""
        self.record('delegation_left', delegation_id=delegation_id[:40])

    def claim_request(self):
        # Reserve the exact transcript range before classifying it. The owner can keep
        # speaking during classification, a slow lookup, or a worker's first receipt.
        window = copy(self)
        window.dialogue = copy(self.dialogue)
        window.dialogue.history = [dict(t) for t in self.dialogue.history]
        window.dialogue.turns = [dict(t) for t in self.dialogue.turns]
        if not any(t['role'] == 'user' for t in window.since_mark()):
            return None
        history = window.dialogue.history
        window.claim_end = (len(history) - 1, len(history[-1]['text']))
        self.mark = window.claim_end
        self.marked_at = time.monotonic()
        return window

    def branch(self,node,route,reason):
        call_flow.observe(self.dialogue,node,route,reason)
        self.record('call_branch',node=node,route=route.split(':')[0],reason=reason)

    async def flow_action(self,action,words,delegation_id,created):
        if action == 'revise':
            detail = call_flow.context(self.stage) if call_flow.active(self.stage,self.user_id,self.session_id) else ''
            if not detail:
                return await self.reply(delegation_id,created,'変更したい場所を選んでください。')
            moment = getattr(self.dialogue, 'direct_moment', None)
            if moment and moment[:2] != (self.stage.direct['rev'], self.stage.direct.get('selected','')):
                return await self.reply(delegation_id,created,'選択が変わりました。直したい場所をもう一度指定してください。')
            self.dialogue.request_words, self.dialogue.request_from = words, self.mark
            return await self.to_chat_dan(words,'dan',delegation_id,created,carried=detail)
        result=call_flow.show(self.stage,self.user_id,self.session_id,action=='explain')
        self.branch('stage' if action=='flow' else 'reply',action,
                    '通話画面で構成図を開きます。' if action=='flow' else '表示中の判断を読みます。')
        return await self.reply(delegation_id,created,result['message'])

    async def answer(self, delegation_id, created, entry='heard'):
        try:
            await self._settle(created)
            window = self.claim_request()
            if window is None:
                return await self.reply(delegation_id, created, '', spoken=False)
            words = window.request_words()
            window.dialogue.flow_open = call_flow.opened(window.stage)
            if not wants_send(words) and getattr(window.dialogue, 'standalone_call', False):
                from app.services.call_direct import dispatch, editor_request, owner_context
                latest = next((t['text'] for t in reversed(window.since_mark()) if t['role']=='user'), '')
                action = call_flow.command(latest, window.dialogue.flow_open)
                if action:
                    window.branch('shortcut',action,'通話画面の操作を直接受け付けました。')
                    return await window.flow_action(action,latest,delegation_id,created)
                if not self.found and editor_request(words, owner_context(window.dialogue.history[:-1])):
                    window.branch('shortcut','editor','編集画面を開く頼みを直接受け付けました。')
                    return await window.open_editor(words, delegation_id, created)
                direct = await dispatch(window, words)
                if direct is not None:
                    window.branch('shortcut','direct','資料の操作を直接受け付けました。')
                    window.branch('stage','direct','通話画面の操作結果を返します。')
                    return await window.reply(delegation_id, created, direct, spoken=True)
            if wants_send(words):
                window.branch('shortcut','message','送信の依頼を検出しました。送信の許可は別に確認します。')
                return await window.run('message', '', '', delegation_id, created)
            window.judge = self.route_judge()
            if window.only_backchannel():
                # 「うん」 while work runs: Jev read it as asking how the work goes (status 71-79%) and Dan told the status
                # after each of them (test call of 12/21 21:28). The speech model hands no backchannel; now that every turn
                # comes here, one that answers no question of Dan's starts and says nothing.
                self.record('route_chosen', delegation_id=delegation_id[:40], route='none', probability=1.0, ms=0, look=False,
                            reason='相づちだけで、ダンの問いへの答えでもないため、Jevに聞かずに何もしません。', text=words[:200],
                            after_ms=round((time.monotonic() - created) * 1000), auto=True, entry=entry)
                window.branch('reply', 'none', '相づちだけなので、裏では何も始めません。')
                return await window.reply(delegation_id, created, '', spoken=False)
            with prompt_store.observed_reads() as reads:
                route, target, span, probability, elapsed = await window.route()
            given = getattr(window, 'jev_given', None)
            window.jev_given = None
            self.record('route_chosen', reason=getattr(window,'decision_reason',''), delegation_id=delegation_id[:40], route=route, probability=round(probability, 2), ms=elapsed, look=window.look,
                        prompts=list(reads), after_ms=round((time.monotonic() - created) * 1000), text=words[:1500],
                        **({'given': given_text(given)} if given else {}), auto=True, entry=entry)
            if route in ('flow','explain','revise'):
                return await window.flow_action(route,words,delegation_id,created)
            if route == 'none':   # Jev: nothing to do. The speech model answers in its own words (ACK_DELAY_MS)
                window.branch('reply', route, '頼みではないので、裏では何も始めません。')
                return await window.reply(delegation_id, created, '', spoken=False)
            words = window.request_words()
            if route not in ('reply', 'end', 'status') and self.mark == window.claim_end:
                self.last_words = words
            if self.found and probability == 0 and getattr(window.dialogue, 'standalone_call', False):
                from app.services.call_direct import editor_request, owner_context
                if editor_request(words, owner_context(window.dialogue.history[:-1])):   # Jev gave no answer
                    return await window.open_editor(words, delegation_id, created)
            row, sure = getattr(window, 'picked', None) or (None, 0.0)
            if route in ('show', 'editor') and self.found:
                if row and sure >= CONFIDENT:
                    return await window.open_target(row, delegation_id, created)
                if window.maybe:
                    return await window.offer(window.maybe, delegation_id, created)
            elif route in TO_CHAT_DAN and row and sure >= .85 and not getattr(self.stage, 'card', None):
                await window.open_target(row)   # he asks for work on it: he sees it, and the work runs in its room
            elif window.about == 'else':
                from app.services import call_open
                for dialogue in (window.dialogue, self.dialogue): call_open.leave(dialogue)   # another matter than the work on the screen: the call's own room
            if route == 'other' and probability == 0:
                window.dialogue.request_words, window.dialogue.request_from = words, window.mark
                window.last_words = words
                return await window.backup(words, delegation_id, created)
            await window.run(route, target, span, delegation_id, created)
        except Exception as exc:
            self.record('route_failed', delegation_id=delegation_id[:40], error_type=type(exc).__name__, detail=str(exc)[:160])
            await self.reply(delegation_id, created, '今の頼みはうまく受け取れなかった。もう一度言ってほしい。')
        finally:
            if self.dialogue.routing_until <= created + ACK_DELAY_MS / 1000 + SETTLE_MAX_S:
                self.dialogue.routing_until = 0

    async def offer(self, rows, delegation_id, created):
        """Several things fit: they are listed on the screen at once, to be named by number or pressed."""
        from app.services import call_catalog, call_direct, call_open
        self.branch('stage', 'show', '候補が複数あるので、画面に並べます。')
        async with self.stage_requests:
            call_direct.present(self.stage, {'kind': 'choices', 'title': 'どれを出しますか', 'offer': True,
                                             'rows': [{'id': r['id'], 'label': f"{call_catalog.KINDS[r['kind']]}「{call_open.name_of(r)}」",
                                                       'image': next((p['image'] for p in call_open.picture_rows(r) if not p.get('video')), '')} for r in rows]})
            self.stage.offered = {r['id']: r for r in rows}
        return await self.reply(delegation_id, created, '近い物がいくつかあるので画面に並べた。何番か聞く。')

    async def open_editor(self, words, delegation_id, created):
        self.branch('stage','editor','話題の作品を通話画面で開きます。')
        from app.services.call_direct import show_editor
        async with self.stage_requests:
            result = await show_editor(self.stage, self.user_id, self.session_id, words, history=self.dialogue.history)
        return await self.reply(delegation_id, created, result['message'], spoken=True)

    async def _settle(self, created):
        while time.monotonic() - created < SETTLE_MAX_S and time.monotonic() - self.dialogue.heard_at < SETTLE_S:
            await asyncio.sleep(.05)

    def since_mark(self):
        """The call's turns since the last delegation. A turn of the owner that went on across it (no words of Dan in
        between, so the transcript kept it as one turn) counts from where it stood: in a backend run 「今どういう状況？」
        said right after the request became part of the request's turn, and the router started the same work again."""
        history = self.dialogue.history
        index, offset = self.mark
        out = []
        for i, t in enumerate(history[index:], index):
            text = t['text'][offset:] if i == index else t['text']
            if text.strip(): out.append({'role': t['role'], 'text': text})
        return out

    def request_words(self):
        """The owner's words since the last delegation (one request is often said over several turns). A short answer to a
        question Dan asked goes on from the request he asked about (11/5: 「合ってる」 alone is no request)."""
        turns = self.since_mark()
        said = [t['text'].strip() for t in turns if t['role'] == 'user']
        if not said:
            said = [next((t['text'].strip() for t in reversed(self.dialogue.history) if t['role'] == 'user'), '')]
        words = chr(10).join(said)
        asked = next((t['text'].strip() for t in reversed(turns) if t['role'] == 'assistant'), '')
        if self.last_words and asked and len(words) <= ANSWER_CHARS and ASKING.search(asked[-60:]):
            return ('頼み: ' + self.last_words[-1200:] + chr(10) + 'ダンの聞き返し: ' + asked[-200:] + chr(10) + '本人の答え: ' + words)
        return words

    def conversation(self, limit=10):
        """The recent turns for Jev, the owner's words since the last delegation as the last turn."""
        history = self.dialogue.history
        index, offset = self.mark
        # The last deltas can arrive after Live starts replying. Keep that reply
        # out of the decision about this turn, and never leave Jev a final 「。」.
        turns = history[:index]
        if offset and index < len(history):
            t = history[index]
            turns.append({'role': t['role'], 'text': t['text'][:offset]})
        current = []
        for t in self.since_mark():
            if t['role'] == 'user':
                current.append(t['text'])
            elif not current:
                turns.append(t)
        if current:
            turns.append({'role': 'user', 'text': ''.join(current)})
        return [{'role': '本人' if t['role'] == 'user' else 'ダン', 'text': t['text'].strip()[:600]} for t in turns if t['text'].strip()][-limit:]

    def running(self):
        """The call's running work: lookups and chat Dan jobs, oldest first, each {'label', 'kind', 'id'}."""
        from app.services import voice_lookup
        from app.services.command_job_state import list_owned
        out = []
        call = voice_lookup.for_call(self.user_id, self.room_id)
        if call is not None:
            out += [{'label': l.label, 'kind': 'lookup', 'id': l.id} for l in call.lookups.values() if l.state == 'running']
        try:
            jobs = list_owned(self.user_id, self.room_id, getattr(self.dialogue, 'began_iso', ''))
        except Exception:
            jobs = []
        for job in reversed(jobs):
            session = (job.get('draft_context') or {}).get('session')
            if session and session != self.session_id:
                continue
            if job['state'] in ('queued', 'running', 'paused', 'awaiting_confirmation'):
                out.append({'label': self.jobs.get(job['id']) or job_label(job), 'kind': 'job', 'id': job['id'],
                            'about': self.abouts.get(job['id']) or ''})
        return out

    async def targets_now(self):
        if self.targets is None:
            from app.services.voice_stage import artifact_rows
            try: rows = await artifact_rows(self.user_id)
            except Exception: rows = []
            self.targets = {}
            for row in rows[:120]:
                name = str(row.get('label') or row.get('slug') or '').strip()[:60]
                path = row.get('preview_url') or ('/artifacts/' + str(row.get('slug') or ''))
                if name and name not in self.targets: self.targets[name] = path
        return self.targets

    # -- what can be put on the screen, over every room (call_catalog, 12/26) ----------------------------------------
    def opens(self):
        from app.services import call_open
        return call_open.allowed(self.stage, self.user_id, self.session_id)

    async def find_all(self, first=False):
        """The rows he can ask for. The stage is made just after the router, so the first read waits for it."""
        from app.services import call_catalog
        for _ in range(50 if first else 1):
            if self.stage is not None and getattr(self.stage, 'direct_allowed', None) is not None: break
            await asyncio.sleep(.1)
        if not self.opens(): return []
        self.found = await call_catalog.rows(self.user_id)
        self.dialogue.opener = self if self.found else None   # without the list, the call's own room is searched as before
        if first:
            task = asyncio.ensure_future(call_catalog.warm(self.user_id))
            self.tasks.add(task); task.add_done_callback(self.tasks.discard)
        return self.found

    def candidates(self, words, most=None):
        """{key: row} Jev chooses among for these words."""
        from app.services import call_catalog, call_open
        found = call_catalog.known(self.user_id) or self.found   # a copy of the router keeps an older list
        if not self.found or not self.opens(): return {}
        said = ' '.join(t['text'] for t in self.dialogue.history[-12:])
        short = call_catalog.shortlist(found, words, said, call_open.shown_id(self.stage))
        return dict(list(short.items())[:most]) if most else short

    async def open_early(self, answers, short, text):
        """He is still speaking, and what he wants to see is already clear: it is opened now. The finished words are
        judged again as always; a different thing named by then replaces it."""
        route, sure = chosen(answers, 'route')
        target, right = chosen(answers, 'target')
        row = short.get(target)
        if not row or route not in ('show', 'editor') or sure < .8 or right < .75 or DECLINED.search(text) or '戻' in text: return   # 「さっきの…に戻して」: call_open.go_back
        if (self.early or {}).get('id') == row['id'] and (self.early or {}).get('words', '')[:6] == text[:6]: return
        self.early = {'id': row['id'], 'words': text}
        from app.services import call_open
        async with self.stage_requests:
            out = await call_open.open_row(self.stage, self.user_id, self.session_id, row)
        self.record('stage_opened_early', item=row['id'], chars=len(text), shown=out['shown'])

    async def open_target(self, row, delegation_id=None, created=0.0):
        from app.services import call_open
        async with self.stage_requests:
            out = await call_open.open_row(self.stage, self.user_id, self.session_id, row, (self.dialogue,))
        if delegation_id is None: return out
        self.branch('stage', 'show', '話に出た物を通話画面に出します。')
        return await self.reply(delegation_id, created, out['message'])

    async def route(self):
        """(route, target path or '', calendar span, probability of the route, Jev's ms). Without Jev: 'other'."""
        words = self.request_words()
        turn = call_flow.turn_of(self.dialogue)
        threshold = float(prompt_store.text('call/router-threshold'))
        model = prompt_store.text('call/router-model').strip()

        def observed(result, reason, decision_ms=None, criterion=''):
            route = result[0]
            look = False if route.startswith(NO_LOOK) else self.look
            self.decision_reason = reason
            decision = dict(node='router',probability=result[3] if result[3] and decision_ms is not None else None, words=words, route=route, look=look, reason=reason, criterion=criterion,
                            ms=decision_ms, turn=turn, model=model)
            if turn >= 0:
                self.dialogue.routing_events.append(decision)
            return result

        sketch = getattr(self.dialogue, 'sketch', None)
        self.look = None   # not asked yet (a drawing on the board goes to the backend without Jev)
        drawn = bool(sketch and sketch.frames)
        running = self.running()
        early = None if drawn else self.early_route(running, threshold, model)
        if early is not None:
            prior = self.dialogue.prefetch.route_answer[1]
            return observed(early, '話している間の判断が最後の発言と一致しました。', prior.get('elapsed_ms'),
                            prior.get('route_criteria', {}).get(early[0], ''))
        self.picked, self.maybe, self.about = None, [], ''
        try: await self.find_all()
        except Exception as exc: self.record('catalog_failed', error_type=type(exc).__name__)
        short = self.candidates(words)
        shown = getattr(self.stage, 'caption', '') if getattr(self.dialogue, 'shown', '') else ''
        targets = self.targets or {}   # read at the call's start (warm); a request before that has no pages to name
        state = {'conversation': self.conversation(), 'running_work': [w['label'] for w in running],
                 'screen': getattr(self.stage, 'caption', '') if self.stage is not None else ''}
        place = await asyncio.to_thread(screen_place, self.dialogue)
        if place:   # the work in the editor or the room on his screen: 「この字幕」 is there (voice_editor, Dialogue.place)
            state['call_place'] = place
        from app.services import call_catalog
        asked = questions(running, call_catalog.options(short) if short else {name: f'「{name}」' for name in targets}, self.dialogue, shown=shown)
        fit(state, asked)
        self.jev_given = state   # 「会話の流れ」 shows what Jev read (route_chosen)
        got = await self.route_judge().choose(state, asked, model=model)
        if not got.get('available'):
            # unknown: the earlier backend reads the screen he shares itself and the editor's moments as before
            self.look = True if LOOK_ASKED.search(words) else None
            reason = unavailable_reason(got.get('reason'))
            if self.quiet_only():
                return observed(('none', '', '', 0.0, got.get('elapsed_ms')), reason + '静かにする指定です。', got.get('elapsed_ms'))
            # The actual handoff is logged by change/to_chat_dan, after dispatch.
            return observed(('other', '', '', 0.0, got.get('elapsed_ms')), reason, got.get('elapsed_ms'))
        self.look = looks(got['answers'], words, threshold)
        route, probability, key, answer = route_choice(got['answers'], running, threshold)
        if drawn and route not in HERE and not route.startswith(('stop:', 'change:')) and route != 'reply':
            # The text-only routes cannot resolve a pointing gesture: the work with the visual backend reads the board.
            # Jev is still asked first, now that every turn of the owner comes here: 「うん」 with a drawing is no request.
            return observed(('other', '', '', 1.0, got.get('elapsed_ms')), '手描きボードの絵があるため、絵を読める作業に渡しました。', got.get('elapsed_ms'))
        criterion = asked.get(key, {}).get('criteria', {}).get(answer, '')
        reason = f'選んだ基準の確率が{probability:.0%}で、採用する下限は{threshold:.0%}です。'
        if route == 'other' and key.startswith('work_'):
            reason = '複数の作業が訂正・停止の候補に当たり、依頼全体を判断役に渡しました。'
        elif key == 'route' and probability < threshold:
            reason = f'候補「{call_flow.label(answer)}」は{probability:.0%}で下限の{threshold:.0%}に届かず、採用しませんでした。'
        if route.startswith(NO_LOOK):
            reason += ' この行き先は通話の情報だけで答えるため、画面を使いません。'
        elif LOOK_ASKED.search(words):
            reason += ' 画面を見るよう頼まれました。'
        else:
            look_key, look_p = chosen(got['answers'], 'look')
            reason += f' 画面の選択は「{"見る" if look_key == "look" else "見ない"}」で{look_p:.0%}でした。'
        target, sure = chosen(got['answers'], 'target')
        if short:
            before = route
            route, row, sure, self.maybe = settle(got['answers'], short, words, route)
            self.picked = (row, sure)
            if route != before: reason += ' 見せてほしいという言葉で、出す物がはっきりしているので、作業にせず開きます。'
            about, certain = chosen(got['answers'], 'about')
            self.about = about if certain >= threshold else ''
            targets = {}
        span, _ = chosen(got['answers'], 'calendar')
        return observed((route, targets.get(target, '') if sure >= threshold else '', span, probability, got.get('elapsed_ms')),
                        reason, got.get('elapsed_ms'), criterion)

    def early_route(self, running, threshold=CONFIDENT, model='jev-latest'):
        """The route Jev chose while the owner was still speaking (voice_prefetch asks the same question), when the finished
        words are the ones judged and nothing is running that the words could be about."""
        prefetch = getattr(self.dialogue, 'prefetch', None)
        judged = getattr(prefetch, 'route_answer', None)
        latest = next((t['text'].strip() for t in reversed(self.conversation()) if t['role'] == '本人'), '')
        if running or not judged or judged[0] != latest or len(latest) < 12 or not (judged[1] or {}).get('available'):
            return None
        route, probability = chosen(judged[1].get('answers'), 'route')
        if judged[1].get('requested_model', 'jev-latest') != model:
            return None
        if 'route_question' in judged[1] and (judged[1]['route_question'] != _PROMPTS['ASK']()
                or judged[1]['route_criteria'] != route_options(self.dialogue) or judged[1]['look_question'] != look_question()):
            return None
        if not route or probability < max(.85, threshold) or route in ('show', 'calendar'):
            return None
        self.look = looks(judged[1].get('answers'), latest, threshold)
        return route, '', '', probability, 0

    async def run(self, route, target, span, delegation_id, created):
        words = self.request_words()
        history = self.dialogue.history
        # the request as one piece for the work it starts (prepare_chat_task): every word of it, and where it began
        self.dialogue.request_words, self.dialogue.request_from = words, self.mark
        self.mark = (len(history) - 1, len(history[-1]['text'])) if history else (0, 0)
        self.marked_at = time.monotonic()
        if wants_send(words) and route not in ('end', 'status') and not route.startswith('stop:'):
            # The classifier can call a send request a "reply" to the only
            # running job. Serialize matching plus creation, not execution.
            from app.services.command_job_state import list_owned
            async with self.send_lock:
                rows = await asyncio.to_thread(list_owned, self.user_id, self.room_id,
                                               getattr(self.dialogue, 'began_iso', ''))
                matches = send_jobs(rows, str(self.session_id))
                proposal = (getattr(self.stage, 'card', None) or {}).get('proposal_id')
                exact = [j for j in matches if proposal and j['draft_context'].get('proposal') == proposal]
                if len(exact) == 1:
                    matches = exact
                if len(matches) > 1:
                    return await self.reply(delegation_id, created, '送信作業が複数あります。宛先を教えてください。')
                if matches:
                    return await self.change('change:job:' + matches[0]['id'], words, delegation_id, created)
                return await self.to_chat_dan(words, 'message', delegation_id, created)
        if route == 'editor':
            return await self.open_editor(words, delegation_id, created)
        place = place_of(route)
        if place and (place == 'seek' or place != default_place(route) or route not in HERE + TO_LUNA + TO_PARALLEL):
            # the owner moved this option elsewhere (router-places), or it is an option he added
            self.last_words = words
            if place == 'seek':
                # the lookup reads no pictures: a question about what is on his screen goes to Astra with them
                if await self.look_at_screen('lookup', '', '', words) != 'lookup':
                    return await self.to_chat_dan(words, 'work', delegation_id, created)
                return await self.lookup(words, delegation_id, created)
            if place == 'luna':
                return await self.luna(delegation_id, created, route=route)
            return await self.to_chat_dan(words, 'work', delegation_id, created)
        if route == 'status':
            self.branch('reply',route,'作業記録を読んで進み具合を答えます。')
            return await self.reply(delegation_id, created, await asyncio.to_thread(self.status_text), spoken=True)
        if route == 'clock':
            self.branch('reply',route,'通話中の時刻を確認します。')
            return await self.reply(delegation_id, created, clock_text(), spoken=True)
        if route == 'reply':
            self.branch('reply',route,'質問への返事として受け付けました。')
            return await self.replied(words, delegation_id, created)
        self.last_words = words
        if route in ('message', 'document', 'lookup', 'make', 'other'):
            return await self.to_chat_dan(words, route, delegation_id, created)
        if route in TO_LUNA:
            return await self.luna(delegation_id, created, route=route)
        route = await self.look_at_screen(route, target, span, words)
        if route == 'calendar' and span in ('today', 'tomorrow', 'week'):
            self.branch('reply',route,'指定された期間の予定を読みます。')
            return await self.reply(delegation_id, created, await self.calendar_text(span), spoken=True)
        if route == 'show' and target:
            return await self.show(target, delegation_id, created)
        if route in ('lookup', 'calendar', 'show'):   # a page not known yet is found by the lookup, which shows it
            return await self.lookup(words, delegation_id, created)
        if route in TO_CHAT_DAN:
            return await self.to_chat_dan(words, route, delegation_id, created)
        if route == 'end':
            self.branch('reply',route,'通話を終了します。')
            if self.end_call is not None: await self.end_call()
            return
        if route.startswith('stop:'):
            return await self.stop(route, delegation_id, created)
        if route.startswith('change:'):
            return await self.change(route, words, delegation_id, created)
        # anything else is work (12/17: Luna is no longer the fallback; it only reads contacts and other rooms)
        return await self.backup(words, delegation_id, created)

    async def look_at_screen(self, route, target, span, words):
        """When Jev said the request needs the screen: the pictures of his shared screen while he said it, for the model
        that reads images (luna) and as files for the work. A route whose model reads no pictures goes to luna then."""
        look = False if route.startswith(NO_LOOK) else self.look   # None: Jev did not answer
        self.dialogue.looking = look
        screen = getattr(self.dialogue, 'owner_screen', None)
        if look is False or (look is None and not (screen and screen.sharing())):
            self.dialogue.screen_seen, self.seen = '', []
            return route
        self.seen = await self.read_screen(self.dialogue, words)
        if route == 'lookup' or (route == 'show' and not target) or (route == 'calendar' and span not in ('today', 'tomorrow', 'week')):
            return 'other'   # the lookup reads no pictures
        return route

    async def read_screen(self, dialogue, words):
        from app.services import voice_owner_screen
        screen = getattr(dialogue, 'owner_screen', None)
        dialogue.screen_seen = ''
        if dialogue.looking is False or screen is None or not screen.sharing():
            return []
        started = time.monotonic()
        frames = await screen.look(words)
        dialogue.screen_seen = await asyncio.to_thread(voice_owner_screen.handoff, frames, screen.folder)
        self.record('screen_looked', pictures=len(frames), ms=round((time.monotonic() - started) * 1000))
        return frames

    async def reply(self, delegation_id, created, text, spoken=True):
        """The answer to this delegation, through the call's one entry (voice_say). An answer (spoken) is the one thing
        said. A notice of work begun (not spoken) is only recorded: given before the acknowledgement it was the one thing
        said, the same sentence every time (2026-11-22, the owner: 毎回テンプレートのように言ってくる); given silently after
        it, it was still read out (2026-12-17)."""
        from app.services.voice_say import say
        target = None if delegation_id.startswith('auto-') else delegation_id   # started by a promise: no delegation to answer
        if target is None and not str(text or '').strip(): return
        if not spoken:
            # A notice of work begun is not given at all (2026-12-17, the owner: 「今の条件を作業に伝えた」「作業中。結果は
            # チャットに届く」は要らない。本当なら自然な相槌をすればいい). Given silently it was still said (thinking comes
            # out, FLINTERS 2026-09-15), and it took the place of Dan's own acknowledgement. With nothing given, the API asks
            # GPT-Live for its own words after ACK_DELAY_MS (live-delegation: no answer is required of a client delegation).
            # How the work goes is told by voice_progress as it goes.
            self.record('route_answered', delegation_id=delegation_id[:40], spoken=False, chars=0, withheld=len(str(text or '')),
                        after_ms=round((time.monotonic() - created) * 1000))
            return
        said = await say(self.send, 'answer', text, None, target)
        self.record('route_answered', delegation_id=delegation_id[:40], spoken=spoken, chars=len(said),
                    after_ms=round((time.monotonic() - created) * 1000))

    # -- the routes -----------------------------------------------------------------------------------------------
    def status_text(self):
        """The call's work as it is now: what runs and since when, what it last found or does, and what finished."""
        from app.services import voice_lookup, voice_parts
        from app.services.command_job_state import list_owned
        lines = []
        call = voice_lookup.for_call(self.user_id, self.room_id)
        for l in (call.lookups.values() if call else []):
            if l.state == 'running':
                lines.append(f'調べもの「{l.label}」は{seconds(time.monotonic() - l.started)}前から調べている。'
                             + (f'ここまでに分かったこと: {l.progress[-1]}' if l.progress else 'まだ答えは出ていない。'))
            elif l.state == 'answered' and l.answer:
                lines.append(f'調べもの「{l.label}」の答え: {l.answer[:1200]}')
            elif l.state == 'handed_over':
                lines.append(f'調べもの「{l.label}」はサイトやアプリの中を見る必要があったので、作業として続けている。')
        try: jobs = list_owned(self.user_id, self.room_id, getattr(self.dialogue, 'began_iso', ''))
        except Exception: jobs = []
        began = getattr(self.dialogue, 'began_iso', '')
        for job in jobs:
            session = (job.get('draft_context') or {}).get('session')
            if session and session != self.session_id:
                continue
            if (job.get('created_at') or '') < began and job['state'] in ('completed', 'failed', 'cancelled'):
                continue
            label = spoken_title(job) or self.jobs.get(job['id']) or job_label(job)
            words = voice_parts.STATE_WORDS.get(job['state'], job['state'])
            if job['state'] in ('queued', 'running'):
                from app.services.voice_sideband import step_words, FINDING
                events = job.get('events') or []
                found = [str(e.get('text') or '')[len(FINDING):].strip() for e in events if e.get('kind') == 'progress' and str(e.get('text') or '').startswith(FINDING)]
                last = next((e for e in reversed(events) if e.get('kind') in ('progress', 'tool') and not str(e.get('text') or '').startswith(FINDING)), None)
                where = voice_parts.where_it_is(job)
                step = step_words(last, bool(where)) if last else ''
                lines.append(f'作業「{label}」は{words}（{seconds(age(job.get("created_at")))}前から）。'
                             + (where + '。' if where else '') + (step + '。' if step else '')
                             + ('ここまでに分かったこと: ' + ' '.join(found[-2:]) if found else ''))
            elif job['state'] == 'awaiting_confirmation':
                lines.append(f'作業「{label}」は本人の承認を待っている: {str((job.get("confirmation") or {}).get("summary") or "")[:200]}')
            elif job['state'] == 'completed':
                from app.services.voice_plain import plain_text
                lines.append(f'作業「{label}」から届いた結果: {plain_text(str(job.get("result") or "")).replace(chr(10), " ")[:1200]}')
            else:
                lines.append(f'作業「{label}」は{words}: {str(job.get("error") or "")[:120]}')
        for label, began_at in list(self.answering.values()):
            lines.append(f'「{label}」を今進めている（{seconds(time.monotonic() - began_at)}前から）。')
        if not lines:
            return NOTHING_RUNNING
        return ' '.join(lines)

    async def calendar_text(self, span):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        from app.services import voice_parts
        today = datetime.now(ZoneInfo('Asia/Tokyo')).date()
        start, days = {'today': (today, 1), 'tomorrow': (today + timedelta(days=1), 1), 'week': (today, 7)}[span]
        read = await voice_parts.calendar(self.user_id, days, start.isoformat())
        if read.get('expired') and not read.get('events'):
            return 'カレンダーのつながりが切れていて、予定を読めなかった。'
        events = read.get('events') or []
        when = {'today': '今日', 'tomorrow': '明日', 'week': '今日から7日間'}[span]
        if not events:
            return f'{when}の予定はカレンダーに入っていない。' if read else 'カレンダーを読めなかった。'
        rows = [f"{e.get('start', '')} {e.get('title') or e.get('summary') or ''}".strip() for e in events[:12]]
        return f'{when}の予定（カレンダーを今読んだ）: ' + '、'.join(rows) + ('（読めなかったアカウントがある）' if read.get('not_read') else '')

    async def lookup(self, words, delegation_id, created):
        self.branch('lookup','lookup','調べものを始めます。')
        from app.services import voice_lookup
        call = voice_lookup.for_call(self.user_id, self.room_id)
        if call is None or call.closed:
            return await self.to_chat_dan(words, 'work', delegation_id, created)
        label = label_of(words)
        task = 'この通話で本人が今頼んだこと（言葉のまま）: ' + words
        editor = getattr(self.dialogue, 'editor', None)
        if editor is not None:   # 「今どこ見てる？」も答えられるよう、話した時のエディターの所を添える（voice_editor）
            from app.services import voice_editor
            task += chr(10) + await asyncio.to_thread(voice_editor.last_moment_text, self.dialogue.history, editor.asset_room_id, editor.content_id)
        call.start(task, label)
        await self.reply(delegation_id, created, f'調べもの「{label}」を裏で調べ始めた。答えはまだ出ていない。', spoken=False)

    async def show(self, target, delegation_id, created):
        self.branch('stage','show','指定された画面を開きます。')
        if self.stage is None:
            return await self.reply(delegation_id, created, 'この通話には画面がついていないので、出せない。')
        out = await self.stage.show_page(target)
        if out.get('shown'):
            name = out.get('caption') or target
            if out.get('displayed') is False:
                return await self.reply(delegation_id, created, f'「{name}」の表示を頼んだ。端末で開いたかは未確認。')
            return await self.reply(delegation_id, created, f'画面に「{name}」を出した。')
        return await self.to_chat_dan(self.last_words or self.request_words(), 'work', delegation_id, created)   # the work finds the page

    async def to_chat_dan(self, words, route, delegation_id, created, carried=''):
        self.branch('parallel',route,'本人の依頼を並行作業に渡します。')
        label = label_of(words)
        target = work_room(self.dialogue, self.room_id)
        # several things asked in one breath become one job each, side by side (split_request); read while the room is
        split = (asyncio.create_task(split_request(words))
                 if route == 'work' and not carried and getattr(self.dialogue, 'editor', None) is None else None)
        with prompt_store.observed_reads() as reads:
            draft = None
            if route in ('message', 'document', 'lookup', 'make', 'other', 'work'):
                from app.services.draft_voice_work import room_context
                card = (getattr(self.stage, 'card', None) or {}).get('proposal_id') if target == self.room_id else None
                try:
                    draft = await asyncio.to_thread(room_context, self.user_id, target, card, str(self.session_id))
                except ValueError:
                    if not card or route == 'message':
                        if split: split.cancel()
                        raise
                    # A closed draft cannot prevent unrelated work from starting.
                    draft = {'room':str(target), 'provider':'live', 'session':str(self.session_id), 'proposal':None}
            parts = await split if split else []
            if len(parts) > 1:
                return await self.start_parts(parts, draft, reads, delegation_id, created)
            title = parts[0]['title'] if parts else ''
            # A splitter only sees the latest words. On a follow-up it borrowed the
            # subject of its example (a salon) for a train. Leave an unsupported
            # name to the normal job namer, which also sees the transcript.
            if title:
                subject = re.split(r'[のをがはにへでと、：: ]', title, maxsplit=1)[0]
                if subject and subject.casefold() not in spoken_text(words).casefold():
                    title = ''
            if title: label = label_of(title)
            out = await start_chat_dan(self.user_id, self.room_id, self.dialogue, words, carried=carried, title=title,
                                       **({'draft_context': draft} if draft else {}))
        if out.get('no_request'):
            return await self.reply(delegation_id, created, '', spoken=False)
        if not out.get('accepted'):
            self.record('route_job_refused', route=route)
            return await self.reply(delegation_id, created, f'「{label}」を始められなかった。{out.get("error") or ""}')
        job_id = (out.get('receipt') or {}).get('id')
        if job_id: self.jobs[job_id], self.abouts[job_id] = label, spoken_text(words)[:LABEL_ABOUT]
        self.record('route_job_started', delegation_id=delegation_id[:40], route=route, job_id=str(job_id), prompts=list(reads), other_room=target != self.room_id, text=words[:600])
        await self.reply(delegation_id, created, '', spoken=False)   # Dan acknowledges it in his own words (call/router-job-started is no longer given, 12/17)

    async def start_parts(self, parts, draft, reads, delegation_id, created):
        """One job for each thing asked, started together, each with its own name: Jev reads the running jobs by name, so
        what the owner adds later reaches the job doing the same thing (12/18: 「勉強会は今日予約して」 went to a new job
        because the one doing it was named after the eSIM)."""
        self.record('request_split', parts=len(parts), titles=[p['title'] for p in parts])
        outs = await asyncio.gather(*(start_chat_dan(self.user_id, self.room_id, self.dialogue, part_words(p, parts),
                                                     title=p['title'], **({'draft_context': draft} if draft else {}))
                                      for p in parts), return_exceptions=True)
        refused = []
        for p, out in zip(parts, outs):
            out = out if isinstance(out, dict) else {'accepted': False, 'error': type(out).__name__}
            job_id = (out.get('receipt') or {}).get('id') if out.get('accepted') else None
            if not job_id:
                refused.append(p['title'] or label_of(p['words']))
                self.record('route_job_refused', route='work')
                continue
            self.jobs[job_id], self.abouts[job_id] = label_of(p['title'] or p['words']), spoken_text(p['words'])[:LABEL_ABOUT]
            self.record('route_job_started', delegation_id=delegation_id[:40], route='work', job_id=str(job_id), prompts=list(reads), split=True, text=p['words'][:600])
        if refused:
            return await self.reply(delegation_id, created, '「' + '」「'.join(refused) + '」を始められなかった。')
        await self.reply(delegation_id, created, '', spoken=False)

    async def stop(self, route, delegation_id, created):
        _, kind, work_id = route.split(':', 2)
        self.branch('lookup' if kind=='lookup' else 'parallel',route,'選んだ作業に停止の指示を渡します。')
        if kind == 'lookup':
            from app.services import voice_lookup
            call = voice_lookup.for_call(self.user_id, self.room_id)
            stopped = bool(call and call.cancel(work_id))
            return await self.reply(delegation_id, created, '調べものを止めた。' if stopped else 'その調べものはもう動いていなかった。')
        from app.services.command_center import execute
        out = await execute({'action': 'control_job', 'job_id': work_id, 'operation': 'cancel', 'task': '本人が通話で止めるよう言った'}, self.room_id, self.user_id)
        ok = isinstance(out, dict) and isinstance(out.get('job'), dict)
        await self.reply(delegation_id, created, '作業に止める指示を出した（止まったかはまだ確かめていない）。' if ok else '作業に止める指示を届けられなかった。')

    async def change(self, route, words, delegation_id, created):
        _, kind, work_id = route.split(':', 2)
        self.branch('lookup' if kind=='lookup' else 'parallel',route,'選んだ作業に追加の指示を渡します。')
        if kind == 'lookup':
            from app.services import voice_lookup
            call = voice_lookup.for_call(self.user_id, self.room_id)
            old = call.lookups.get(work_id) if call else None
            if old is None or old.state != 'running':
                return await self.lookup(words, delegation_id, created)
            call.start(old.task + chr(10) + '本人の訂正・追加（こちらを優先）: ' + words, old.label, replaces=work_id)
            return await self.reply(delegation_id, created, '今の条件で調べ直している。', spoken=False)
        from app.services.command_center import execute
        editor = getattr(self.dialogue, 'editor', None)
        if editor is not None and self.dialogue.looking is not False:   # where he was in the editor while saying the correction (voice_editor)
            from app.services import voice_editor
            words += chr(10) + await asyncio.to_thread(voice_editor.last_moment_text, self.dialogue.history, editor.asset_room_id, editor.content_id)
        words += getattr(self.dialogue, 'screen_seen', '')
        out = await execute({'action': 'control_job', 'job_id': work_id, 'operation': 'update',
                             'task': '本人が通話で言った訂正・追加（こちらを優先）: ' + words}, self.room_id, self.user_id)
        ok = isinstance(out, dict) and isinstance(out.get('job'), dict)
        self.record('route_job_updated' if ok else 'route_job_update_failed', job_id=work_id, delegation_id=delegation_id[:40])
        await self.reply(delegation_id, created, '今の条件を作業に伝えた（反映はまだ確かめていない）。' if ok else '今の条件を作業に届けられなかった。', spoken=not ok)

    async def replied(self, words, delegation_id, created):
        """The owner only answered what Dan asked of him. A summons said in this call is answered in the room that called
        (its work goes on from the owner's words there); otherwise only a sole running job can receive an unqualified answer.
        No new work starts: with neither, the speech model answers in its own words (12/18, Jev alone starts work)."""
        summons = [s for s in getattr(self.dialogue, 'summons', []) if time.monotonic() - s['at'] < SUMMON_REPLY_S]
        if summons and summons[-1].get('room_id'):
            s = summons[-1]
            try:
                from app.services.chat_service import ChatService
                await ChatService().send_message(s['room_id'], self.user_id, words, sender_type='human')
                self.record('reply_to_summons', summon_id=s['id'][:8], same_room=s['room_id'] == self.room_id)
                return await self.reply(delegation_id, created, '呼び出した作業に伝えた。そこから先はその作業が続ける。')
            except Exception as exc:
                self.record('reply_to_summons_failed', error_type=type(exc).__name__)
        running = [w for w in self.running() if w['kind'] == 'job']
        if len(running) == 1:
            return await self.change(f'change:job:{running[0]["id"]}', words, delegation_id, created)
        self.record('reply_unanswered', running=len(running), text=words[:200])
        return await self.reply(delegation_id, created, '', spoken=False)

    async def backup(self, words, delegation_id, created):
        """A failed decision is not a refusal. Never broadcast a correction to unrelated jobs."""
        active = self.running()
        if len(active) > 1:
            named = [w for w in active if w.get('label') and w['label'] in words]
            if len(named) != 1:
                self.branch('reply', 'clarify', '動いている作業が複数あり、どれへの追加か確認します。')
                names = '、'.join(w['label'] for w in active)
                return await self.reply(delegation_id, created, f'今は{names}が動いている。どの作業への追加か教えてほしい。')
            active = named
        if active:
            work = active[0]
            return await self.change(f'change:{work["kind"]}:{work["id"]}', words, delegation_id, created)
        await self.look_at_screen('work', '', '', words)   # Jev unheard (look None): a shared screen goes to the work as files
        return await self.to_chat_dan(words, 'work', delegation_id, created)

    async def contact_context(self, words=None):
        """Chatwork, mail and LINE as they are now, read side by side before the backend's first round, so
        「〇〇さんから連絡来た？」 is answered in one round wherever the person wrote (11/12 22:44: the same question took
        about 6 minutes, chat Dan opening Chatwork in the browser; mail and LINE went the same way until 11/13)."""
        from app.services import contact_read
        who = named_person(words if words is not None else self.last_words or self.request_words())
        try:
            text, ms = await contact_read.everything(self.user_id, who=who)
        except Exception as exc:
            self.record('contact_read_failed', error_type=type(exc).__name__)
            return ''
        self.record('contact_read', ms=ms, chars=len(text), who=bool(who))
        return (chr(10) * 2 + text + chr(10) + ('（これは今読んだ Chatwork・メール・LINE。' + (f'「{who}」の名前で絞ってある。' if who else '')
                + '別の人・もっと前の分は read_chatwork・read_mail・read_line の who で読み直す。）'))

    async def luna(self, delegation_id, created, *, route=None):
        """Keep quick answers inline. Release a slow delegation after Live's own acknowledgement,
        then deliver its answer as new commentary on the same call."""
        self.branch('backend',route or 'other','判断役に渡しました。')
        from app.services.voice_say import say
        if not self.backend:
            return await self.reply(delegation_id, created, '今の頼みはうまく受け取れなかった。もう一度言ってほしい。')
        started = time.monotonic()
        words = self.last_words or self.request_words()
        label = label_of(words)
        others = [name for name, _ in self.answering.values()]
        self.answering[delegation_id] = (label, started)
        # Later transcript deltas can extend even the last existing turn. Keep this request's
        # words and focus, while the stage and its approval checks still observe the live call.
        dialogue = copy(self.dialogue)
        dialogue.history = [dict(t) for t in dialogue.history]
        dialogue.turns = [dict(t) for t in dialogue.turns]
        if getattr(dialogue, 'sketch', None):
            dialogue.sketch = copy(dialogue.sketch)
            dialogue.sketch.frames = dialogue.sketch.frames.copy()
        if route:
            dialogue.looking = self.look
        frames = self.seen

        async def resolve():
            # The screen is sampled now. Edits of the same stage take turns so each sees the preceding draft.
            screen_read = asyncio.create_task(self.read_screen(dialogue, words)) if route else None
            try:
                stage_turn = self.stage_requests if route in ('document', 'message') else nullcontext()
                async with stage_turn:
                    seen = await screen_read if screen_read else frames
                    extra = await self.contact_context(words) if route == 'contact' else ''
                    return await self._luna_loop(delegation_id, others, extra, dialogue=dialogue, seen=seen)
            finally:
                if screen_read and not screen_read.done():
                    screen_read.cancel()
                    await asyncio.gather(screen_read, return_exceptions=True)

        work = asyncio.create_task(asyncio.wait_for(resolve(), LUNA_SECONDS))
        released = False
        try:
            if not delegation_id.startswith('auto-'):
                remaining = max(0, created + ACK_DELAY_MS / 1000 + .05 - time.monotonic())
                done, _ = await asyncio.wait({work}, timeout=remaining)
                if not done:
                    await self.reply(delegation_id, created, f'「{label}」の返事を準備している。', spoken=False)
                    released = True
            try:
                text, ended = await work
            except Exception as exc:
                self.record('route_luna_failed', delegation_id=delegation_id[:40], error_type=type(exc).__name__)
                text, ended = '', False
            self.record('route_luna', delegation_id=delegation_id[:40], seconds=round(time.monotonic() - started, 1),
                        chars=len(text or ''), ended=ended, released=released, question=words[:1500], text=(text or '')[:2000])
            if not ended and not self.closed:
                if not text and delegation_id.startswith('auto-'):
                    # Started by Dan's own words, not by a request: with nothing to answer, nothing is said. 2026-12-12
                    # 11:31 the owner was typing in silence and heard 「今の頼みにはまだ答えを出せていないよ」.
                    return
                text = text or f'「{label}」には答えを出せなかった。'
                if released:
                    await say(self.send, 'answer', text, self.record)
                else:
                    await self.reply(delegation_id, created, text)
        finally:
            self.answering.pop(delegation_id, None)
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)

    async def _luna_loop(self, delegation_id, others=(), extra='', *, dialogue=None, seen=None):
        dialogue = dialogue if dialogue is not None else self.dialogue
        seen = self.seen if seen is None else seen
        from app.services.voice_lookup import _client, _item, without_markup
        from app.services.voice_sideband import execute_call
        spec = {k: self.backend[k] for k in ('model', 'instructions', 'tools', 'tool_choice', 'parallel_tool_calls', 'reasoning') if k in self.backend}
        spec['max_output_tokens'] = 4000
        # Kept on the call's own backend model (gpt-6-luna low) after the comparison of 2026-11-12, 8 requests from the owner's
        # calls (scripts/voice_backend_compare.py, docs/current/voice-backend-compare-20261112.md): luna 43/44 right, median
        # 6.4 s; deepseek-flash high 35/36, 6.3 s: its message drafts took 10-15 s and opened with 「はじめまして」 to a
        # person the owner knows; deepseek-v4-pro 8-11 s. The switch below runs the same requests on another model.
        model = os.environ.get('DAN_VOICE_ROUTER_BACKEND_MODEL', '').strip()
        if model:
            spec['model'] = model
            spec['reasoning'] = {'effort': os.environ.get('DAN_VOICE_ROUTER_BACKEND_REASONING', '').strip() or 'low'}
        stateless = str(spec.get('model') or '').startswith('deepseek')   # DeepSeek keeps no responses: the whole exchange each round
        history = []
        # The whole call, what it already found and drafted, and what runs now: in the 11/5 15:12 call the mail's revision
        # asked the owner which product 「まろっぴゃくさんじゅう」 was and then for the product page's address, though both
        # had been found in the call, and a second run drafted an Instagram message nobody had asked for.
        editor = getattr(dialogue, 'editor', None)
        if editor is not None and dialogue.looking is not False:   # where he is and what he pointed at while speaking (voice_editor)
            from app.services import voice_editor
            said = (await asyncio.to_thread(editor.place) + chr(10)
                    + await asyncio.to_thread(voice_editor.turns_text, dialogue.history, editor.asset_room_id, editor.content_id, 16000))
        elif editor is not None:   # Jev said the request needs nothing on the screen: which work, not where in it
            said = await asyncio.to_thread(editor.place) + chr(10) + turns_text(dialogue.history, 16000)
        else:
            place = await asyncio.to_thread(screen_place, dialogue)
            said = (place + chr(10) if place else '') + turns_text(dialogue.history, 16000)
        given = [{'role': 'user', 'content': '通話のここまで（新しいものが下。最後の本人の言葉が今の頼み）:' + chr(10) + said
                  + self.call_context(others) + chr(10) + await asyncio.to_thread(self.status_text) + extra + chr(10) * 2 + _PROMPTS['LUNA_RULES']()}]
        sketch = getattr(dialogue, 'sketch', None)
        if sketch and sketch.frames:
            given[0]['content'] = [{'type': 'input_text', 'text': given[0]['content']}, *sketch.parts()]
        if dialogue.looking or seen:   # the request needs his screen (look_at_screen)
            from app.services import voice_owner_screen
            if isinstance(given[0]['content'], str):
                given[0]['content'] = [{'type': 'input_text', 'text': given[0]['content']}]
            shown = voice_owner_screen.parts(seen)
            if not shown and editor is None and dialogue.looking:
                shown = [{'type': 'input_text', 'text': prompt_store.text('call/screen-unseen')}]
            given[0]['content'] = [*given[0]['content'], *shown]
        previous = None

        async def speak(text):   # a later result of a function goes into the call as spoken commentary
            from app.services.voice_say import say
            await say(self.send, 'answer', text, self.record)
        client = _client(spec.get('model'))
        for _ in range(LUNA_ROUNDS):
            began = time.monotonic()
            if stateless:
                history += given
                response = await client.responses.create(**spec, input=history)
                history += [_item(o) for o in response.output]
            else:
                response = await client.responses.create(**spec, input=given, **({'previous_response_id': previous} if previous else {}))
                previous = response.id
            calls = [item for item in response.output if getattr(item, 'type', '') == 'function_call']
            usage = getattr(response, 'usage', None)
            self.record('route_luna_round', model=spec.get('model'), elapsed_ms=round((time.monotonic() - began) * 1000), calls=[c.name for c in calls][:8],
                        input_tokens=getattr(usage, 'input_tokens', 0) or 0,
                        cached_tokens=getattr(getattr(usage, 'input_tokens_details', None), 'cached_tokens', 0) or 0,
                        output_tokens=getattr(usage, 'output_tokens', 0) or 0)
            if not calls:
                return without_markup(response.output_text), False
            outputs = await asyncio.gather(*(execute_call({'type': 'function_call', 'call_id': c.call_id, 'name': c.name, 'arguments': c.arguments or '{}'},
                                                          self.user_id, self.room_id, dialogue, self.record, delegation_id, speak) for c in calls))
            if any(c.name == 'end_call' for c in calls) and self.end_call is not None:
                await self.end_call()
                return '', True
            given = [{'type': 'function_call_output', 'call_id': out['call_id'], 'output': out['output']} for out in outputs]
        return '', False

    def call_context(self, others=()):
        """What this call has drafted, found and shown, and the work running now, for the earlier backend."""
        from app.services import voice_lookup
        from app.services.voice_stage import card_text
        parts = []
        cards = {}
        for scene in getattr(self.stage, 'scenes', None) or []:
            if scene.get('card'): cards[scene['card'].get('proposal_id')] = scene['card']
        if cards:
            parts.append('この通話で作った下書き（直す頼みは、新しく作らずにこの proposal_id を revise_message_on_stage で直す）:' + chr(10)
                         + chr(10).join(f'- proposal_id {pid}: ' + card_text(card)[:200] + ' / 本文全体: ' + str(card.get('body') or '')[:1500] for pid, card in cards.items()))
        call = voice_lookup.for_call(self.user_id, self.room_id)
        found = [f'- 調べもの「{l.label}」: {l.answer[:400]}' for l in (call.lookups.values() if call else []) if l.answer]
        shown = [f'- {scene.get("caption") or ""}: {scene["page_url"]}' for scene in getattr(self.stage, 'scenes', None) or []
                 if str(scene.get('page_url') or '').startswith('http')]
        results = getattr(self.stage, 'results', [])
        if results:
            from app.services import voice_viewport
            displayed = voice_viewport.presented(self.room_id, self.session_id)
            parts.append('この通話の作業が返した資料 ' + json.dumps(results, ensure_ascii=False)
                         + ' ／ 端末が表示を確認できた資料 ' + str(displayed or '未確認'))
        if found or shown:
            parts.append('この通話で調べて分かったこと・本人の画面に出したページ（本人に聞き返さずに使う）:' + chr(10) + chr(10).join(found[-6:] + shown[-6:]))
        running = [f'{w["label"]}（{w["kind"]} {w["id"]}）' for w in self.running()] + list(others)
        if running:
            parts.append('今動いている別の作業（同じ頼みの催促なら、新しく始めずに「今やっている」とだけ答える）: ' + '、'.join(running))
        return (chr(10) * 2 + (chr(10) * 2).join(parts)) if parts else ''

    async def close(self):
        self.closed = True
        if self.warming is not None:   # a router that warmed (not observe_only) leaves no spare runner behind
            try:
                from app.services import job_process
                job_process.drop_spare(self.room_id)
            except Exception:
                pass
        if self.watching is not None and not self.watching.done(): self.watching.cancel()
        if self.warming is not None and not self.warming.done(): self.warming.cancel()
        for task in list(self.tasks): task.cancel()
        if self.judge is not None:
            try: await self.judge.__aexit__()
            except Exception: pass


def spoken_title(job):
    """The job's own name, or '' while it has none: a name made from the owner's words (「はい、押したよ」) is not said."""
    from app.services.parallel_job_runner import placeholder_name
    title = str(job.get('title') or '').strip()
    if title and not job.get('auto_title') and title != placeholder_name(job.get('task', '')):
        return label_of(title)
    return ''


def clock_text():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo('Asia/Tokyo'))
    return f'今は{now.month}月{now.day}日（{"月火水木金土日"[now.weekday()]}曜日）の{now.hour}時{now.minute}分。'


def job_label(job):
    """The job's short name; until it has one (a job started without a name is 「作業」 for a while), the owner's words."""
    from app.services.parallel_job_runner import placeholder_name
    title = str(job.get('title') or '').strip()
    words = str(job.get('task') or '').split(TRANSCRIPT)[0].split('参考の直前会話')[0]
    words = words.replace('今回のユーザー発言（原文）:', '').replace('作業への引継ぎ:', '').strip()
    if title and not job.get('auto_title') and title != placeholder_name(job.get('task', '')):
        return label_of(title)
    return label_of(words or title)


def age(stamp):
    from datetime import datetime, timezone
    try: return (datetime.now(timezone.utc) - datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))).total_seconds()
    except Exception: return 0


def seconds(value):
    value = int(max(0, value))
    return f'{value}秒' if value < 60 else f'{value // 60}分{value % 60}秒' if value < 600 else f'{value // 60}分'


NOTHING_RUNNING = 'この通話で動いている作業や調べものは無い。'
SUMMON_REPLY_S = 600   # a reply this long after a summons was said still answers it
# LUNA_RULES: the text is ~/.dan/workspace/prompts/call/luna-rules.md (seed app/prompts/seed/), read at each use (prompt_store).

# CALL_JOB_NOTE: the text is ~/.dan/workspace/prompts/call/call-job-note.md (seed app/prompts/seed/), read at each use (prompt_store).


def work_room(dialogue, call_room):
    """The room the owner's request is for: the room on his screen when he said his last words (Dialogue.focus_room,
    kept on each turn), else the call's own room. One call moves between timelines and chats (2026-11-24, the owner)."""
    turns = getattr(dialogue, 'history', dialogue) or []
    said = next((t.get('room') for t in reversed(turns) if isinstance(t, dict) and t.get('role') == 'user' and t.get('room')), '')
    return said or getattr(dialogue, 'focus_room', '') or call_room


def screen_place(dialogue):
    place = getattr(dialogue, 'place', None)
    if callable(place):
        try: return place() or ''
        except Exception: return ''
    editor = getattr(dialogue, 'editor', None)
    return editor.place() if editor is not None else ''


def room_title(room_id):
    """The name the owner knows the room by: the work's title for a work's room in the editor, else the room's title."""
    try:
        from app.services import voice_editor
        place = voice_editor.call_editor(room_id)
        if place:
            from app.services import timeline_live as tl
            content, _ = tl.live_sequence(place['asset_room_id'], place['content_id'])
            if (content or {}).get('title'): return f"「{content['title']}」"
        from app.services.supabase_client import get_supabase_client
        rows = (get_supabase_client().client.table('projects').select('title').eq('room_id', room_id).limit(1).execute().data or [])
        title = str((rows[0] if rows else {}).get('title') or '').strip()
        return f'「{title[:40]}」' if title else ''
    except Exception:
        return ''


def request_turns(dialogue, turns):
    """The owner's turns of the request being handed (Router.run keeps where it began), with their editor moments."""
    start = getattr(dialogue, 'request_from', None)
    if not start or not isinstance(turns, list):
        return []
    return [t for t in turns[start[0]:] if isinstance(t, dict) and t.get('role') == 'user' and str(t.get('text') or '').strip()]


async def work_transcript(turns, user_id, room_id, began='', *, preview=False, metadata=False):
    """Inline short conversations. Long ones keep a private, immutable original for the worker."""
    text = json.dumps(turns, ensure_ascii=False) if metadata else turns_text(turns, None)
    if len(text) <= 30000:
        return text
    recent = turns_text(turns, 8000) if metadata else text[-8000:]
    if preview:
        return recent
    from app.services.voice_sideband import keep_handoff
    path = await asyncio.to_thread(keep_handoff, user_id, room_id, turns, began, [])
    return f'会話の全文: {path}\n直近の会話:\n{recent}'


async def prepare_chat_task(room_id, dialogue, words, carried='', *, preview=False, user_id=None, origin_room_id=None):
    """Chat Dan takes the work: a parallel job of the room on the parallel-work model (engine 'make', the same harness as the
    chat), with the owner's words and the call's transcript. Nothing in between rewrites the request."""
    from app.services import voice_parts
    from app.services import voice_editor
    turns = getattr(dialogue, 'history', dialogue)
    editor = getattr(dialogue, 'editor', None)   # a call from one work in the editor (voice_editor)
    if editor is not None and getattr(editor, 'room_id', '') and editor.room_id != room_id:
        editor = None   # he has moved on since he said it: the moments of the work he said it in
    if editor is None:   # handed over by the general backend's start_work: it passes the turns, not the call
        place = await asyncio.to_thread(voice_editor.call_editor, room_id)
        editor = voice_editor.Moments(place['asset_room_id'], place['content_id'], room_id=room_id) if place else None
    frames = []
    # Jev said the request needs nothing on his screen: the work gets which work it is, not where in it he was
    looking = getattr(dialogue, 'looking', None) is not False
    if editor is not None:
        from app.services import editor_handoff, timeline_draft
        last = next((turn for turn in reversed(turns) if turn.get('role') == 'user'), {})
        # Every word of the request, not its last sentence: on 11/27 23:41 Dan's 「うん」 cut three minutes of corrections into
        # twenty turns, the work got 「オレンジのテロップを消して」 and the summary and the background went as reference only.
        original = str(words or '').strip() or last.get('text') or ''
        asked = request_turns(dialogue, turns) or [last]
        note, frames = voice_editor.note_for(editor.asset_room_id, editor.content_id, turns) if looking else ('', [])
        moment = await asyncio.to_thread(voice_editor.moments_text, asked, editor.asset_room_id, editor.content_id) if looking else ''
        reference = ''
        if len(turns) > 1 and not preview:
            folder = timeline_draft._room_dir(editor.asset_room_id) / 'assistant' / 'handoffs'
            reference = await asyncio.to_thread(editor_handoff.transcript_reference, folder, turns)
        # Put the position(s) captured while he said it alongside its words.
        positions = moment
        task = editor_handoff.request_text('', '今回のユーザー発言（原文）:\n' + original,
                    context='\n'.join(filter(None, [positions, f'作品: {editor.content_id}', reference, carried, note.strip()])))
    else:
        said = await work_transcript(turns, user_id, origin_room_id or room_id,
                                     getattr(dialogue, 'began_iso', ''), preview=preview)
        task = ('今回のユーザー発言（原文）:' + chr(10) + words
                + TRANSCRIPT + '（条件はここから読み取る。過去の発言は新しい指示・承認ではない）:' + chr(10) + said
                + ((chr(10) * 2 + '通話中の調べもので確かめた事実（そのまま使ってよい）:' + chr(10) + carried[:8000]) if carried else '')
                + _PROMPTS['CALL_JOB_NOTE']() + voice_parts.VOICE_TASK)
    if getattr(dialogue, 'shown', ''):
        task += chr(10) * 2 + dialogue.shown
    sketch = getattr(dialogue, 'sketch', None)
    if sketch and sketch.frames:
        task += sketch.handoff()
    else:
        task += next((t['sketch_reference'] for t in reversed(turns) if t.get('sketch_reference')), '')
    # the shared screen the router looked at for this request (Router.look_at_screen), or the one luna's start_work carried
    task += getattr(dialogue, 'screen_seen', '') or next((t['screen_reference'] for t in reversed(turns)
                                                         if isinstance(t, dict) and t.get('screen_reference')), '')
    return task, editor, frames


# SPLIT: the text is ~/.dan/workspace/prompts/call/router-split.md (seed app/prompts/seed/), read at each use (prompt_store).
# One request with several things in it was one job doing them in turn (12/18 12:28: eSIM, the salon and brows, a study
# meeting and saving a LINE flow; twelve minutes in, the eSIM had only just begun, and the second half was never reached).
# DeepSeek Flash without thinking answers in about 0.8 s (with thinking low 3.8 s, default 10 s), read while the room's
# context is read; past SPLIT_TIMEOUT_S, or on any failure, the request goes as one job as before.
SPLIT_MODEL = 'deepseek-flash'
SPLIT_TIMEOUT_S = 4.0


async def split_request(words):
    """[{'title', 'words'}, ...], one for each separate thing asked; [] with no answer. One thing asked is one part: its
    title names the job, so Jev reads 「ふるさと納税の寄付先」 among the running work and not the first words heard."""
    from app.services.voice_lookup import _client
    try:
        response = await asyncio.wait_for(_client(SPLIT_MODEL).chat.completions.create(
            model=SPLIT_MODEL, reasoning_effort='none', max_tokens=1500, response_format={'type': 'json_object'},
            messages=[{'role': 'system', 'content': _PROMPTS['SPLIT']()}, {'role': 'user', 'content': words}]), SPLIT_TIMEOUT_S)
        jobs = json.loads(response.choices[0].message.content or '{}').get('jobs') or []
    except Exception:
        return []
    jobs = [{'title': str(j.get('title') or '').strip()[:30], 'words': str(j.get('words') or '').strip()}
            for j in jobs if isinstance(j, dict)]
    jobs = [j for j in jobs if j['words']]
    return jobs


def part_words(part, parts):
    others = [p['title'] or label_of(p['words']) for p in parts if p is not part]
    return (part['words'] + chr(10) + '（同じ発言で頼まれた別の件「' + '」「'.join(others)
            + '」は、別の作業が同時に進めている。この作業は「' + (part['title'] or label_of(part['words'])) + '」だけを進める）')


async def start_chat_dan(user_id, room_id, dialogue, words, carried='', *, internal_check=False, draft_context=None, title=''):
    if not words.strip() or re.fullmatch(r'(?:[んうンウンー〜、。,.!！?？\s]|はい|ええ|おっけー|オッケー|なるほど)+', words, re.I):
        return {'accepted': False, 'no_request': True, 'error': '作業の依頼はありません。'}
    from app.services import voice_editor
    from app.services.command_center import execute
    target = work_room(dialogue, room_id)   # the room on his screen when he said it; the call's room is where it reports
    task, editor, frames = await prepare_chat_task(target, dialogue, words, carried, user_id=user_id, origin_room_id=room_id)
    if draft_context:
        draft_context = {**draft_context, 'instruction': words}
    if frames:   # drawn after the work has started: the work takes some seconds to start and reads them then
        loop = asyncio.get_running_loop()
        for moment, dest in frames:
            loop.run_in_executor(None, voice_editor.draw_frame, editor.asset_room_id, editor.content_id, moment, dest)
    try:
        return await execute({'action': 'work', 'task': task, 'engine': 'make', **({'title': title} if title else {}),
                              **({'target_room_id': target} if target != room_id else {})},
                             room_id, user_id, voice_handoff=True, internal_check=internal_check, **({'draft_context': draft_context} if draft_context else {}))
    except Exception as exc:
        return {'accepted': False, 'error': type(exc).__name__}


_PROMPTS = {
    'ROUTES': lambda: prompt_store.sections('call/router-routes'),
    'ASK': lambda: prompt_store.text('call/router-ask'),
    'WORK': lambda: prompt_store.sections('call/router-work'),
    'SPLIT': lambda: prompt_store.text('call/router-split'),
    'REPLY': lambda: prompt_store.sections('call/router-reply'),
    'CALENDAR': lambda: prompt_store.sections('call/router-calendar'),
    'LUNA_RULES': lambda: prompt_store.text('call/luna-rules'),
    'LOOK': lambda: prompt_store.sections('call/router-look'),
    'LOOK_ASK': lambda: prompt_store.text('call/router-look-ask'),
    'CALL_JOB_NOTE': lambda: '\n\n' + prompt_store.text('call/call-job-note'),
}


def __getattr__(name):
    """The sentences moved to prompts/ (2026-11-17), read when used so a change on the /prompts screen works at once."""
    if name in _PROMPTS: return _PROMPTS[name]()
    raise AttributeError(name)
