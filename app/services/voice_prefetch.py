"""Searching before the owner finishes speaking (2026-10-23).

A call's backend model asks for web_search only after the owner has stopped speaking and the speech model has handed the
turn over, and the search then takes 3-5 s. The sideband hears the owner's words while they are spoken
(session.input_transcript.delta), so the question can be recognised mid-sentence and the search started at once; when the
backend asks for the same search, the result is already there or on its way.

Recognising: Jev (one choice among search / read / work / talk / wait, about 0.15 s). Compared on 60 partial Japanese
utterances on 2026-10-23 (docs/current/search-deepseek-20261023.md): Jev 58/60 with every search found and none taken
wrongly, OpenAI Decisions 54/60 (one non-search taken for a search, and it spends the OpenAI balance a call runs on),
deepseek-flash 53/60 at 0.9 s, keyword rules 13/60 on words they were not written for. When Jev is unavailable,
deepseek-flash recognises instead. Neither writes the query: the words heard so far are the question, and web_search
writes its own queries from it.

Searches and a fixed allowlist of reads start early. Work only preloads the operation catalogue. Anything that
sends, pays, books or changes something still waits for the finished request and the owner's approval.
Reads require equal effective function arguments, an unchanged utterance, the same call/room/owner and a five-second
TTL. Failed or late guesses are discarded. DAN_VOICE_PREFETCH_READ=0 disables the added reads independently.

Once a turn is known to be a search, its growing words are searched again without judging (up to 3 searches a turn), so
the newest search is close to the finished sentence.

A result is used only for the same request and only once: the owner's words since the searched part may only be an ending
(「って」「教えて」「いくら？」). 「明日の天気って…いや明後日」 adds words, so the early result is dropped and the backend's
own search runs. The backend's query is not compared word by word: it rewrites the owner's words (「ドル円」 became
「USD JPY 為替レート」 in the 2026-10-23 test call), and the first search of the turn is the owner's question. That holds only
while the search is the backend's first step for the question: after another function (places for 「近くのラーメン屋」,
get_location for a weather without a place) its web_search asks something narrower that the owner's words did not, so it
runs on its own (2026-10-24 review: the ramen question's later web_search had been handed the whole question's result).

Switch: DAN_VOICE_PREFETCH=0. Logged as metadata only (counts and times, no words), like the rest of the sideband.
"""
import asyncio
import json
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TO_SEE = re.compile(r'出し|出て|見せ|見たい|みせ|開い|開け|映し|表示|画面|エディタ|タイムライン|サムネ|台本|動画|案')
MIN_CHARS = 6          # 「えーと」「あのさ」 are not judged
STEP_CHARS = 3         # judge again once the words grew by this much
RESEARCH_CHARS = 4     # a turn known to be a search is searched again once its words grew by this much
PER_TURN = 3           # searches started early for one turn of the owner, at most
KEEP_SECONDS = 90
READ_SECONDS = 5  # live status must not be answered with an old snapshot
READS = {'job_status': '今動いている作業の様子',
         'calendar_today': '今日の予定', 'calendar_tomorrow': '明日の予定',
         'calendar_week': '今日から7日間の予定',
         'search_records': '前の会話や作業の記録を読む',
         'room_files': 'この部屋のファイル一覧を読む',
         'none': '上のどれにも正確に当てはまらない、日付や対象がまだ曖昧、取り消し・言い直し'}
KINDS = {'search': 'ウェブで公開されている情報を調べる話（天気・値段・営業時間・ニュース・店・発売日など）',
         'read': '本人の情報を読む・思い出す質問。今の作業はどうなってる、予定、メール、保存した住所、前の会話や相談で何を決めたか、この部屋のファイルや資料、アカウントの中身を確認する。変更や新しい制作は頼んでいない。',
         'work': '新しい作業や変更を実行してほしい依頼（直して・作って・差し替えて・下書きして・リマインドを入れて）。今ある作業の状況を聞くだけならread。',
         'talk': '今ここで考える相談・雑談・返事・お礼・言い直し。過去の相談で何を決めたかを思い出す質問はread。',
         'wait': 'まだ言い始めたばかりで、何の話か分からない'}
ASK = '通話で本人が話している途中の言葉（言い終わっていないこともある）。この言葉が向かっている先として一番近いものを選ぶ。'
# what may follow the searched words without changing the question
ENDINGS = ('って', 'て', 'は', 'の', 'を', 'が', 'も', 'か', 'よ', 'ね', 'な', 'ん', 'る', 'た', 'だ', 'です', 'ですか', 'でしょう', 'だっけ',
           'かな', 'かね', '何', 'なに', 'なん', 'いくら', 'いつ', '何時', 'どこ', 'どう', 'どれくらい', 'ぐらい', 'くらい', '教えて', '調べて',
           '知りたい', '分かる', 'わかる', 'ある', 'あります', '見て', 'くれる', 'くれない', 'ちょうだい', 'ほしい', '欲しい', 'なってる', 'なった',
           'なの', 'やつ', 'とか', 'ください', 'お願い')
MARKS = set('、。？！?!　…ー〜')


def is_ending(text):
    """Is the text made only of ENDINGS and marks? Walked once over the positions the words can reach. A regular
    expression did this until 2026-10-24: 「なん」 also reads as 「な」+「ん」, and a failing match tried every split,
    4 times longer per 「なん」 (22 of them 1.6 s), on the event loop that runs every call and chat of Core."""
    reach = [True] + [False] * len(text)
    for i, ch in enumerate(text):
        if not reach[i]:
            continue
        if ch in MARKS or ch.isspace():
            reach[i + 1] = True
        for word in ENDINGS:
            if text.startswith(word, i):
                reach[i + len(word)] = True
    return reach[-1]


def starts_early():
    """Searches and reads begun before he finishes. Counted on 2026-12-26 over the calls since October: 13,606 judgements,
    223 started, 3 used, none since 12/1. While Jev routes the call it judges only the route and what to show."""
    from app.services import voice_router
    from app.services.web_search import _env
    return (_env('DAN_VOICE_PREFETCH_START') or '0').strip() == '1' or not voice_router.enabled()


def enabled():
    from app.services.web_search import _env   # .env too: Core's environment does not carry it (2026-10-24 review)
    return (_env('DAN_VOICE_PREFETCH') or '1').strip() != '0'


class Early:
    def __init__(self, text, turn, name='web_search', args=None):
        self.text, self.turn, self.started = text, turn, time.monotonic()   # turn: the owner's turn object in Dialogue.turns
        self.task, self.used = None, False
        self.name, self.args = name, args or {}


def said_since(turns, turn):
    """The owner's words from `turn` on, joined across Dan's words in between: the transcript of the owner's last words can
    arrive after Dan has started 「調べるね」, which made 「明日の尼崎の天気って」 and 「わかる」 two turns (2026-10-23 test
    call). None when the turn is no longer kept."""
    for i, t in enumerate(turns):
        if t is turn:
            return ''.join(u['text'] for u in turns[i:] if u['role'] == 'user').strip()
    return None


def only_an_ending(searched, final):
    """Do the words after the searched part leave the question as it was? The searched part may end inside a word
    (「今のドル円ってい」+「くら」), so its last characters may be part of the ending."""
    if not final.startswith(searched):
        return False
    rest = final[len(searched):]
    return any(is_ending(searched[len(searched) - k:] + rest) for k in range(0, min(4, len(searched)) + 1))


class Prefetch:
    """One call's early searches. heard() after every delta of the owner's words; take() when the backend searches."""
    def __init__(self, user_id, record=lambda *a, **k: None, room_id=None):
        self.user_id, self.record = user_id, record
        self.room_id, self.dialogue, self.closed = room_id, None, False
        self.searches = []        # Early
        self.judged = ('', None)  # (text, turn) last judged
        self.judging = None
        self.search_turn = None   # the owner's turn judged to be a search
        self.judge = None         # Jev's Decisions, opened once per call
        self.route_answer = None
        self.read_attempts = []   # kept across TTL pruning: no repeated stale read on a long utterance
        self.calls = []           # the owner's newest turn at each function call of the backend (newest last)
        self.counts = {'judged': 0, 'started': 0, 'hit': 0, 'missed': 0, 'jev': 0, 'flash': 0}

    @staticmethod
    def latest(turns):
        """(turn, text) of the owner's newest turn."""
        for t in reversed(turns):
            if t['role'] == 'user':
                return t, t['text'].strip()
        return None, ''

    def heard(self, dialogue):
        if self.closed or not enabled():
            return
        if self.dialogue is None:
            self.dialogue = dialogue
        if self.dialogue is not dialogue:
            return
        self.prune()
        if self.judging and not self.judging.done():
            return
        turn, text = self.latest(dialogue.turns)
        last_text, last_turn = self.judged
        started = [s for s in self.searches if s.turn is turn]
        if turn is None or len(started) >= PER_TURN:
            return
        if turn is self.search_turn and started:
            if len(text) - len(started[-1].text) >= RESEARCH_CHARS:
                self.start(text, turn)
            return
        if len(text) < MIN_CHARS or (turn is last_turn and len(text) - len(last_text) < STEP_CHARS):
            return
        self.judged = (text, turn)
        self.judging = asyncio.ensure_future(self._judge_and_search(dialogue, text, turn))

    def prune(self):
        now = time.monotonic()
        keep = []
        for s in self.searches:
            if now - s.started < (KEEP_SECONDS if s.name == 'web_search' else READ_SECONDS):
                keep.append(s)
            elif s.task and not s.task.done():
                s.task.cancel()
        for s in keep[:-40]:
            if s.task and not s.task.done(): s.task.cancel()
        self.searches = keep[-40:]

    async def followup_is_backchannel(self, earlier, latest, operation):
        """Classify only whether new words leave a pending request unchanged.

        This cannot supply consent. Unknown or failed classification keeps the
        mutation blocked so the normal backend can reconsider the new words.
        """
        if self.judge is None:
            from app.services.jev_decisions import Decisions
            self.judge = Decisions(self.user_id, timeout=1.0, max_calls=400, retry_transient_after=10)
        got = await self.judge.choose(
            {'earlier_caller_words': earlier, 'new_caller_words': latest,
             'pending_operation': operation, 'conversation': (self.dialogue.turns[-8:] if self.dialogue else [])},
            {'relation': {'type': 'choice', 'criteria': {
                'backchannel': '聞いていることを示す相づち・呼びかけだけ。先の依頼内容も許可も変更せず、新しい質問や指示もない。',
                'other': '新しい質問・追加条件・訂正・停止・承認・拒否、または判断が曖昧。'},
                'instructions': '新しい言葉が、先の依頼を保つ相づちだけかを会話の文脈で判断する。「うん」「はい」でも、確認への承認や許可ならother。文字の短さだけで判断しない。'}})
        answer = (got.get('answers') or {}).get('relation') or {}
        unchanged = bool(got.get('available') and answer.get('choice') == 'backchannel'
                         and (answer.get('probabilities') or {}).get('backchannel', 0) >= .7)
        self.record('followup_classified', unchanged=unchanged, choice=answer.get('choice'), probability=(answer.get('probabilities') or {}).get('backchannel'))
        return unchanged

    async def fallback_is_conversation(self, text):
        """Only suppress duplicate reasoning; never authorize or block tools."""
        if self.judge is None:
            from app.services.jev_decisions import Decisions
            self.judge = Decisions(self.user_id, timeout=1.0, max_calls=400, retry_transient_after=10)
        got = await self.judge.choose({'caller_words': text,
            'conversation': self.dialogue.turns[-8:] if self.dialogue else []}, {
            'delivery': {'type': 'choice', 'criteria': {
                'conversation': 'この通話で今話した内容の確認・聞いているかの確認・雑談だけ。作業の実行も最新の状態や保存記録の取得も必要ない。',
                'backend': '作業依頼・追加変更・停止・承認・拒否・訂正、実際の進捗確認、過去の記録や外部情報の取得、または判断が曖昧。'},
                'instructions': '短い返事でも承認・変更・停止の可能性があればbackend。今お願いした内容を覚えているかだけならconversation。完了したか・今どうなっているかはbackend。'}})
        answer = (got.get('answers') or {}).get('delivery') or {}
        self.record('turn_delivery_classified', available=bool(got.get('available')),
                    choice=answer.get('choice'), probability=(answer.get('probabilities') or {}).get('conversation'))
        return bool(got.get('available') and answer.get('choice') == 'conversation'
                    and (answer.get('probabilities') or {}).get('conversation', 0) >= .8)

    async def read_plan(self, text):
        """Choose only a fixed read, never generated tool names or arbitrary arguments."""
        if self.judge is None:
            from app.services.jev_decisions import Decisions
            self.judge = Decisions(self.user_id, timeout=1.0, max_calls=400, retry_transient_after=10)
        got = self.route_answer[1] if self.route_answer and self.route_answer[0] == text else await self.judge.choose({'utterance_so_far': text}, {'read': {
            'type': 'choice', 'criteria': READS,
            'instructions': '本人の依頼に正確に合う読み取りを1つ選ぶ。推測で日付を補わない。複数の依頼や取り消しはnone。'}})
        if not got.get('available'):
            return None  # normal backend still reads it; do not add another paid fallback
        answer = got['answers']['read']
        route = answer['choice'] if answer['probabilities'].get(answer['choice'], 0) >= .8 else 'none'
        today = datetime.now(ZoneInfo('Asia/Tokyo')).date()
        if route.startswith('calendar_'):
            offset, days = {'calendar_today': (0, 1), 'calendar_tomorrow': (1, 1), 'calendar_week': (0, 7)}[route]
            return 'get_calendar', {'from': (today + timedelta(days=offset)).isoformat(), 'days': days}
        if route == 'search_records':
            from app.services.voice_past import keywords
            # Do not query the DB for an incomplete, topic-free 「さっき相談…」.
            if not any(w not in {'相談', '続き', '状況', '決定', '記録'} for w in keywords(text, [])):
                return None
            return route, {'query': text}
        if route in ('job_status', 'room_files') and self.room_id:
            return route, {}
        return None

    async def kind(self, text):
        """'search' / 'read' / 'work' / 'talk' / 'wait', or '' when no judge answered."""
        from app.services.jev_decisions import Decisions
        if self.judge is None:
            self.judge = Decisions(self.user_id, timeout=1.0, max_calls=400, retry_transient_after=10)
        asked = {'kind': {'type': 'choice', 'criteria': KINDS, 'instructions': ASK},
                 'read': {'type': 'choice', 'criteria': READS,
                          'instructions': 'readの依頼なら正確に合う読み取りを1つ選ぶ。日付・対象が曖昧、複数の依頼、取り消し、read以外はnone。'}}
        from app.services import voice_router
        if voice_router.enabled():
            # The same choice of where the request goes that the delegation makes (voice_router.ROUTES), in the same call:
            # when the owner's finished words are these, the delegation takes this answer instead of asking again.
            asked['route'] = {'type': 'choice', 'criteria': voice_router.route_options(self.dialogue), 'instructions': voice_router.ASK}
            asked['look'] = voice_router.look_question()   # does it need his screen (voice_router.looks)
        history = getattr(self.dialogue, 'history', [])
        turn = next((i for i in range(len(history)-1, -1, -1) if history[i]['role'] == 'user'), -1)
        state = {'utterance_so_far': text}
        if 'route' in asked and turn > 0:
            # what was said before these words: 「うん、お願い」 after Dan's question is work, 「さっきの1軒目、何分だっけ？」 after
            # Dan told it is not (12/18: Jev alone decides whether work starts, Router.watch_heard)
            # (the question reads the last 本人 of conversation as the request, as the router's does)
            before = [{'role': '本人' if t['role'] == 'user' else 'ダン', 'text': t['text'].strip()[-400:]}
                      for t in history[:turn] if t['text'].strip()][-6:]
            if before:
                state['conversation'] = before + [{'role': '本人', 'text': text}]
        editor = getattr(self.dialogue, 'editor', None) if self.dialogue is not None else None
        if editor is not None:   # the same place the delegation's route is chosen with (voice_router.route)
            state['call_place'] = await asyncio.to_thread(editor.place)
        opener, short = getattr(self.dialogue, 'opener', None), {}
        if 'route' in asked and not starts_early(): asked.pop('read')
        if 'route' in asked and opener is not None and TO_SEE.search(text):
            # What he wants to see, asked in the same call: it is on the screen while he is still speaking (12/26)
            short = opener.candidates(text, most=16)
            if short:
                from app.services import call_catalog
                asked['target'] = {'type': 'choice', 'criteria': {**call_catalog.options(short), 'none': '上のどれでもない・分からない'},
                                   'instructions': voice_router.prompt_store.text('call/show-target')}
                if len(json.dumps([state, asked], ensure_ascii=False).encode()) > voice_router.JEV_BYTES:
                    asked.pop('target'); short = {}
        if 'route' in asked:
            threshold = float(voice_router.prompt_store.text('call/router-threshold'))
            model = voice_router.prompt_store.text('call/router-model').strip()
            got = await self.judge.choose(state, asked, model=model)
            got['requested_model'] = model
            got['route_criteria'] = asked['route']['criteria']
            got['route_question'] = asked['route']['instructions']
            got['look_question'] = asked['look']
            if short and got.get('available'):
                task = asyncio.ensure_future(opener.open_early(got['answers'], short, text))
                opener.tasks.add(task); task.add_done_callback(opener.tasks.discard)
            if turn >= 0:
                answers = got.get('answers') or {}
                choice, probability = voice_router.chosen(answers, 'route')
                self.dialogue.routing_events.append(dict(
                    words=text, turn=turn, preliminary=True, route=choice, probability=round(probability, 3),
                    starts=voice_router.starting(answers),   # its options that start something, summed (voice_router.starts)
                    at=time.monotonic(),   # what Jev said of these words while he spoke (Router.worth_backup)
                    look=voice_router.looks(answers, text, threshold) if answers else None,
                    ms=got.get('elapsed_ms'), model=model,
                    criterion=asked['route']['criteria'].get(choice, ''),
                    reason=f'発言の途中で選んだ候補です（確率{probability:.0%}）。' if answers else voice_router.unavailable_reason(got.get('reason'))))
        else:
            got = await self.judge.choose(state, asked)
        self.route_answer = (text, got)
        self.judged_by = 'jev' if got.get('available') else 'deepseek'
        if got.get('available'):
            self.counts['jev'] += 1
            answer = got['answers']['kind']
            return answer['choice'] if answer['probabilities'].get(answer['choice'], 0) >= .5 else 'wait'
        self.counts['flash'] += 1
        return await self._flash(text)

    async def _flash(self, text):
        import httpx
        from app.services import web_search
        system = ('通話で本人が話している途中の言葉（言い終わっていないこともある）を見分ける係。種類: '
                  + ' / '.join(f'{k}={v}' for k, v in KINDS.items()) + '\nJSON で返す: {"kind": "..."}')
        try:
            async with httpx.AsyncClient() as client:
                r = await client.post(web_search.DEEPSEEK + '/chat/completions', headers=web_search._ds_headers(), timeout=3,
                                      json={'model': web_search.ANSWER_MODEL, 'thinking': {'type': 'disabled'}, 'max_tokens': 20,
                                            'response_format': {'type': 'json_object'},
                                            'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': text}]})
            return str(json.loads(r.json()['choices'][0]['message']['content']).get('kind') or '')
        except Exception:
            return ''

    def saw_call(self, turns):
        """A function call of the backend, of any name (called before the call runs)."""
        turn, _ = self.latest(turns)
        self.calls = (self.calls + [turn])[-20:]

    def start(self, text, turn):
        if self.closed:
            return
        from app.services import web_search
        early = Early(text, turn)
        early.task = asyncio.ensure_future(web_search.find(text))
        early.task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        self.searches.append(early)
        self.counts['started'] += 1
        self.record('prefetch_started', chars=len(text))

    def start_read(self, text, turn, name, args, dialogue):
        # Explicit allowlist: no browser, generic dan_tool, personal secrets or writes.
        if self.closed or name not in ('job_status', 'get_calendar', 'search_records', 'room_files', 'list_operations'):
            return
        from app.services.voice_responses import run_function
        early = Early(text, turn, name, dict(args))
        early.context = dialogue.recent()
        self.read_attempts = (self.read_attempts + [(turn, name)])[-40:]
        early.task = asyncio.create_task(run_function(name, args, self.user_id, self.room_id, early.context))
        # Retrieve errors even if the backend never asks for this read.
        early.task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        self.searches.append(early)
        self.counts['started'] += 1
        self.record('prefetch_started', name=name, chars=len(text))

    async def _judge_and_search(self, dialogue, text, turn):
        started = time.monotonic()
        try:
            kind = await self.kind(text)
        except Exception:
            kind = ''
        self.counts['judged'] += 1
        self.last_kind = (text, kind)   # what the words were, when Jev gave no route for them (Router.worth_backup)
        # The words themselves and who judged them (12/16 the owner: 抽象的に書かずに、具体的に何が通ってるのか)
        seen = {}
        route_answer = getattr(self, 'route_answer', None)
        if route_answer and route_answer[0] == text and (route_answer[1] or {}).get('available'):
            from app.services import voice_router
            choice, probability = voice_router.chosen(route_answer[1].get('answers'), 'route')
            seen = {'route': choice, 'probability': round(probability, 2)}
        self.record('prefetch_judged', result=kind, chars=len(text), ms=round((time.monotonic() - started) * 1000),
                    text=text[:400], by=getattr(self, 'judged_by', ''), **seen)
        # A slow judge may return after the request was corrected, replaced or the call closed.
        final = said_since(dialogue.turns, turn)
        untouched = not any(c is turn for c in self.calls)
        current = not self.closed and untouched and final is not None and only_an_ending(text, final)
        if kind == 'work' and current and getattr(dialogue, 'intake', None) is not None:
            # A missed first delegation must not leave an acknowledged request idle.
            # This only enables reasoning on the settled, latest words. Tools still
            # decide authorization and share the native/fallback admission gate.
            dialogue.intake.work_hint = True
        if not starts_early():
            pass   # Jev's answer opens the screen (open_early) and is taken by the finished request (route_answer)
        elif kind == 'search' and not self.closed and untouched and self.latest(dialogue.turns)[0] is turn:
            self.search_turn = turn
            self.start(text, turn)
        elif kind in ('read', 'work') and current and self.room_id:
            from app.services.web_search import _env
            if (_env('DAN_VOICE_PREFETCH_READ') or '1').strip() != '0':
                try:
                    from app.services import voice_router
                    # Work goes to chat Dan when Jev routes the call: the remembered operations are not read for it.
                    plan = (None if voice_router.enabled() else ('list_operations', {})) if kind == 'work' else await self.read_plan(text)
                except Exception:
                    plan = None
                final = said_since(dialogue.turns, turn)
                if plan and not self.closed and not any(c is turn for c in self.calls) and final is not None and only_an_ending(text, final):
                    # One read per function. An early work guess must not block a later status read.
                    if not any(t is turn and n == plan[0] for t, n in self.read_attempts):
                        self.start_read(text, turn, *plan, dialogue)
        self.prune()
        self.judging = None
        self.heard(dialogue)   # words that arrived while judging

    def same_args(self, early, name, args, context=None):
        if early.name != name:
            return False
        if name == 'get_calendar':
            today = datetime.now(ZoneInfo('Asia/Tokyo')).date().isoformat()
            return early.args == {'from': args.get('from') or today,
                                  'days': int(args.get('days') or (1 if args.get('from') else 14))}
        if name == 'search_records':
            from app.services.voice_past import keywords
            return keywords(early.args['query'], early.context) == keywords(
                str(args.get('query') or ''), early.context if context is None else context)
        return early.args == args

    async def take_read(self, name, args, dialogue, user_id, room_id):
        """Same call, owner, room, exact read parameters and unchanged utterance; consume before awaiting."""
        if self.closed or self.dialogue is not dialogue or (self.user_id, self.room_id) != (user_id, room_id):
            return None
        self.prune()
        best = None
        for s in reversed(self.searches):
            final = said_since(dialogue.turns, s.turn)
            if s.used or s.name == 'web_search' or final is None or not only_an_ending(s.text, final):
                continue
            since = dialogue.turns[next(i for i, t in enumerate(dialogue.turns) if t is s.turn):]
            if any(c is t for c in self.calls for t in since):
                continue
            if self.same_args(s, name, args, dialogue.recent()):
                best = s
                break
        self.saw_call(dialogue.turns)
        if best is None:
            return None
        for s in self.searches:
            if s.turn is best.turn:
                s.used = True
        try:
            # wait() separates an expired/cancelled prefetch from cancellation of the
            # backend call itself. Never swallow the latter and start a fresh read.
            done, _ = await asyncio.wait((best.task,), timeout=1.0)
            if not done or best.task.cancelled():
                return None
            result = best.task.result()
        except Exception:
            return None
        final = said_since(dialogue.turns, best.turn)
        if self.closed or time.monotonic() - best.started >= READ_SECONDS or final is None or not only_an_ending(best.text, final):
            return None
        if not isinstance(result, dict) or result.get('error'):
            return None
        self.counts['hit'] += 1
        self.record('prefetch_hit', name=name, started_before_s=round(time.monotonic() - best.started, 2))
        return result

    async def take(self, query, turns):
        """The early result for the backend's web_search(query), or None. Waits for a search still running."""
        best, why = None, ''
        self.prune()
        for s in reversed(self.searches):
            if s.used or s.name != 'web_search' or self.closed:
                continue
            final = said_since(turns, s.turn)
            if final is None or not only_an_ending(s.text, final):
                why = why or 'more_words'
                continue
            since = turns[next(i for i, t in enumerate(turns) if t is s.turn):]
            if any(c is t for c in self.calls for t in since):
                why = why or 'after_other_call'
                for o in self.searches:   # the question went another way: its early searches answer nothing
                    if o.turn is s.turn: o.used = True
                continue
            best = s
            break
        self.saw_call(turns)
        if not best:
            if why:
                self.counts['missed'] += 1
                self.record('prefetch_missed', reason=why)
            return None
        for s in self.searches:   # one turn's searches answer its first web_search only
            if s.turn is best.turn: s.used = True
        ahead = time.monotonic() - best.started
        waited = time.monotonic()
        try:
            found = await best.task
        except Exception:
            return None
        if not found.get('success'):
            return None
        final = said_since(turns, best.turn)
        if self.closed or final is None or not only_an_ending(best.text, final) or time.monotonic() - best.started >= KEEP_SECONDS:
            return None
        self.counts['hit'] += 1
        self.record('prefetch_hit', started_before_s=round(ahead, 2), waited_ms=round((time.monotonic() - waited) * 1000),
                    search_s=found.get('seconds'))
        return found

    async def close(self):
        self.closed = True
        tasks = [s.task for s in self.searches if s.task]
        if self.judging:
            tasks.append(self.judging)
        for task in tasks:
            if not task.done(): task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for s in self.searches:
            if s.task and not s.task.done():
                s.task.cancel()
        if self.judge is not None:
            await self.judge.__aexit__()
        self.record('prefetch_summary', **self.counts)
