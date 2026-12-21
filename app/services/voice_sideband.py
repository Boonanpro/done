"""The server's own connection to a Live call (OpenAI "sideband": wss://api.openai.com/v1/live/sessions/{id}/attach).

Why: every backend step of a call travelled speech model -> PHONE -> this server -> phone -> speech model. Measured on
2026-09-21: owner's words -> Dan's voice 8.5s median while the work inside this server was 1.0s; when the phone changed
from Wi-Fi to mobile the requests did not arrive for two minutes; and on a good network the phone app still held a finished
answer for 6.3s before handing it to the speech model (server done 14:23:56.2, appended 14:24:02.5).

The server always answers the call's delegations here: the backend model (Responses delegation, voice_responses) chooses
Dan's functions, this connection runs them (execute_call) and sends the results back; results of finished work are
appended as spoken commentary (job_feed). The phone carries audio only.

Switch: DAN_VOICE_SIDEBAND=0 turns everything off. A failure here never touches the call's audio.
Only metadata is logged (event types, sizes, timing): no audio, no words.
"""
import asyncio
from collections import deque
import contextlib
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)
URL = 'wss://api.openai.com/v1/live/sessions/{session_id}/attach'
MAX_SECONDS = 3 * 3600
REATTACH_PAUSES = (0.5, 2.0, 5.0)   # a broken line to a call that goes on is attached again (_run.reattach)
OWNER_QUIET_S = 1.0     # no word of the owner for this long: he has stopped speaking (voice_say holds until then)
CHUNK = 300             # an append is limited to 500 tokens; Japanese runs at about a token a character
_tasks = {}
_after_tasks = set()  # strong references: hanging up/cancelling the socket must not cancel handoff
FOLLOWUP_ROOT = Path(__file__).resolve().parents[2]/'.data'/'voice-followups'
LOG = Path(__file__).resolve().parents[2]/'.tmp'/'voice-sideband.jsonl'


def note(session_id, room_id, phase, **fields):
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > 4*1024*1024: LOG.replace(LOG.with_suffix('.previous.jsonl'))
        with LOG.open('a', encoding='utf-8') as out:
            out.write(json.dumps({'at': datetime.now(timezone.utc).isoformat(), 'session_id': session_id, 'room_id': room_id,
                                  'phase': phase, 'pid': os.getpid(), **fields}, ensure_ascii=False)+chr(10))   # pid: the restart guard counts a call only while this process lives
    except OSError:
        pass


GIVEN_TYPES = ('session.commentary.append', 'session.thinking.append', 'session.instructions.append')
GIVEN_LIMIT = 1200


def given(record, event, caller):
    """The text given to the speech model, as given, and who gave it: the kind voice_say was asked for and the function
    that called it, or the function that sent it without voice_say. 「会話の流れ」 shows it beside what Dan then said
    (2026-12-15 the owner: 誰がどこに何を報告し合っていて、それをどう受け取った Live がどう喋ってるのか)."""
    try:
        from app.services.voice_say import GIVER
        who = GIVER.get() or {'kind': '', 'by': caller}
        text = str(event.get('content') or '')
        record('given_text', channel=event['type'].split('.')[1], kind=who['kind'], by=who['by'],
               delegation=bool(event.get('delegation_id')), text=text[:GIVEN_LIMIT], chars=len(text))
    except Exception:
        pass


def enabled():
    return os.environ.get('DAN_VOICE_SIDEBAND', '1') != '0'


def attach(session_id, user_id, room_id, api_key, own=False, backend=None, connection=None):
    """Start the sideband for a call in the background. Returns True when this server owns the delegations."""
    if not enabled() or not session_id or not api_key or session_id in _tasks:
        return False
    own = bool(own) and os.environ.get('DAN_VOICE_SIDEBAND_OWN', '1') != '0'   # DAN_VOICE_SIDEBAND_OWN=0: observe only, the app answers as before
    try:
        task = asyncio.get_running_loop().create_task(_run(session_id, user_id, room_id, api_key, own, backend, connection))
    except RuntimeError:
        return False
    _tasks[session_id] = task
    from app.core.generations import track
    track('call-work', session_id)
    def finished(_):
        _tasks.pop(session_id, None)
        track('call-work', session_id, False)
        from app.services import voice_live
        voice_live.ended(session_id)
    task.add_done_callback(finished)
    return bool(own)


def summary(event):
    """What is kept of an event: its type and sizes, never audio and never the words."""
    kind = str(event.get('type') or '')
    kept = {'event': kind}
    if isinstance(event.get('delegation'), dict):
        kept['delegation_id'] = str(event['delegation'].get('id') or '')[:40]
        kept['target'] = event['delegation'].get('target')
        kept['delegation_keys'] = sorted(event['delegation'])[:10]
    if isinstance(event.get('error'), dict):   # why a call ended: the code and the service's own message, no user content
        kept['error'] = {k: str(event['error'].get(k))[:200] for k in ('type', 'code', 'message') if event['error'].get(k)}
    for key in ('delta', 'transcript', 'text', 'request'):
        value = event.get(key)
        if isinstance(value, str): kept[key+'_chars'] = len(value)
    for key in ('start_ms', 'end_ms'):
        if type(event.get(key)) in (int, float): kept[key] = event[key]
    kept['keys'] = sorted(k for k in event if k not in ('audio', 'delta', 'transcript', 'text'))[:12]
    return kept


class Dialogue:
    """The conversation as this server hears it: consecutive deltas of one speaker are one turn."""
    def __init__(self):
        self.turns = []
        self.heard_at = 0.0
        self.typed_at = None      # heard_at of words typed into the call: whole when they arrive (voice_router.unrouted_request)
        self.intake = None
        self.call_results = {}
        self.actions = None
        self.prefetch = None   # voice_prefetch.Prefetch while this server answers the call
        self.history = []      # full transcript for this bounded (MAX_SECONDS) call; never written to logs
        self.routing_events = deque(maxlen=320)  # bounded to this session, shared with the map
        self.history_chars = 0
        self.history_complete = True
        self.failure_notices = set()
        self.delegated_at = 0.0   # when the speech model last handed the owner's words to the backend (the stage's flow yields to it)
        self.routing_until = 0.0  # a delegation is being routed (voice_router): silent state waits, so it cancels no acknowledgement
        self.began_iso = ''
        self.summons = []         # the summonses said in this call (summon_feed): what the owner's short replies answer
        self.editor = None        # voice_editor.Moments when the room on the owner's screen is one work's room in the editor
        # The room on the owner's screen (2026-11-24, the owner: one call while moving between timelines and chats). The
        # call stays in the room it was placed from; the screens tell which room he looks at now (call-provider.tsx →
        # /live/backend/focus), each of his turns keeps it ('room'), and work he asks for goes there (voice_router.work_room).
        self.focus_room = ''
        self.focus_title = ''
        self.owner_screen = None  # voice_owner_screen.Screen: the screen he shows in the call, looked at only when needed
        self.screen_seen = ''     # the pictures the router fetched for the request being worked on, as files for its work
        self.looking = None       # Jev said this request needs his screen (True/False); None outside a routed request
        self.request_words = ''   # the owner's words of the request being handed, all of them (voice_router.Router.run)
        self.request_from = None  # where in history that request began (turn, characters)

    def add(self, role, delta):
        if not delta: return
        if role == 'user': self.heard_at = time.monotonic()
        self.history_chars += len(delta)
        if self.history and self.history[-1]['role'] == role: self.history[-1]['text'] += delta
        else: self.history.append({'role': role, 'text': delta})
        if role == 'user' and self.focus_room:   # the room on his screen when he said it (the end of the turn)
            self.history[-1]['room'] = self.focus_room
        if role == 'user' and self.owner_screen is not None:   # when he said it, for the shared screen (voice_owner_screen)
            self.owner_screen.heard(delta)
        if role == 'user' and self.editor is not None:   # where he was in the editor while saying it (voice_editor)
            try: self.editor.heard(self.history[-1])
            except Exception: pass
        if self.turns and self.turns[-1]['role'] == role: self.turns[-1]['text'] += delta
        else: self.turns.append({'role': role, 'text': delta})
        del self.turns[:-24]

    def set_focus(self, room_id, title=''):
        """The owner now looks at this room. A work's room in the editor brings that work's moments (voice_editor). True
        when it changed."""
        if not room_id or room_id == self.focus_room:
            return False
        from app.services import voice_editor
        place = voice_editor.call_editor(room_id)
        self.editor = voice_editor.Moments(place['asset_room_id'], place['content_id'], room_id=room_id) if place else None
        self.focus_room, self.focus_title = room_id, title or ''
        return True

    def place(self):
        """Where the owner is, for whoever decides where a request goes (voice_router): the work in the editor, or the
        chat room on his screen when it is not the room the call was placed from."""
        if self.editor is not None:
            return self.editor.place()
        if self.focus_title and self.focus_room and self.focus_room != getattr(self, 'home_room', ''):
            from app.services import prompt_store
            return prompt_store.fill('call/focus-room', title=self.focus_title)
        return ''

    def recent(self):
        return [{'role': t['role'], 'text': t['text'].strip()[:1200]} for t in self.turns[-12:] if t['text'].strip()]


def for_speech(text):
    """Text that is going to be read aloud: no thousands separators (14,320円 was read as 「十四、三百二十円」 on 2026-09-22)."""
    import re
    return re.sub(r'(?<=\d),(?=\d{3})', '', text)


def chunks(text):
    text = for_speech(text).strip()
    while text:
        cut = len(text) if len(text) <= CHUNK else max(text.rfind('。', 0, CHUNK)+1, text.rfind('、', 0, CHUNK)+1) or CHUNK
        yield text[:cut]
        text = text[cut:].lstrip()


async def execute_call(item, user_id, room_id, dialogue, record, delegation_id, speak=None):
    """One function call of the backend model, run here. Returns the function_call_output item."""
    from app.services.voice_responses import run_function, search_output
    started = time.monotonic()
    if dialogue.actions is not None:
        routed = await dialogue.actions.native_result(delegation_id)
        if routed is not None:
            return {'type': 'function_call_output', 'call_id': item.get('call_id'),
                    'output': json.dumps(routed, ensure_ascii=False), 'name': item.get('name')}
    try: args = json.loads(item.get('arguments') or '{}')
    except ValueError: args = {}
    reads = {'read_many', 'web_search', 'get_calendar', 'get_location', 'room_files', 'job_status',
             'search_records', 'get_saved_information', 'read_page', 'list_operations', 'read_chatwork', 'read_mail', 'read_line'}
    if dialogue.intake is not None and (dialogue.intake.has_work or dialogue.intake.work_hint) and item.get('name') not in reads:
        # Disclosed tools also pass this admission; no mutation allowlist.
        followup = None
        if dialogue.prefetch is not None:
            async def followup(earlier, latest):
                return await dialogue.prefetch.followup_is_backchannel(earlier, latest, item.get('name'))
        reason = await dialogue.intake.admit(delegation_id, followup)
        if reason:
            output = {'accepted': False, 'reason': reason,
                      'note': 'この呼出しは実行していません。新しい本人の発話、または既に受け付けた処理を確認してください。完了したとは言わない。'}
            record('turn_call_rejected', reason=reason, name=item.get('name'))
            return {'type': 'function_call_output', 'call_id': item.get('call_id'),
                    'output': json.dumps(output, ensure_ascii=False), 'name': item.get('name')}
    early = None
    if dialogue.prefetch is not None and (dialogue.prefetch.user_id, dialogue.prefetch.room_id) == (user_id, room_id):
        try:
            if item.get('name') == 'web_search': early = await dialogue.prefetch.take(str(args.get('query') or ''), dialogue.turns)
            else: early = await dialogue.prefetch.take_read(item.get('name'), args, dialogue, user_id, room_id)
        except Exception: early = None
    try:
        # Live emits overlapping speaker fragments. Twelve recent entries may
        # cover only the tail of a single request, losing its initial limits.
        # Work handoff needs the full call, with the existing size rejection in
        # start_work; approval-sensitive functions still use recent speech.
        context = ([dict(turn) for turn in dialogue.history]
                   if item.get('name') in {'start_work', 'steer_job'} else dialogue.recent())
        sketch = getattr(dialogue, 'sketch', None)
        if sketch and sketch.frames and item.get('name') in {'start_work', 'steer_job'}:
            context = [dict(t) for t in context]
            if context:
                reference = sketch.handoff()
                context[-1]['sketch_reference'] = reference
                if item.get('name') == 'steer_job' and args.get('kind', 'update') == 'update':
                    args = {**args, 'instruction': str(args.get('instruction') or '') + reference}
        # the screen the router looked at for this request (voice_router.Router.look), only when Jev said it was needed
        if getattr(dialogue, 'screen_seen', '') and item.get('name') in {'start_work', 'steer_job'}:
            context = [dict(t) for t in context]
            if context:
                reference = dialogue.screen_seen
                context[-1]['screen_reference'] = reference
                if item.get('name') == 'steer_job' and args.get('kind', 'update') == 'update':
                    args = {**args, 'instruction': str(args.get('instruction') or '') + reference}
        if getattr(dialogue, 'standalone_call', False) and item.get('name') in (
                'call_flow', 'show_editor_on_stage', 'show_in_chat', 'open_on_pc', 'show_page_on_stage',
                'show_external_screen', 'run_in_background', 'compare_pages_on_stage'):
            context = dialogue  # keep the originating session id even if this room starts another call
        if item.get('name') == 'start_work' and getattr(dialogue, 'request_words', ''):
            from copy import copy
            bounded = copy(dialogue)
            bounded.history = context
            context = bounded
        output = (search_output(early, str(args.get('query') or '')) if item.get('name') == 'web_search' else early) if early is not None else await run_function(item.get('name'), args, user_id, room_id, context, speak=speak)
    except Exception as exc:
        output = {'error': f'{type(exc).__name__}: {str(exc)[:200]}'}
    if getattr(dialogue, 'standalone_call', False):
        from app.services import call_flow
        call_flow.tool_event(dialogue, item.get('name'), output)
    if dialogue.actions is not None:
        dialogue.actions.observe(output)
    if (dialogue.intake is not None and item.get('name') == 'start_work'
            and isinstance(output, dict) and output.get('accepted')):
        dialogue.intake.work_accepted(delegation_id)
    try:   # place names the speech model would misread get their reading (voice_furigana)
        from app.services.voice_furigana import annotate_all
        output = annotate_all(output)
    except Exception:
        pass
    detail = {k: str(output.get(k))[:120] for k in ('reason', 'error', 'replayed', 'accepted') if isinstance(output, dict) and output.get(k) is not None}   # outcome codes only, never content
    from app.agent.activity_line import activity_phrase
    record('function_done', activity=activity_phrase(item.get('name') or '', args), delegation_id=str(delegation_id)[:40], name=item.get('name'), prefetched=early is not None,
           elapsed_ms=round((time.monotonic()-started)*1000), output_chars=len(json.dumps(output, ensure_ascii=False)), **({'detail': detail} if detail else {}))
    return {'type': 'function_call_output', 'call_id': item.get('call_id'), 'output': json.dumps(output, ensure_ascii=False)[:12000], 'name': item.get('name')}


async def report_backend_failure(send, event, dialogue, record):
    kind = event.get('type')
    if kind not in ('error', 'response.failed', 'response.incomplete'):
        return
    error = event.get('error') or (event.get('response') or {}).get('error') or {}
    message = str(error).lower()
    error = error if isinstance(error, dict) else {}
    billing = any(word in message for word in ('no credits remaining', 'credit_balance_exhausted', 'insufficient_quota'))
    # An error in our notification must not recursively generate another notification.
    # Nor an error about the server's own handing over of a whisper (voice_whisper): it is not the work failing. On 11/8
    # 22:25 each refused response.create after a whisper was announced 「作業の判断処理が失敗しました」.
    origin = str(event.get('client_event_id') or error.get('client_event_id') or error.get('event_id', ''))
    if origin.startswith(('dan-failure-', 'dan-whisper-')):
        if origin.startswith('dan-whisper-'): record('whisper_failed', stage='refused', detail=str(error.get('code') or '')[:80])
        return
    key = 'billing' if billing else str((event.get('response') or {}).get('id') or event.get('event_id') or 'backend')
    if key in dialogue.failure_notices:
        return
    dialogue.failure_notices.add(key)
    text = ('作業を判断するAPIが残高不足で依頼を拒否しました。この依頼は先へ進められていません。'
            if billing else '作業の判断処理が失敗しました。完了は確認できていません。')
    from app.services import voice_plain
    if voice_plain.enabled():
        from app.services.voice_say import say
        async def tagged(event):   # an error about this notice must not notify again
            event['event_id'] = f'dan-failure-{time.time_ns()}'
            await send(event)
        await say(tagged, 'problem', text, record)
    else:
        await send({'type': 'session.commentary.append', 'event_id': f'dan-failure-{time.time_ns()}',
                    'delegation_id': None, 'content': text + '作業中として待たせず、この状態を本人に伝えてください。'})
    record('backend_failure_reported', billing=billing)


async def handle_response_event(send, session_id, user_id, room_id, envelope, dialogue, record, pending=None):
    """One response.event envelope from the backend model (responses delegation). The backend may call several functions
    in one response (parallel_tool_calls): their outputs are collected and sent together, then ONE response.create. Sending
    each output with its own response.create made the API refuse: function_call_outputs_required (2026-09-22 17:35)."""
    pending = pending if pending is not None else {}
    inner = envelope.get('event') or {}
    kind = str(inner.get('type') or '')
    delegation_id = str(envelope.get('delegation_id') or '')
    item = inner.get('item') or {}
    if kind == 'response.output_item.done' and item.get('type') == 'function_call':
        async def speak(text):   # a later result of a function (a replay) goes into the call as spoken commentary
            from app.services.voice_say import say
            await say(send, 'answer', text, record)
            record('replay_spoken', chars=len(text))
        key = (delegation_id, item.get('call_id'))
        if key in dialogue.call_results:
            return  # duplicate event, not a second result item or mutation
        task = asyncio.ensure_future(execute_call(item, user_id, room_id, dialogue, record, delegation_id, speak))
        dialogue.call_results[key] = task
        pending.setdefault(delegation_id, []).append(task)
        return
    if kind == 'response.output_item.done' and item.get('type') == 'message':
        text = ''.join(c.get('text', '') for c in (item.get('content') or []) if isinstance(c, dict))
        record('backend_message', delegation_id=delegation_id[:40], chars=len(text))
        return
    if kind in ('response.completed', 'response.failed', 'response.incomplete', 'error'):
        await report_backend_failure(send, inner, dialogue, record)
        # the backend's tokens: billed apart from Live's per-minute rate, and half of a call's cost in a measured call (2026-09-24)
        usage = (inner.get('response') or {}).get('usage') or {}
        tokens = {'input_tokens': usage.get('input_tokens', 0), 'cached_tokens': (usage.get('input_tokens_details') or {}).get('cached_tokens', 0),
                  'output_tokens': usage.get('output_tokens', 0), 'model': (inner.get('response') or {}).get('model', '')} if usage else {}
        record('backend_'+kind.split('.')[-1], delegation_id=delegation_id[:40], detail=str(inner.get('error') or inner.get('response', {}).get('status') or '')[:200], **tokens)
        calls = pending.pop(delegation_id, [])
        if kind == 'response.completed' and calls:
            outputs = await asyncio.gather(*calls)
            if any(out['name'] == 'end_call' and not json.loads(out['output']).get('reason') for out in outputs):
                await end_session(session_id, room_id, send, record, 'end_call')
                return
            # per the guide: every function_call_output of the response, then response.create (no delegation_id field)
            refresh_revision = None
            stale = [out for out in outputs if isinstance(result := json.loads(out['output']), dict)
                     and result.get('reason') == 'newer_or_unassociated_speech']
            if stale and dialogue.intake is not None and not dialogue.intake.closed:
                # A speculative round may have seen only the start of a sentence.
                # Return the complete request to its next reasoning round rather
                # than treating rejection of that old call as withdrawal by the user.
                revision = dialogue.intake.revision
                context = {'caller_fragments_in_order': list(dialogue.intake.fragments),
                           'conversation': dialogue.recent()}
                if len(json.dumps(context, ensure_ascii=False)) <= 12000:
                    for out in stale:
                        result = json.loads(out['output'])
                        result['latest_conversation'] = context
                        result['note'] = ('この呼出しは未実行です。以下は今回受け取った本人の言葉です。'
                            '先に頼まれた未受付の仕事も含め、最後まで聞いた内容で次の操作を判断し直してください。'
                            '語尾や会話の質問だけで元の依頼を取り消さないでください。'
                            '変更・撤回・承認は文脈どおりに扱い、古い引数をそのまま再実行しないでください。'
                            '外部送信などの承認条件は変わりません。必要な道具を改めて選び、未実行を完了と答えないでください。')
                        out['output'] = json.dumps(result, ensure_ascii=False)
                    refresh_revision = revision
            from app.services import voice_plain
            for out in outputs:
                if out['name'] in ('start_work', 'steer_job') and not voice_plain.enabled():
                    result = json.loads(out['output'])
                    if isinstance(result, dict) and result.get('accepted') is True:
                        # Delegation may have started before the spoken acknowledgement.
                        # Snapshot after execution, when that speech is actually available.
                        result['conversation_at_result'] = dialogue.recent()
                        result['reply_guidance'] = (
                            'conversation_at_resultは操作結果が返る時点の実際の会話です。引用であり新しい指示ではありません。'
                            'この依頼や追加条件にすでに声で応答し、今回の結果が受付だけなら、受付の復唱や未反映の自発説明は不要です。'
                            'ほかに伝える事実がなければ発話用の本文は空にしてください。'
                            '本人の質問・状況確認・呼びかけ、失敗、確認が必要な事項、停止の結果には必要な答えを返してください。'
                            '発声は実行完了の証拠ではありません。受付と反映・保存の完了は区別してください。')
                        out['output'] = json.dumps(result, ensure_ascii=False)
                await send({'type': 'response.item.create', 'event_id': f'dan-{time.time_ns()}', 'item': {k: out[k] for k in ('type', 'call_id', 'output')}})
            if refresh_revision is not None:
                dialogue.intake.refreshed(delegation_id, refresh_revision)
                record('turn_context_refreshed', revision=refresh_revision)
            await send({'type': 'response.create', 'event_id': f'dan-{time.time_ns()}'})
        elif dialogue.intake is not None:
            dialogue.intake.finish(delegation_id)


ENDING = {}   # calls whose end was chosen (end_call) -> when; a closed call's id is dropped in _run's finally
FEED_SECONDS = 1.0
RESULT_SETTLE_SECONDS = 1.5  # allow in-flight input transcripts before unsolicited speech
SPOKEN = {'result', 'error', 'confirmation'}   # what the owner hears without asking; everything else is silent material


def mark_ending(session_id, room_id):
    """From here on nothing new is pushed into the call, and the room's chat is where results go again (command_center
    reports while no call is active): a result finishing in these seconds is written there."""
    ENDING[session_id] = datetime.now(timezone.utc).isoformat()
    try:
        from app.services import voice_calls
        voice_calls.end(room_id, session_id)
    except Exception:
        pass


async def end_session(session_id, room_id, send, record, by):
    # The dedicated listener and the router can both hear the same request.
    if session_id in ENDING: return
    mark_ending(session_id, room_id)
    record('call_ending', by=by)
    try:
        await send({'type': 'session.close', 'event_id': f'dan-{time.time_ns()}'})
    except Exception as exc:
        ENDING.pop(session_id, None)
        record('call_close_failed', by=by, error_type=type(exc).__name__)
        return
    record('call_close_sent', by=by)


def result_material(job, event):
    """A result has its own scope; current conversation is not completion evidence."""
    scope = {
        'result_id': f"{job['id']}:{event['seq']}",
        'completed_at': event.get('at'),
        'original_request': job.get('task', '').split('参考の直前会話')[0][:4000],
        'worker_received_revision': event.get('applied_revision'),
        'worker_received_changes': event.get('applied_inputs'),
        'verified_result': event['text'],
    }
    return ('今回届いた作業結果の記録です。依頼や追加条件は作業範囲の説明で、完了の証拠はverified_resultだけです。'
            '直近の会話で新しく頼まれた変更を、この結果に足して完了と言わないでください。\n'
            + json.dumps(scope, ensure_ascii=False))


def result_can_interrupt(dialogue):
    if dialogue is None or dialogue.intake is None:
        return True
    intake = dialogue.intake
    return (not intake.active and intake.reserved is None
            and time.monotonic() - intake.changed_at >= intake.quiet_seconds
            and intake.revision <= max(intake.handled, intake.local_reply_revision))


async def job_feed(send, user_id, room_id, record, connected_at, session_id='', dialogue=None):
    """The room's jobs, from this server (own mode): results, errors and questions to the owner go into the call as
    commentary (spoken) the moment they appear. Nothing else is pushed. The running work's STATE is read on demand by
    the backend model (job_status) when the owner's words concern it; pushing it as thinking, on a timer or at each
    utterance, made the speech model say 「うん、もう少し待って」 unprompted (2026-09-22 17:46) or fed it into unrelated
    turns. Before, the phone polled the job list every 1.5s and appended; the phone now carries audio only."""
    from app.services.command_job_state import list_owned, TERMINAL
    from app.services.voice_stage import for_room
    from app.services.voice_worker_screen import Follower
    from app.services import voice_plain
    plain = voice_plain.enabled()
    from app.services import voice_router
    routed = plain and voice_router.enabled()
    stage = for_room(room_id)
    follower = Follower(stage, user_id, room_id, connected_at) if stage else None
    seen = {}
    result_arrivals = {}
    displayed_cards = {}
    from app.services import voice_progress
    pacer = voice_progress.Pacer(spoken_title)
    jobs = []
    while True:
        if routed and session_id not in ENDING:
            await tell_notes(send, pacer, jobs, dialogue, record)
        await asyncio.sleep(FEED_SECONDS)
        try: jobs = await asyncio.to_thread(list_owned, user_id, room_id, connected_at)
        except Exception: continue
        if follower is None:
            stage = for_room(room_id)
            if stage:
                follower = Follower(stage, user_id, room_id, connected_at)
        if follower and session_id not in ENDING:
            try:
                follower.update(jobs)
            except Exception:
                logger.exception('worker screen unavailable room=%s', room_id)
        for job in jobs:
            source_session = (job.get('draft_context') or {}).get('session')
            if source_session and source_session != session_id:
                continue
            events = job.get('events') or []
            previous = seen.get(job['id'])
            old = job.get('created_at', '') < connected_at
            if routed:   # what a job marked before the call is not news
                pacer.observe(job, events, catch_up=previous is None and old)
            if previous is None and old and job['state'] in TERMINAL:
                seen[job['id']] = job.get('seq', 0)
                continue   # finished before the call: not news
            fresh = [e for e in events if e.get('seq', 0) > (previous or 0)]
            if previous is None and old: fresh = fresh[-1:]
            if not fresh: continue
            draft = job.get('proposal_change')
            if stage and draft and not old and draft != displayed_cards.get(job['id']):
                from app.services.outbound_message_service import OutboundMessageService
                saved = await asyncio.to_thread(OutboundMessageService().get, draft['proposal'], user_id)
                if saved and saved['source_room_id'] == room_id and saved['status'] == 'pending':
                    stage._put_card(saved)
                    displayed_cards[job['id']] = draft
            if dialogue is not None and time.monotonic() < getattr(dialogue, 'speaking_until', 0):
                continue
            if routed and session_id not in ENDING:
                if dialogue is not None and time.monotonic() < getattr(dialogue, 'routing_until', 0):
                    continue   # a delegation is being answered: anything given now would cancel its acknowledgement
            said = [e for e in fresh if e.get('kind') in SPOKEN]
            # Do not inject a completed task into a new request while its words
            # or backend decision are still arriving. Keep the event unread so
            # it is delivered after the conversation settles, never lost.
            if not plain and said and all(e['kind'] == 'result' for e in said) and session_id not in ENDING:
                key = (job['id'], said[-1]['seq'])
                arrived = result_arrivals.setdefault(key, time.monotonic())
                if dialogue is not None and (time.monotonic() - arrived < RESULT_SETTLE_SECONDS
                                             or not result_can_interrupt(dialogue)):
                    continue
                result_arrivals.pop(key, None)
            seen[job['id']] = job.get('seq', 0)
            for e in said:
                if session_id in ENDING:
                    # Being hung up: not said. A result that arrived before the end was chosen was kept out of the chat
                    # for the call (command_center), so it is written there now; later ones the chat gets as usual.
                    if not job.get('from_call') and e['kind'] == 'result' and str(e.get('at') or '') < ENDING[session_id]:
                        try:
                            from app.services.chat_service import ChatService
                            await ChatService().send_message(room_id, user_id, e['text'], sender_type='ai')
                        except Exception:
                            logger.exception('call ending: result not written room=%s', room_id)
                    continue
                # The report is written for the chat (headings, bullets, every detail). Given as the words to say, it was
                # read out like a script (2026-10-02). It goes in as material; what to say is Dan's own, in conversation.
                task = job.get('task', '').split('参考の直前会話')[0].replace('今回のユーザー発言（原文）:', '').strip()[:80]
                if plain:
                    # The fact only, in a sentence that may be said as it is; the full report is read when wanted
                    # (voice_router 'status'). When and how to say it is the speech model's (voice_plain).
                    from app.services.voice_say import say
                    kind, said_now = voice_plain.job_said(e['kind'], spoken_title(job), e['text'])
                    said_now = await say(send, kind, said_now, record)
                    pacer.told()   # an update right after it was strung onto it (12/17 20:51)
                    record('job_spoken', job_id=job['id'][:8], kind=e['kind'], chars=len(said_now), plain=True)
                    continue
                material = {'result': '作業「%s」の結果:\n%s', 'error': '作業「%s」で起きた問題:\n%s',
                            'confirmation': '作業「%s」から本人への確認:\n%s'}[e['kind']] % (task, e['text'][:1500])
                if e['kind'] == 'result':
                    material = result_material(job, e)
                try:
                    from app.services.voice_furigana import annotate
                    material = annotate(material)
                except Exception:
                    pass
                for part in chunks(material):
                    await send({'type': 'session.thinking.append', 'event_id': f'dan-{time.time_ns()}', 'delegation_id': None, 'content': part})
                cue = {'result': '今渡した結果記録のverified_resultに書かれた事実だけを、原則1文で伝える。直近の依頼・追加条件を混ぜて完了と答えない。結果にない変更の完了は未確認です。判断に必要な金額・日時・相手・制約は残す。依頼の復唱、確認のお願い、追加の申し出は足さず、相手に話す番を返す。詳しい説明を求められている時は必要な長さで答える。',
                       'error': '今の作業で問題が起きた。何が起きて、どうするかを、本人に会話として短く伝える。',
                       'confirmation': '今の作業から本人に確認したいことがある。何を確かめたいかを、会話として短く聞く。'}[e['kind']]
                await send({'type': 'session.commentary.append', 'event_id': f'dan-{time.time_ns()}', 'delegation_id': None, 'content': cue})
                record('job_spoken', job_id=job['id'][:8], kind=e['kind'], chars=len(material))


FINDING = '【途中】'


def job_title(job):
    from app.services import voice_router
    return voice_router.job_label(job)


def spoken_title(job):
    from app.services import voice_router
    return voice_router.spoken_title(job)


async def tell_notes(send, pacer, jobs, dialogue, record):
    """How the call's work goes, told without being asked when the conversation is quiet (voice_progress): one update at
    a time, as facts the speech model says in its own words; nothing after the owner asked for quiet. Named as before:
    the call's map reads who gave a text by this name (dev-lead call-scene, flow-build)."""
    from app.services import voice_progress
    if not voice_progress.calm(dialogue):
        return
    hush = voice_progress.hushed(dialogue)
    idle = voice_progress.idle(dialogue) if dialogue is not None else None
    for job in jobs:
        text = pacer.due(job, hush=hush, idle=idle)
        if text:
            from app.services.voice_say import say
            said = await say(send, 'note', text, record)
            record('job_finding_spoken', job_id=job['id'][:8], chars=len(said))
            return


def step_words(event, placed):
    """A job's step in plain words: its own note for a progress line; for a tool, what it does (voice_parts.DOING), not
    the tool's name (「browser:click」「lookup」 went into the state as they were in the 2026-11-05 backend run)."""
    from app.services import voice_parts
    text = str(event.get('text') or '').strip()
    if event.get('kind') == 'progress':
        return text.splitlines()[0][:200] if text else ''
    if placed:   # where_it_is already says what the browser does
        return ''
    name, _, action = str(event.get('label') or text).partition(':')
    return voice_parts.DOING.get(action.strip(), '') or voice_parts.DOING.get(name.strip(), '')


GREETING_SECONDS = 4.5


async def summon_feed(send, user_id, record, dialogue=None):
    """Dan called the owner (owner_summon) while a call is going, or the owner answered a ringing summons by starting this
    call: the call's Dan says why at once, in his own words, with every digit. Each summons is said once."""
    from app.services import owner_summon
    # Phones before Done 1.0.84 open a call with 「もしもし」 (about 2-3 s after the session starts). Said at the same
    # moment, the two ran into each other: 「い。今すぐやもしもし、」 (2026-10-27 22:17). A call that starts says it after.
    await asyncio.sleep(GREETING_SECONDS)
    while True:
        try: due = [s for s in await asyncio.to_thread(owner_summon.live, user_id) if not s.get('spoken')]
        except Exception: due = []
        for s in due:
            await asyncio.to_thread(owner_summon.mark_spoken, s['id'])
            from app.services import voice_plain
            if voice_plain.enabled():
                from app.services.voice_say import say
                await say(send, 'summon', '呼び出した用件: ' + s['reason'], record)
                if dialogue is not None:   # the owner's 「押したよ」 answers it (voice_router 'reply')
                    dialogue.summons.append({'id': s['id'], 'room_id': s.get('room_id'), 'reason': s['reason'], 'at': time.monotonic()})
                record('summon_spoken', summon_id=s['id'][:8], plain=True)
                continue
            await send({'type': 'session.thinking.append', 'event_id': f'dan-{time.time_ns()}', 'delegation_id': None,
                        'content': '電話の相手に今すぐしてもらう必要があること（ダンが呼び出した用件）:' + chr(10) + s['reason']})
            await send({'type': 'session.commentary.append', 'event_id': f'dan-{time.time_ns()}', 'delegation_id': None,
                        'content': ('呼び出した用件を、前置きなしで今すぐ短く伝える（「本人」「呼んだ理由」とは言わない）。'
                                    '番号や金額は全部の桁をはっきり言う。')})
            record('summon_spoken', summon_id=s['id'][:8])
        await asyncio.sleep(1)


async def chat_feed(send, room_id, dialogue, record):
    """What the owner sends to this room's chat during the call reaches the Dan on the call (voice_calls), as if said on the
    call: the speech model takes it up itself, in its own words. It went in as silent context first, and Dan said nothing
    about a link until the owner asked whether it had been seen (2026-10-01 21:17 -> 21:20). How to react is not prescribed.
    Also the owner's turn for the work handed on from the call."""
    from app.services import voice_calls
    done = 0
    while True:
        await asyncio.sleep(.5)
        try: items, done = await asyncio.to_thread(voice_calls.take_items, room_id, done)
        except Exception: continue
        from app.services.voice_say import say
        for item in items:
            text = item['text']
            if item['kind'] == 'touch':
                # the owner pressed something on the call's screen (a pin, a photo card, a frame; 2026-11-12): they are
                # pointing at it. It goes in as their words, so the lookups and the work that read the transcript see it too
                dialogue.add('user', '（画面で押した）' + text + chr(10))
                await say(send, 'touch', '本人が通話の画面で押したもの（「これの話」という指し示し）: ' + text, record)
                record('touch_in_call', chars=len(text))
                continue
            if item['kind'] == 'typed':
                # typed into the call instead of said (2026-12-17): the owner's own words, as written. Given the way a
                # whisper the server heard is (voice_whisper): what he said now, then commentary, after which Dan speaks.
                from app.services.voice_whisper import as_heard
                dialogue.add('user', text + chr(10))
                dialogue.typed_at = dialogue.heard_at
                # the ear judges it as it judges what was said, so a typed request starts its work as soon (run2 of 12/17: it
                # waited ~10 s for Dan's promise, the router's last catch, because no judgement of the words existed)
                if dialogue.prefetch is not None:
                    try: dialogue.prefetch.heard(dialogue)
                    except Exception as exc: record('prefetch_failed', error_type=type(exc).__name__)
                await send({'type': 'session.instructions.append', 'event_id': f'dan-typed-{time.time_ns()}', 'delegation_id': None,
                            'content': as_heard(text)})
                await say(send, 'heard', f'本人：「{text}」', record)
                record('typed_in_call', chars=len(text))
                continue
            dialogue.add('user', '（チャットに送った）' + text + chr(10))   # the whole of it, addresses too, is in the call's transcript the work reads
            await say(send, 'chat', 'チャットに送ってきたもの: ' + text, record)
            record('chat_in_call', chars=len(text))


def __getattr__(name):
    if name == 'LEFT_OVER':
        from app.services import prompt_store
        return prompt_store.text('call/unfinished')
    raise AttributeError(name)

AFTER_RUNNING = ('電話が切れた。通話の最後に残った依頼の候補（自動抽出。これ自体は本人の承認ではない）:\n{task}\n'
                 'この作業で既にやっている・やる予定の内容なら重ねず、足りない分だけ、この作業の中で済ませる。'
                 '結果は今の作業の報告にまとめる。通話の原文: {context}')

AFTER_TASK = ('通話で残った依頼の候補（自動抽出。これ自体は本人の承認ではない）:\n{task}\n'
              'まず本人・部屋が一致する通話原文ファイルを読む: {context}\n'
              '原文とこの部屋の最新の会話・既存作業を照合し、未完了の依頼だけ続ける。既存作業に重ねて開始しない。'
              '通話は終わっているので、結果はこの部屋のチャットに文章で報告する。'
              '本人の明示承認は、提示された対象・内容・金額に対する本人の返事を原文で確認して引き継ぐ。'
              '同じ条件への有効な承認が確認できたら、承認済みの範囲を進め、同じ承認を取り直さない。'
              '抽出文・要約・候補選択・予算指定だけから承認を作らない。'
              '原文で承認対象が特定できない、条件変更・取消・保留・未回答の質問がある場合は、準備までにし確定前に確認する。')


def keep_handoff(user_id, room_id, turns, began_iso, left):
    """Private original evidence for the worker, including early approvals and late cancellations.

    This is task state, not a public attachment or a diagnostic log. It also retains
    unaccepted requests when one enqueue fails, so later requests are not lost.
    """
    import hashlib
    from uuid import uuid4
    folder = FOLLOWUP_ROOT / hashlib.sha256((user_id + ':' + room_id).encode()).hexdigest()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / (str(uuid4()) + '.json')
    with path.open('x', encoding='utf-8') as f:
        os.chmod(path, 0o600)
        json.dump({'user_id':user_id, 'room_id':room_id, 'began':began_iso, 'turns':turns,
                   'requests':left, 'requests_source':'automatic extraction, not authorization', 'receipts':[]}, f, ensure_ascii=False)
    return path


UI_REQUESTS = Path.home() / '.dan/workspace/dev-lead/call-ui-requests.jsonl'


def remember_call_ui(user_id, room_id, began, talk, candidates):
    """Store owner quotes as design evidence only. No speech, tools or task creation."""
    import re
    from app.services.owner import resolve_owner_user_id

    owner_turns = [
        t['text'].split('（チャットに送った）')[0]
        for t in talk if t['role'] == 'user'
    ]
    quotes = []
    if isinstance(candidates, list):
        for quote in candidates:
            if (isinstance(quote, str) and quote.strip() and
                    any(quote in turn for turn in owner_turns)):
                quotes.append(quote.strip())
    # Also catch direct wishes when the extraction was unavailable or omitted a quote.
    for turn in owner_turns:
        for sentence in re.findall(r'[^。！？!?\n]+[。！？!?]?', turn):
            if re.search(r'(?:ここに|この辺に|この画面に|通話画面|電話の画面|通話中の画面|通話のUI).{0,80}'
                         r'(?:出てほしい|出してほしい|表示してほしい|いらない|あるといい|消してほしい)', sentence):
                if not any(q in sentence or sentence in q for q in quotes):
                    quotes.append(sentence.strip())
    if not quotes or not user_id or user_id != resolve_owner_user_id():
        return
    UI_REQUESTS.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with open(UI_REQUESTS, 'a+', encoding='utf-8',
              opener=lambda name, flags: os.open(name, flags, 0o600)) as out:
        if os.name == "posix":
            import fcntl
            fcntl.flock(out.fileno(), fcntl.LOCK_EX)
        out.seek(0)
        existing = set(out)
        for quote in dict.fromkeys(quotes):
            line = json.dumps(dict(began=began, room=room_id, quote=quote), ensure_ascii=False) + '\n'
            if line not in existing:
                out.write(line)


async def after_call(user_id, room_id, turns, began_iso, completed=()):
    """What the call left undone is done after it (owner, 2026-10-01): a question still being answered or work not yet handed
    on when the phone hung up was lost. The call's words are read once; each thing left becomes work in the room, whose
    result is said in the room's chat. Nothing left, nothing happens."""
    talk = [t for t in turns if t['text'].strip()]
    if not room_id or not any(t['role'] == 'user' for t in talk):
        return []
    from app.services.command_job_state import list_owned
    from app.services import api_job_providers, inbox
    during = [j for j in await asyncio.to_thread(list_owned, user_id, room_id, began_iso) if (j.get('created_at') or '') >= began_iso]
    from app.services.voice_router import TRANSCRIPT
    jobs = [{'id': j.get('id'), '依頼': (j.get('draft_context') or {}).get('instruction') or
                     j.get('task', '').split(TRANSCRIPT)[0].split('参考の直前会話')[0][:4000],
             '状態': j.get('state'), '作業結果': str(j.get('result') or '')[:4000],
             '受け取った追加条件': [i.get('text') for i in j.get('inputs', []) if i.get('revision', 0) <= (j.get('applied_revision') or 0)]}
            for j in during]
    jobs.extend(completed)
    text = chr(10).join(('ユーザー' if t['role'] == 'user' else 'Dan') + ': ' + t['text'].strip() for t in talk)
    import re
    target_id = None
    ui_quotes = []
    try:
        inbox._env()
        provider = api_job_providers.make(os.environ.get('DAN_API_JOB_MODEL', 'deepseek-flash'))
        from app.services import prompt_store
        provider.start(prompt_store.text('call/unfinished'), [], [f'通話中に始めた作業: {json.dumps(jobs, ensure_ascii=False)}' + chr(10) + '書き起こし:' + chr(10) + text])
        step = await provider.step()
        parsed = json.loads(re.search(r'\{.*\}', step['text'], re.S).group(0))
        ui_quotes = parsed.get('ui_quotes')
        if not isinstance(parsed.get('left'), list): raise ValueError('missing leftover decisions')
        target_id = parsed.get('target_job_id')
        left = list(dict.fromkeys(x['task'].strip() for x in parsed.get('left', []) if isinstance(x, dict) and isinstance(x.get('task'), str) and x['task'].strip()))
    except Exception:
        # An extraction failure is not evidence that no work remains. A normal
        # worker can read the original call and reconcile it against existing jobs.
        left = ['通話原文と既存作業を照合し、未完了の依頼があれば続ける。取消・完了・既存作業は重ねて実行しない。']
    try:
        await asyncio.to_thread(remember_call_ui, user_id, room_id, began_iso, talk, ui_quotes)
    except Exception:
        logger.exception('call UI feedback could not be saved')
    from app.services.command_center import execute
    if left:
        path = keep_handoff(user_id, room_id, talk, began_iso, left)
        state = json.loads(path.read_text(encoding='utf-8'))
        # What was left goes as ONE piece of work: to the call's work that is still running when there is one, otherwise
        # one new job. 2026-10-27: 「今どういう状況」 about a running transfer became a second job that redid the whole
        # transfer and waited 297 s for the phone; at 00:32 one call became three jobs queued on the phone.
        tasks = left[0] if len(left) == 1 else chr(10).join(f'{i}. {t}' for i, t in enumerate(left, 1))
        running = [j for j in during if j.get('state') == 'running' and j.get('id') == target_id]
        from app.services.call_send import wants_send
        if wants_send(tasks) or ('送信' in tasks and any(s in tasks for s in ('連絡','メール','LINE','メッセージ'))):
            candidates = [j for j in during if j.get('state') == 'running' and j.get('from_call')
                          and wants_send((j.get('draft_context') or {}).get('instruction') or '')]
            running = candidates if len(candidates) == 1 else []
        receipt = None
        if len(running) == 1:
            from app.services import command_job_state
            target = max(running, key=lambda j: j.get('created_at') or '')
            try:
                await asyncio.to_thread(command_job_state.control, target['id'], user_id, room_id, 'update',
                    AFTER_RUNNING.format(task=tasks[:2000], context=path))
                receipt = {'accepted': True, 'updated_job': target['id']}
            except Exception as exc:
                logger.warning('call handoff to running job %s failed: %s', target['id'][:8], exc)
        if receipt is None:
            try:
                # Parallel work, as the call's own work (voice_router.start_chat_dan): on 11/6 21:36 the left-over
                # train request ran on DeepSeek (WORK_ENGINE 'api') and pressed an unpressable page 48 times in 3.5 min.
                receipt = await execute({'action': 'work', 'task': AFTER_TASK.format(task=tasks[:2000], context=path), 'engine': 'make'}, room_id, user_id)
            except Exception as exc:
                receipt = {'accepted':False, 'error_type':type(exc).__name__}
                logger.exception('call handoff failed room=%s', room_id)
        for task in [tasks]:
            state['receipts'].append({'task':task, 'result':receipt})
            # Atomic checkpoint. Never retry an ambiguous execute: it may have
            # created a durable job already. Keep evidence for reconciliation.
            temporary = path.with_suffix('.tmp')
            with temporary.open('w', encoding='utf-8') as f:
                os.chmod(temporary, 0o600)
                json.dump(state, f, ensure_ascii=False)
            os.replace(temporary, path)
    return left


async def call_log(room_id, user_id, began, seconds, by='owner'):
    """The room's record of a call, like a phone's call history: one line with when and how long. The call's words stay
    in the room's history for Dan (🎙 lines) but the screens show this line instead of them (owner, 2026-09-30: the
    transcript made the chat unreadable; a call is remembered as a call). Dated at the call's start, so it sits where the
    call happened among the reports and anything shown during it. `by` is who placed the call: the screens put the line
    on that side (owner's calls "📞 ダンと通話" on the right, Dan's calls "📞 ダンからの通話" on the left)."""
    from zoneinfo import ZoneInfo
    from app.services.chat_service import ChatService
    local = ZoneInfo('Asia/Tokyo')
    start = began.astimezone(local)
    end = datetime.fromtimestamp(began.timestamp() + seconds, local)
    length = f'{seconds // 60}分{seconds % 60}秒' if seconds >= 60 else f'{seconds}秒'
    head = '📞 ダンからの通話' if by == 'dan' else '📞 ダンと通話'
    await ChatService().send_message(room_id, user_id, f'{head} {start:%H:%M}〜{end:%H:%M}（{length}）',
                                     sender_type='system', created_at=began.isoformat())


async def _run(session_id, user_id, room_id, api_key, own, backend=None, connection=None):
    import websockets
    record = lambda phase, **fields: note(session_id, room_id, phase, **fields)
    started, began = time.monotonic(), datetime.now(timezone.utc)
    counts, dialogue, working, spoke, stage = {}, Dialogue(), set(), {}, None
    dialogue.began_iso = began.isoformat()
    stop_control = hangup = background = router = whisper = None
    dialogue.home_room = room_id or ''
    dialogue.session_id = session_id
    if own and room_id:
        await asyncio.to_thread(dialogue.set_focus, room_id)
    def connect():
        return websockets.connect(URL.format(session_id=session_id), additional_headers={'Authorization': 'Bearer '+api_key},
                                  max_size=8*1024*1024, open_timeout=10)
    try:
        transport = connection if connection is not None else connect()
        async with contextlib.AsyncExitStack() as held:
            socket = await held.enter_async_context(transport)
            record('sideband_attached', elapsed_ms=round((time.monotonic()-started)*1000), own=bool(own))
            lock = asyncio.Lock()

            async def reattach(exc):
                """The line to the call broke while the call goes on (12/17 21:10, a test call: 「keepalive ping timeout」
                at 73 s; the call went on for five more minutes, the work's result never reached Dan, and all he could
                say was 「ごめんね、まだ待っててね」). The same call is attached again; what was said or given meanwhile
                waits on the lock and goes to the new line. True when attached."""
                nonlocal socket
                if connection is not None or session_id in ENDING or isinstance(exc, websockets.ConnectionClosedOK):
                    return False
                async with lock:
                    for attempt, pause in enumerate(REATTACH_PAUSES, 1):
                        await asyncio.sleep(pause)
                        try:
                            socket = await held.enter_async_context(connect())
                        except Exception as failed:
                            record('sideband_reattach_failed', attempt=attempt, error_type=type(failed).__name__, detail=str(failed)[:160])
                            continue
                        record('sideband_reattached', attempt=attempt, after_s=round(time.monotonic()-started),
                               why=str(exc)[:160])
                        return True
                return False
            async def send(event):
                line = socket
                try:
                    async with lock: await socket.send(json.dumps(event, ensure_ascii=False))
                except websockets.ConnectionClosed:
                    # the line broke under this send: it goes on the line attached again (reattach), if one comes soon
                    if connection is not None or session_id in ENDING: raise
                    waited = time.monotonic()
                    while socket is line and time.monotonic() - waited < sum(REATTACH_PAUSES) + 25:
                        await asyncio.sleep(.2)
                    if socket is line: raise
                    async with lock: await socket.send(json.dumps(event, ensure_ascii=False))
                if event.get('type') in GIVEN_TYPES:   # every text the speech model is given, with where it came from
                    given(record, event, sys._getframe(1).f_code.co_name)
            # the owner's words are still arriving: voice_say holds what it gives until he has been quiet OWNER_QUIET_S
            send.owner_speaking = lambda: time.monotonic() - spoke.get('owner', 0) < OWNER_QUIET_S
            from app.services import voice_sketch, voice_live
            state = voice_live.get_session(session_id, user_id)
            if own and state is not None:
                dialogue.standalone_call = bool(state.get('standalone_call'))
                dialogue.sketch = state['sketch'] = voice_sketch.Sketch(dialogue, send)
                from app.services import voice_owner_screen   # the screen he chose to show (call-owner-screen.tsx)
                dialogue.owner_screen = state['owner_screen'] = voice_owner_screen.Screen(dialogue)
                state['dialogue'] = dialogue   # the screens tell it which room the owner looks at (/live/backend/focus)
            pending = {}
            from app.services.voice_interruption import Interruption
            from app.services import voice_plain
            plain = voice_plain.enabled()   # nothing is said into the call but facts (voice_plain)
            record('call_mode', plain=plain)
            interruption = Interruption() if own and not plain and os.environ.get('DAN_VOICE_INTERRUPTION', '0') == '1' else None
            # Additional requests after an accepted job have a server-owned path.
            if own and not plain and os.environ.get('DAN_VOICE_TURN_INTAKE', '1') != '0':
                from app.services.voice_turn_intake import TurnIntake, dispatch_missing
                dialogue.intake = TurnIntake()
                async def conversation_only(text):
                    if dialogue.prefetch is None:
                        return False
                    return await dialogue.prefetch.fallback_is_conversation(text)
                intake_task = asyncio.create_task(dispatch_missing(dialogue.intake, send, record, conversation_only))
                working.add(intake_task); intake_task.add_done_callback(working.discard)
            if own and room_id and dialogue.intake is not None:
                from app.services.voice_actions import Actions, enabled as actions_enabled
                if actions_enabled():
                    dialogue.actions = Actions(user_id, room_id, dialogue, send, record)
                    action_task = asyncio.create_task(dialogue.actions.run())
                    working.add(action_task); action_task.add_done_callback(working.discard)
            if own and room_id and dialogue.actions is None and not plain:
                from app.services.voice_stop_control import StopControl
                stop_control = StopControl(user_id, room_id, began.isoformat(), send, record)
            from app.services import voice_whisper
            if own and voice_whisper.enabled():   # a whisper Live does not take as speech (voice_whisper)
                def whispered(text):
                    if hangup is not None: hangup.heard()
                    if stage is not None: stage.heard('user', text)
                whisper = voice_whisper.Listener(send, record, dialogue, spoke, on_words=whispered)
            hangup = None
            from app.services import voice_hangup
            async def end_by_words(by='owner_words'):
                await end_session(session_id, room_id, send, record, by)
            if own and plain and voice_hangup.enabled():
                hangup = voice_hangup.HangUp(user_id, dialogue, record, end_by_words)
            if own:
                from app.services import voice_prefetch
                if voice_prefetch.enabled(): dialogue.prefetch = voice_prefetch.Prefetch(user_id, record, room_id=room_id)
                from app.services import voice_responses, voice_lookup
                if voice_responses.background():   # lookups run beside the conversation and speak their facts (voice_lookup)
                    background = voice_lookup.open_call(session_id, user_id, room_id, dialogue, send, record)
                from app.services import voice_router
                if voice_router.enabled() and backend:   # Jev routes each delegation; this server answers it (client delegation)
                    async def end_routed():
                        await end_by_words('route_end')
                    router = voice_router.Router(session_id, user_id, room_id, dialogue, send, record, spoke, backend=backend, end_call=end_routed)
                    if background is not None: background.router = router
                    record('router_on')
                feed = asyncio.create_task(job_feed(send, user_id, room_id, record, datetime.now(timezone.utc).isoformat(), session_id, dialogue))
                working.add(feed); feed.add_done_callback(working.discard)
                if room_id:   # from now on the room's chat goes to this call, not to a chat Dan
                    from app.services import voice_calls
                    voice_calls.begin(room_id, session_id)
                    inbox = asyncio.create_task(chat_feed(send, room_id, dialogue, record))
                    working.add(inbox); inbox.add_done_callback(working.discard)
                    summons = asyncio.create_task(summon_feed(send, user_id, record, dialogue))
                    working.add(summons); summons.add_done_callback(working.discard)
                    # The stage: what the owner's screen shows while Dan talks (voice_stage). A failure there never
                    # touches the call's audio or its delegations.
                    from app.services import voice_stage
                    if voice_stage.enabled():
                        async def stage_speak(text):   # what the stage itself says into the call (a message read back, 「送りました」)
                            for part in chunks(text):
                                await send({'type': 'session.commentary.append', 'event_id': f'dan-{time.time_ns()}', 'delegation_id': None, 'content': part})
                            record('stage_spoken', chars=len(text))
                        try: stage = voice_stage.Stage(room_id, session_id, dialogue, record, user_id=user_id, speak=stage_speak)
                        except Exception as exc: record('stage_failed', error_type=type(exc).__name__, detail=str(exc)[:160])
                        if router is not None: router.stage = stage
                        if stage and getattr(dialogue, 'standalone_call', False):
                            from app.services.owner import resolve_owner_user_id
                            if router: dialogue.direct_results = router.direct_results
                            from app.services.command_center import room_instructions
                            try:
                                stage.direct_allowed = bool(user_id and user_id == await asyncio.to_thread(resolve_owner_user_id)
                                                            and await asyncio.to_thread(room_instructions, room_id, user_id))
                            except Exception as exc:
                                record('direct_unavailable', error_type=type(exc).__name__)
                            if getattr(stage, 'direct_allowed', False):
                                try:
                                    from app.services.call_direct import open_next_video
                                    open_next_video(stage)
                                except Exception as exc:
                                    record('next_video_unavailable', error_type=type(exc).__name__)
            while time.monotonic()-started < MAX_SECONDS:
                try: event = json.loads(await socket.recv())
                except (TypeError, ValueError): continue
                except websockets.ConnectionClosed as exc:
                    if await reattach(exc): continue
                    raise
                kind = str(event.get('type') or '')
                counts[kind] = counts.get(kind, 0)+1
                if kind == 'session.delegation.created':
                    dialogue.delegated_at = time.monotonic()
                    delegation = event.get('delegation') or {}
                    if router is None and own and delegation.get('target') == 'client':
                        # A call created as routed whose spec did not reach here: unanswered, its delegations would leave the
                        # speech model waiting. The router is made now, with the earlier backend built here.
                        from app.services import voice_router, voice_responses
                        async def end_routed():
                            await end_by_words('route_end')
                        router = voice_router.Router(session_id, user_id, room_id, dialogue, send, record, spoke, stage=stage, end_call=end_routed,
                                                     backend=voice_responses.delegation(room_id, user_id)['responses'])
                        if background is not None: background.router = router
                        record('router_on', late=True)
                    if router is not None and delegation.get('target') == 'client' and delegation.get('id'):
                        router.delegated(str(delegation['id']))
                    if dialogue.intake is not None:
                        dialogue.intake.begin(str((event.get('delegation') or {}).get('id') or ''), event.get('offset_ms'), event.get('client_event_id'))
                if kind == 'response.event' and dialogue.intake is not None:
                    inner = event.get('event') or {}
                    if inner.get('type') == 'response.created':
                        dialogue.intake.begin(str(event.get('delegation_id') or ''))
                # When each side starts speaking, as times only (no words, no audio): a first delta after 1.5 s of quiet.
                # Without it, why Dan was silent for some seconds after an answer reached it could not be told (2026-10-01).
                if kind in ('session.output_audio.delta', 'session.input_transcript.delta'):
                    side = 'dan' if kind == 'session.output_audio.delta' else 'owner'
                    now = time.monotonic()
                    if now - spoke.get(side, 0) > 1.5: record('speech_start', side=side, at_s=round(now - started, 2))
                    spoke[side] = now
                if interruption is not None:
                    try:
                        await interruption.handle(event, send, record)
                    except Exception as exc:
                        record('conversation_yield_failed', error_type=type(exc).__name__)
                        interruption = None  # no retry of an uncertain send; preserve the call
                if whisper is not None and kind == 'session.input_audio.append' and event.get('audio'):
                    whisper.audio(event['audio'])
                elif whisper is not None and kind == 'session.output_audio.delta' and event.get('delta'):
                    whisper.dan_audio(event['delta'])
                if 'audio' in kind: continue   # reflected audio: counted, never stored
                if kind == 'session.input_transcript.delta':
                    if stage and getattr(stage, 'direct', None) and time.monotonic()-dialogue.heard_at > .35:
                        v = stage.direct
                        dialogue.direct_moment = (v['rev'], v.get('selected',''), v.get('at',0))
                    if whisper is not None: whisper.heard()
                    dialogue.add('user', event.get('delta') or '')
                    if dialogue.intake is not None:
                        dialogue.intake.heard(event.get('delta') or '', event.get('end_ms'))
                    if dialogue.actions is not None:
                        dialogue.actions.heard(event.get('start_ms'), event.get('end_ms'))
                    if stop_control is not None:
                        stop_control.heard(event.get('delta') or '', event.get('start_ms'), event.get('end_ms'))
                elif kind == 'session.output_transcript.delta':
                    dialogue.speaking_until = time.monotonic() + 1.2
                    dialogue.add('assistant', event.get('delta') or '')
                    # Dan's words, not his audio: output audio arrives without pause (silence too), so a quiet Dan was never
                    # seen and every hang-up waited the full MAX_GOODBYE_S (2026-11-03, voice_goal_call.py).
                    spoke['dan_words'] = time.monotonic()
                if stage is not None and kind in ('session.input_transcript.delta', 'session.output_transcript.delta'):
                    try: stage.heard('user' if kind == 'session.input_transcript.delta' else 'assistant', event.get('delta') or '')
                    except Exception as exc: record('stage_failed', error_type=type(exc).__name__, detail=str(exc)[:160])
                if kind == 'response.event':
                    inner = event.get('event') or {}
                    counts['response.event:'+str(inner.get('type'))] = counts.get('response.event:'+str(inner.get('type')), 0)+1
                if counts[kind] <= 3 or 'delegation' in kind or kind in ('session.closed', 'error'):
                    record('sideband_event', **summary(event))
                if kind == 'session.input_transcript.delta' and hangup is not None:
                    hangup.heard(event.get("delta") or "")
                if kind == 'session.input_transcript.delta' and dialogue.prefetch is not None:   # the owner's words so far, added above
                    try: dialogue.prefetch.heard(dialogue)
                    except Exception as exc: record('prefetch_failed', error_type=type(exc).__name__)   # the call goes on without it
                if own and kind == 'error':
                    await report_backend_failure(send, event, dialogue, record)
                if own and kind == 'response.event':
                    # tasks run in creation order: a function call is registered (no await before it) before the
                    # response's completion gathers the outputs; the receive loop itself never waits on a function
                    task = asyncio.create_task(handle_response_event(send, session_id, user_id, room_id, event, dialogue, record, pending))
                    working.add(task); task.add_done_callback(working.discard)
                if kind == 'session.closed': break
    except Exception as exc:
        record('sideband_failed', error_type=type(exc).__name__, detail=str(exc)[:200])
        logger.info('voice sideband ended: %s', type(exc).__name__)
    finally:
        if router is not None:
            try: await router.close()
            except Exception: pass
        if background is not None:
            from app.services import voice_lookup
            voice_lookup.close_call(background)
        if whisper is not None: whisper.close()
        if dialogue.actions is not None: dialogue.actions.closed = True
        if dialogue.intake is not None: dialogue.intake.close()
        if stop_control is not None: stop_control.close()
        if hangup is not None:
            try: await hangup.close()
            except Exception: pass
        for task in working: task.cancel()
        if dialogue.prefetch is not None:
            try: await dialogue.prefetch.close()
            except Exception: pass
        ENDING.pop(session_id, None)
        try:
            from app.services import voice_calls
            voice_calls.end(room_id, session_id)
        except Exception:
            pass
        record('sideband_closed', seconds=round(time.monotonic()-started), counts=dict(sorted(counts.items(), key=lambda x: -x[1])[:20]))
        if stage is not None:
            try: stage.close()
            except Exception: logger.exception('stage not closed room=%s', room_id)
        try:
            await call_log(room_id, user_id, began, round(time.monotonic()-started))
        except Exception:
            logger.exception('call log not written room=%s', room_id)
        # Handoff has its own lifetime. A socket cancellation or a presentation
        # deadline must not cancel execute midway through several requests.
        task = asyncio.create_task(finish_call(user_id, room_id, dialogue, began, own, stage, record))
        _after_tasks.add(task)
        from app.core.generations import track
        track('after-call', session_id)
        def finished_after(task):
            _after_tasks.discard(task)
            track('after-call', session_id, False)
        task.add_done_callback(finished_after)
        await asyncio.shield(task)


async def finish_call(user_id, room_id, dialogue, began, own, stage, record):
    # The call's decisions are not posted to the chat after a call (owner, 2026-11-27: 「個人的にはいらない」). The work
    # reads the whole call; what the call left undone still becomes work.
    try:
        if own:
            left = await after_call(user_id, room_id, dialogue.history, began.isoformat(),
                                    getattr(dialogue, 'direct_results', ()))
            record('after_call', left=len(left))
    except Exception:
        logger.exception('after-call check failed room=%s', room_id)
