"""Parallel work inside one room: a job branches off the room's conversation and runs as its own CLI session while chat
Dan keeps talking with the owner. Opus / Fable run here (Claude Code); GPT-6 runs in command_job_runner's Codex path.

Why (2026-10-08): in one room the owner wants, e.g., to decide how to run X while research on which posts grow is under
way and another post goes out — without waiting for the research. Voice jobs could already run in parallel, but only on
GPT-6 with the last 8 messages; making with Opus ran as a turn of the room itself and waited for the room to be free.

Same model as the room: the job continues the room's own session (--resume <room session> --fork-session), so it knows
everything the room knows, and the room's session is not touched. Another model: the job starts with the room's record
rebuilt from the database (the same rebuild a room uses after its session is lost).
The job's final answer is posted in the room under the job's name. A finished job continues with a new instruction
(update): it resumes its own session. Files and the screen/phone the job changes are taken in turn (work_locks).
"""
import asyncio
import json
import logging
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

from app.services import command_job_state as state
from app.services import work_locks
from app.services import prompt_store

def _dan_ws():
    from app.paths import DAN_WORKSPACE
    return DAN_WORKSPACE.as_posix()


logger = logging.getLogger(__name__)

DEFAULT_MODEL = 'astra'
MODELS = {'opus': 'opus', 'fable': 'fable', 'astra': 'gpt-6-astra'}   # 'astra' runs on the newest Astra (model_catalog.current)


class _Labels(dict):
    def get(self, key, default=None):
        if key == 'astra':
            from app.agent.model_catalog import label
            return label(MODELS['astra'])
        return super().get(key, default)


LABELS = _Labels({'opus': 'Opus', 'fable': 'Fable'})
_procs: dict[str, subprocess.Popen] = {}

# JOB_RULES: the text is ~/.dan/workspace/prompts/work/parallel-job-rules.md (seed app/prompts/seed/), read at each use (prompt_store).
# Seconds after the worker's input is closed (its answer is in): silence this long, or this much time in all, and the
# leftover background work is cut so the answer reaches the room. 2026-10-29: a job whose worker had slept with
# ScheduleWakeup never exited, and the room showed it as running for 40 minutes.
AFTER_CLOSE_SILENCE = 180
AFTER_CLOSE_LIMIT = 900



def model_key(value):
    """'opus' / 'fable' / 'astra' from what the owner or a model said ('GPT-6', 'gpt-6-astra', 'Opus' …), else ''."""
    v = str(value or '').strip().lower().replace(' ', '')
    if not v:
        return ''
    if v in MODELS:
        return v
    if 'gpt' in v or 'astra' in v or 'codex' in v:
        return 'astra'
    if 'fable' in v:
        return 'fable'
    if 'opus' in v or 'claude' in v:
        return 'opus'
    return ''


def room_model(room_id):
    from app.agent.cli_runner import resolve_room_backend
    try:
        model, backend = resolve_room_backend(room_id)
    except Exception:
        return 'opus'
    if backend == 'codex':
        return 'astra'
    return 'fable' if model == 'fable' else 'opus'


def title_of(task):
    first = next((line.strip() for line in str(task).splitlines() if line.strip()), '')
    return (first[:57] + '…') if len(first) > 58 else first


def placeholder_name(task):
    """A name for a job started without one, until name_job sets a short one. The head of the instruction is not a name
    (2026-10-23: 「【並行作業：あなたはダン開発室の付箋「chat-short-reply…確かめるダン。直さない。気づいた…】」); a short
    「…」 in it is (a proposal's name, a file), else just 「作業」."""
    import re
    m = re.search(r'「([^「」\n]{2,32})」', str(task)[:600])
    return m.group(1) if m else '作業'


async def name_job(job_id, task):
    """Give a job started without a name a short one (a few words), once, in the background. Best effort."""
    from app.agent.cli_runner import run_oneshot_cli
    prompt = ('次の依頼を、作業の一覧に出す短い名前にしてください。日本語で12字以内、何をする作業か分かる名詞句（例: '
              '「伸びる投稿の調査」「返事の短さの点検」「注文画面の直し」）。名前だけを1行で答え、説明や括弧は書かない。\n\n依頼:\n'
              + str(task)[:3000])
    try:
        out = await asyncio.to_thread(run_oneshot_cli, prompt, 'sonnet', 60)
    except Exception:
        logger.exception('naming job %s failed', job_id)
        return
    name = next((line.strip().strip('「」"\'*#・ ') for line in str(out or '').splitlines() if line.strip()), '')
    if 2 <= len(name) <= 24:
        state.change(job_id, lambda x: x.update(title=name, auto_title=False))


_naming: dict[str, asyncio.Task] = {}


def start_naming(job_id):
    """Name a job started without a name, in the Core process that runs it (once; the task is kept so it is not dropped)."""
    s = state.read(job_id) or {}
    if not s.get('auto_title') or job_id in _naming:
        return None
    task = asyncio.get_running_loop().create_task(name_job(job_id, s.get('task', '')))
    _naming[job_id] = task
    task.add_done_callback(lambda _t: None)
    return task


async def ensure_named(job_id, wait=30):
    """Before the report is written: wait (a little) for the short name, so the card does not say 「作業」."""
    task = _naming.get(job_id) or start_naming(job_id)
    if task is None:
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), wait)
    except Exception:
        pass


def report_card(s, failed):
    """What the chat shows for a job's report: one line (the job's name and done / stopped) that opens the full text
    (ai_context.job_report; PC, phone and the dev-room chat draw it the same). 2026-10-23 本人「書かれてることが膨大過ぎて
    何から答えていいか何の話か見失う」: the report stays in the room's record for Dan, the owner gets one short reply."""
    return {'job_id': s['id'], 'title': s.get('title') or placeholder_name(s.get('task', '')),
            'state': 'stopped' if failed else 'done', 'model_label': LABELS.get(s.get('model') or '', s.get('model') or '')}


REPORT_IN_NOTE = 12000   # 部屋のダンに渡す報告の長さの上限（全文は作業の記録 state.result に残る）


def wake_room(s, failed, report=''):
    """Wake the room's Dan with the job's report so the owner gets exactly one Japanese message from the room's Dan —
    or none when nothing in the report is useful to the owner. 2026-10-25 本人: 報告の札＋まとめの2通、英語の報告、
    「意味分からん難しい話を長々されるのは困る」. The report itself is no longer posted in the chat; it stays in the
    job's record (state.result) and goes to the room's Dan in the wake-up note."""
    from app.services import followups
    name = s.get('title') or placeholder_name(s.get('task', ''))
    body = (report or '').strip()
    if len(body) > REPORT_IN_NOTE:
        body = body[:REPORT_IN_NOTE] + '\n…（ここまで。全文は parallel_work の list で読める）'
    guidance = prompt_store.text('work/parallel-report')
    note = (f'並行作業「{name}」が{"止まった" if failed else "終わった"}。報告の全文:\n'
            f'<<<報告\n{body}\n報告>>>\n{guidance}')
    return followups.create_watch(s['room_id'], s['user_id'], 'at', note, delay_seconds=3)


async def deliver(job_id, text):
    """The job's answer goes to the room's Dan, who tells the owner in one short Japanese message (or nothing). On a call
    in this room the call speaks it."""
    from app.agent.reply_text import is_silent_reply
    from app.services import voice_calls
    s = state.read(job_id)
    revision = s.get('delivered_revision', -1) + 1
    if s.get('internal_check'):
        state.change(job_id, lambda x: x.update(delivered_revision=revision, report_message_id=None))
        return None
    if s.get('quiet'):
        # Work asked from a site (X運用室) answers there. The room keeps the result in the job's state, and the room's
        # Dan reads it on his next turn (chat_routes._fetch_unseen_voice_digest); nothing is posted in the chat.
        state.change(job_id, lambda x: x.update(delivered_revision=revision, quiet_delivered_at=state.now()))
        return None
    if s.get('receiver'):
        # The receiver already wrote its answer for the owner (room_receiver.rules); waking the room's Dan to retell it
        # would wake the busy room again. Said once in the room, nothing when there is nothing to tell.
        state.change(job_id, lambda x: x.update(delivered_revision=revision))
        if not is_silent_reply(text) and str(text or '').strip():
            from app.services import inbox
            await inbox.say(s['user_id'], s['room_id'], str(text).strip())
        return None
    if voice_calls.active(s['room_id']):
        if s.get('from_call') and text.strip() and not is_silent_reply(text):
            from app.services.chat_service import ChatService
            from uuid import NAMESPACE_URL, uuid5
            message_id = str(uuid5(NAMESPACE_URL, f"dan:call-result:{job_id}:{s.get('applied_revision', 0)}"))
            await ChatService().send_message(s['room_id'], s['user_id'], text, sender_type='ai', message_id=message_id)
            state.change(job_id, lambda x: x.update(delivered_revision=revision, report_message_id=message_id))
        return None
    await ensure_named(job_id)
    s = state.read(job_id)
    failed = s.get('state') == 'failed'
    state.change(job_id, lambda x: x.update(delivered_revision=revision, report_message_id=None))
    if is_silent_reply(text):
        return None   # 「伝えることは無い」の印だけの報告は、部屋のダンも起こさない
    try:
        await asyncio.to_thread(wake_room, s, failed, text)
    except Exception:
        logger.exception('waking the room for job %s failed', job_id)
    return None


_drafts: dict = {}   # 並行作業ごとのタイムラインの下書き（作品の部屋だけ）。作業の終わりに確定する


def _kill(job_id):
    proc = _procs.get(job_id)
    if proc and proc.poll() is None:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(proc.pid)], capture_output=True,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            return
        # Mac has no taskkill: 2026-10-27 the stop itself raised FileNotFoundError and the job ended in that error.
        import psutil
        try:
            root = psutil.Process(proc.pid)
            for p in root.children(recursive=True) + [root]:
                try:
                    p.kill()
                except psutil.Error:
                    pass
        except psutil.Error:
            pass


def job_cmd(cmd):
    """The room's CLI command line, as a job runs it: whole messages only (one progress line per step), and no
    ScheduleWakeup (a sleeping worker's turn end is taken as its answer; scripts/job_tool_hook.py says the same)."""
    out = [c for c in cmd if c != '--include-partial-messages']
    for i, c in enumerate(out):
        if c == '--disallowedTools' and i + 1 < len(out):
            names = [n for n in out[i + 1].split(',') if n]
            if 'ScheduleWakeup' not in names:
                names.append('ScheduleWakeup')
            out[i + 1] = ','.join(names)
            return out
    return out + ['--disallowedTools', 'ScheduleWakeup']


def _user_line(text):
    return (json.dumps({'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'text', 'text': text}]}},
                       ensure_ascii=False) + '\n').encode('utf-8')


async def _launch(job_id, s):
    """The command line, environment and first message for this job's Claude Code session."""
    from app.agent import cli_runner as cr
    from app.agent import codex_runner as codex
    from app.services.project_service import ProjectService
    room, user = s['room_id'], s['user_id']
    project = await ProjectService().get_project_by_room_id(room) or {}
    task = s['task']
    resume, fork, content = None, False, task
    if s.get('session_id'):   # a finished job continuing with the owner's new words
        resume = s['session_id']
        pending = [i['text'] for i in s.get('inputs', []) if i['revision'] > s.get('applied_revision', 0)]
        content = '\n'.join(pending) or task
    else:
        room_session = cr._load_session(room)
        same = (room_session and codex.backend_for_session(room_session) == 'claude'
                and room_model(room) == s['model'] and cr._session_transcript_path(room_session) is not None
                and not cr._transcript_exceeds_limit(room_session))
        if same:
            resume, fork = room_session, True
            content = '（ここから並行作業）\n' + task
        else:
            context = await asyncio.to_thread(cr._build_reseed_context, room, project_id=project.get('id'), max_chars=12000)
            content = f'{context}\n\n（ここから並行作業）\n{task}' if context else task
    system_prompt, room_mcp = await cr._prepare_cli_inputs(room, user, None, None, None, dict(
        title=project.get('title', ''), description=project.get('description') or '', status=project.get('status') or 'in_progress',
        user_messages='', latest_user_message=task, room_id=room, user_id=user))
    from app.services.command_center import CONFIRMATION_RULE
    system_prompt += '\n' + _PROMPTS['JOB_RULES']() + '\n' + CONFIRMATION_RULE + (s.get('origin_note') or '')
    work_dir = f'{_dan_ws()}/jobs/{job_id[:8]}'
    Path(work_dir).mkdir(parents=True, exist_ok=True)
    cfg = json.loads(Path(room_mcp).read_text(encoding='utf-8'))
    tools_env = cfg['mcpServers']['dan-tools'].setdefault('env', {})
    tools_env.update({'DAN_COMMAND_JOB_ID': job_id, 'DAN_COMMAND_JOB_ROOT': str(state.ROOT),
                      'DAN_PARALLEL_JOB': '1', 'DAN_JOB_HARNESS': 'claude',
                      'DAN_BROWSER_ROOM': state.browser_room(job_id), 'DAN_BROWSER_HEADLESS': '1', 'DAN_WORK_DIR': work_dir})
    job_mcp = Path(room_mcp).with_name(f'mcp_job_{job_id[:8]}.json')
    job_mcp.write_text(json.dumps(cfg), encoding='utf-8')
    # 作品の部屋（エディターの「ダンと制作」）の並行作業も、部屋のダンと同じくタイムラインを直せる
    # （2026-11-14 本人: ピン・ペン・素材の枠の指示は送った時から別々に動き出す。app/services/editor_instructions.py）
    system_prompt, draft = await cr.attach_timeline_tools(
        room, str(job_mcp), system_prompt,
        actor={'kind': 'dan', 'label': f"ダン（並行作業「{s.get('title') or job_id[:8]}」）",
               'job_id': job_id, 'job_title': s.get('title') or ''})
    if draft:
        _drafts[job_id] = draft
    launch_prompt, content = cr._prepare_cli_launch_payload(system_prompt, content)
    claude_cmd, cli_js = cr._resolve_claude_cli()
    if not claude_cmd:
        raise RuntimeError('claude CLI が見つかりません')
    # Long conversations shortened without summarising (dan-compact): the same rule as the room's own sessions —
    # attached only when DAN_COMPACT_JEV is not 0 and the TypeSafe key is available, else ([], {}) and nothing changes.
    compact_args, compact_env = await asyncio.to_thread(cr._dan_compact_launch, user)
    from app.agent import cli_record
    cli_record.prune()
    cmd = cr._build_cli_cmd(claude_cmd, cli_js, str(job_mcp), launch_prompt, resume_session_id=resume,
                            fork_session=fork, model=MODELS[s['model']], extra_args=compact_args,
                            debug_file=cli_record.debug_file_path(room, backend=f'job_{job_id[:8]}'))
    cmd += ['--input-format', 'stream-json']   # --settings (the file hook) comes with _build_cli_cmd
    from app.core.generations import core_env
    env = {k: v for k, v in core_env().items() if k != 'ANTHROPIC_API_KEY'}
    env.update({'DAN_SESSION_ID': room, 'DAN_ROOM_ID': room, 'DAN_COMMAND_JOB_ID': job_id, 'DAN_WORK_DIR': work_dir,
                'CLAUDE_CODE_ENABLE_TASKS': 'true', 'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'Never',
                'GH_PROMPT_DISABLED': '1', 'CI': '1', 'NO_COLOR': '1'})
    env.update(compact_env)
    if project.get('id'):
        env['DAN_PROJECT_ID'] = project['id']
    from app.config import settings
    for key in ('SUPABASE_URL', 'SUPABASE_KEY', 'SUPABASE_SERVICE_ROLE_KEY'):
        if getattr(settings, key, None) and key not in env:
            env[key] = getattr(settings, key)
    return cmd, env, content, job_mcp


async def _session(job_id, s, first):
    """One Claude Code process for this job: the first message, then any words the owner adds while it works.
    Returns the final answer. Raises on a CLI error."""
    cmd, env, first_text, job_mcp = first
    cmd = job_cmd(cmd)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=env, cwd=_dan_ws(), creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    _procs[job_id] = proc
    lines: queue.Queue = queue.Queue()
    from app.agent import cli_record
    room = env.get('DAN_ROOM_ID') or job_id
    stray_tag = f'job_{job_id[:8]}'

    def reader():
        try:
            for raw in proc.stdout:
                lines.put(raw)
        finally:
            lines.put(None)
    threading.Thread(target=reader, daemon=True).start()

    def drain_stderr():
        # The worker's own words outside the JSON stream (errors, retries) used to go to DEVNULL; they are the only
        # clue left when a worker freezes, so they go to the room's record (cli_record) instead.
        try:
            for raw in proc.stderr:
                cli_record.stray_line(room, stray_tag, raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else raw,
                                      source='stderr')
        except Exception:
            pass
    threading.Thread(target=drain_stderr, daemon=True).start()
    revision = state.read(job_id)['revision']
    proc.stdin.write(_user_line(first_text)); proc.stdin.flush()
    state.change(job_id, lambda x: x.update(applied_revision=max(x['applied_revision'], revision)))

    def send_new_words():
        """The owner's new words go to the running session at once (it takes them after the current step)."""
        cur = state.read(job_id)
        fresh = [i for i in cur['inputs'] if i['revision'] > cur['applied_revision']]
        if not fresh or proc.poll() is not None or proc.stdin.closed:
            return
        proc.stdin.write(_user_line('\n'.join(i['text'] for i in fresh))); proc.stdin.flush()
        rev = fresh[-1]['revision']

        def applied(x):
            x['applied_revision'] = max(x['applied_revision'], rev)
            state.event(x, 'applied', '追加の指示を作業に渡しました')
        state.change(job_id, applied)

    async def watch():
        while True:
            await asyncio.sleep(.5)
            if state.read(job_id)['state'] == 'cancelled':
                _kill(job_id)
                return
            send_new_words()
    watcher = asyncio.create_task(watch())
    final = ''
    closed_at = last_line = None
    try:
        while True:
            try:
                raw = await asyncio.to_thread(lines.get, True, 5)
            except queue.Empty:
                if closed_at is not None:
                    now = time.monotonic()
                    if now - last_line >= AFTER_CLOSE_SILENCE or now - closed_at >= AFTER_CLOSE_LIMIT:
                        state.publish(job_id, 'control', '返事の後に残っていた裏の作業が終わらないので打ち切りました')
                        _kill(job_id)
                        break
                continue
            last_line = time.monotonic()
            if raw is None:
                break
            try:
                event = json.loads(raw)
            except ValueError:
                cli_record.stray_line(room, stray_tag, raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else raw)
                continue
            kind = event.get('type')
            if kind == 'system' and event.get('session_id'):
                state.change(job_id, lambda x: x.update(session_id=event['session_id']))
            elif kind == 'assistant':
                for block in (event.get('message') or {}).get('content') or []:
                    if block.get('type') == 'text' and block.get('text', '').strip():
                        state.publish(job_id, 'progress', block['text'][:500])
                    elif block.get('type') == 'tool_use':
                        name = str(block.get('name') or 'tool').removeprefix('mcp__dan-tools__')
                        state.change(job_id, lambda x, n=name: x.update(current_tool={'name': n, 'started_at': state.now()}))
                        # The same words the room's own work log shows for a tool (「ファイル読み取り: x.md」), so a job seen elsewhere reads alike.
                        from app.api.project_routes import _format_tool_label
                        state.publish(job_id, 'tool', name, _format_tool_label(name, block.get('input') or {}))
            elif kind == 'result':
                if event.get('session_id'):
                    state.change(job_id, lambda x: x.update(session_id=event['session_id']))
                if event.get('is_error'):
                    raise RuntimeError(str(event.get('result') or event.get('subtype') or 'エラー')[:300])
                final = str(event.get('result') or final)
                send_new_words()
                cur = state.read(job_id)
                if cur['applied_revision'] >= cur['revision'] and not proc.stdin.closed:
                    # Nothing more to say: end of input. Words already sent are still answered before it exits.
                    proc.stdin.close()
                    closed_at = last_line = time.monotonic()
        await asyncio.to_thread(proc.wait, 30)
        return final
    finally:
        watcher.cancel()
        _kill(job_id)
        _procs.pop(job_id, None)


async def run(row):
    """One parallel job on Claude Code, from start (or continuation) to the answer posted in the room. Words the owner
    adds after the process has finished its input continue the job's own session in the same run."""
    from app.services.command_job_runner import _slots, mark_status
    job_id = row['id']
    owner = 'job:' + job_id
    job_mcp = None
    try:
        async with _slots:
            s = state.read(job_id)
            if s['state'] in state.TERMINAL:
                return
            state.publish(job_id, 'progress', '作業を始めています', state='running')
            start_naming(job_id)
            while True:
                launch = await _launch(job_id, state.read(job_id))
                job_mcp = launch[3]
                final = await _session(job_id, state.read(job_id), launch)
                cur = state.read(job_id)
                if cur['state'] == 'cancelled':
                    return
                if cur['applied_revision'] < cur['revision'] and cur.get('session_id'):
                    continue   # new words arrived as the session closed: continue it
                break
            draft = _drafts.pop(job_id, None)
            if draft:
                from app.agent import cli_runner as cr
                await asyncio.to_thread(cr._commit_mentioned_timeline_draft, s['room_id'], draft)
            if not final.strip():
                raise RuntimeError('作業の返事が空でした')
            state.publish(job_id, 'result', final[:3000], result=final, state='completed', current_tool=None, waiting_for=None)
            await deliver(job_id, final)
            await asyncio.to_thread(mark_status, job_id, 'done')
    except Exception as exc:
        logger.exception('parallel job failed %s', job_id)
        if (state.read(job_id) or {}).get('state') not in ('cancelled', 'completed'):
            text = f'作業を停止しました: {exc}'[:600]
            state.publish(job_id, 'error', text, state='failed', error=text, current_tool=None)
            try:
                await deliver(job_id, text)
            except Exception:
                logger.exception('parallel job error delivery failed %s', job_id)
            await asyncio.to_thread(mark_status, job_id, 'failed')
    finally:
        _drafts.pop(job_id, None)
        _kill(job_id)
        work_locks.release_owner(owner)
        if job_mcp:
            try:
                Path(job_mcp).unlink(missing_ok=True)
            except OSError:
                pass


def public(s):
    """A job as the room's work list shows it."""
    st = s.get('state')
    waiting = s.get('waiting_for')
    label = {'queued': '開始待ち', 'running': '進行中', 'paused': '一時停止', 'awaiting_confirmation': '確認待ち',
             'completed': '完了', 'failed': '失敗', 'cancelled': '停止'}.get(st, st or '')
    if waiting and st not in state.TERMINAL:
        st, label = 'waiting', '順番待ち'
    progress = next((e['text'] for e in reversed(s.get('events') or []) if e.get('kind') in ('progress', 'waiting')), None)
    read_only = state.delegated(s) and s.get('engine') not in ('parallel', 'make')
    task = s.get('task') or ''
    title = s.get('title') or title_of(task)
    if read_only:
        if task.startswith('対象:') and '\n' in task:
            title = title_of(task.partition('\n')[2]) or title
        progress = next((e.get('activity') or e.get('text') for e in reversed(s.get('events') or [])
                         if e.get('kind') in ('progress', 'waiting') or e.get('activity')), progress)
    model = s.get('model') or ''
    return {'id': s['id'], 'title': title, 'read_only': read_only, 'task': s.get('task', ''),
            'model': model, 'model_label': LABELS.get(model, model), 'state': st, 'state_label': label,
            'waiting_for': waiting if st == 'waiting' else None,
            'last_progress': (progress or '')[:300] or None,
            'result_excerpt': (s.get('result') or s.get('error') or '')[:300] or None,
            'report_message_id': s.get('report_message_id') if s.get('delivered_revision') is not None else None,
            'active': s.get('state') not in state.TERMINAL, 'created_at': s.get('created_at'), 'updated_at': s.get('updated_at')}


def room_jobs(user_id, room_id, hours=24, include_quiet=True, include_delegated=False):
    """This room's parallel jobs: all active ones and those of the last `hours`, newest first.
    Quiet jobs (asked from a site) are left out of the room's work list on screen (include_quiet=False)."""
    return rooms_jobs(user_id, [room_id], hours, include_quiet, include_delegated).get(room_id, [])


def rooms_jobs(user_id, room_ids, hours=24, include_quiet=True, include_delegated=False):
    """room_jobs for several rooms, reading the job files once (the dev-lead board asks for 26 rooms at once, 11-21)."""
    from datetime import datetime, timedelta, timezone
    wanted = set(room_ids)
    if not state.ROOT.exists():
        return {}
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    found = {}
    for p in state.ROOT.glob('*.json'):
        s = state.read(p.stem)
        if (s and s.get('user_id') == user_id and s.get('room_id') in wanted
                and (s.get('engine') in ('parallel', 'make') or (include_delegated and state.delegated(s)))
                and not s.get('internal_check') and (include_quiet or not s.get('quiet'))
                and (s['state'] not in state.TERMINAL or (s.get('updated_at') or '') >= since)):
            found.setdefault(s['room_id'], []).append(s)
    out = {}
    for room_id, rows in found.items():
        active = [s for s in rows if s['state'] not in state.TERMINAL]
        done = [s for s in rows if s['state'] in state.TERMINAL]
        out[room_id] = (sorted(active, key=lambda s: s.get('created_at') or '', reverse=True)
                        + sorted(done, key=lambda s: s.get('updated_at') or '', reverse=True))[:20]
    return out


async def start(room_id, user_id, task, model='', title='', quiet=False, receiver=False):
    """Start a parallel job in this room (from chat Dan's tool or the room's work list).
    quiet: asked from a site; the result is not posted in the room's chat (see deliver).
    receiver: the room's receiver of notices while the owner's work runs (room_receiver); its answer is posted as it is."""
    from app.services.command_center import execute
    model = model_key(model) or DEFAULT_MODEL
    out = await execute({'action': 'work', 'engine': 'parallel', 'model': model, 'task': task, 'title': title, 'quiet': quiet,
                         'receiver': receiver}, room_id, user_id)
    if not out.get('accepted'):
        raise ValueError(out.get('error') or '作業を始められませんでした')
    return state.read(out['receipt']['id'])


async def control(room_id, user_id, job_id, operation, text='', model=''):
    """update / cancel / switch_model on a job of this room. A finished job continues on update."""
    from app.services.command_center import _wake_job
    s = state.read(job_id)
    if not s or s.get('user_id') != user_id or s.get('room_id') != room_id or s.get('engine') not in ('parallel', 'make'):
        raise ValueError('この部屋の並行作業が見つかりません')
    if operation == 'switch_model':
        new = model_key(model)
        if not new:
            raise ValueError('モデルを選んでください')
        if s['state'] not in state.TERMINAL:
            state.control(job_id, user_id, s['origin_room_id'], 'cancel')
        return await start(room_id, user_id, s['task'], new, s.get('title') or '')
    if operation == 'update' and s['state'] in ('completed', 'failed'):
        if not str(text).strip():
            raise ValueError('追加の指示が必要です')
        if s['model'] == 'astra' and not s.get('persistent_thread'):
            # GPT-6 started without the room's session: continue in a new job that knows the previous result
            follow = f"{s['task']}\n\n（前回の結果）\n{(s.get('result') or s.get('error') or '')[:4000]}\n\n（追加の指示）\n{text}"
            return await start(room_id, user_id, follow, 'astra', s.get('title') or '')

        def reopen(x):
            x['revision'] += 1
            x['inputs'].append({'revision': x['revision'], 'text': str(text)})
            x.update(state='queued', result=None, error=None, waiting_for=None)
            x.pop('accepted_at', None)
            state.event(x, 'control', '追加の指示で作業を再開します')
        state.change(job_id, reopen)
        await _wake_job(job_id)
        return state.read(job_id)
    if operation in ('update', 'cancel'):
        out = state.control(job_id, user_id, s['origin_room_id'], operation, text)
        if operation == 'cancel':
            _kill(job_id)
            work_locks.release_owner('job:' + job_id)
        return out
    raise ValueError('未対応の操作です')


_PROMPTS = {
    'JOB_RULES': lambda: '\n' + prompt_store.text('work/parallel-job-rules') + '\n',
}


def __getattr__(name):
    """The sentences moved to prompts/ (2026-11-17), read when used so a change on the /prompts screen works at once."""
    if name in _PROMPTS: return _PROMPTS[name]()
    raise AttributeError(name)
