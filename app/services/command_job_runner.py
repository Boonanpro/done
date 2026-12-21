"""Independent, steerable Astra CLI jobs; no paid intermediary completion model."""
import asyncio
import json
import os
import sys
from pathlib import Path
import re
import time

from app.services import command_job_state as state
from app.services import prompt_store
from app.services.editor_codex import CodexTurn
from app.agent.model_catalog import current as _current_model

def _dan_ws():
    from app.paths import DAN_WORKSPACE
    return DAN_WORKSPACE.as_posix()


_tasks = {}
_slots = asyncio.Semaphore(4)

def mark_status(job_id, status):
    saved = state.read(job_id)
    if saved and saved.get('queue_owner') in ('core', 'process'):
        if saved['state']=='completed':
            state.change(job_id,lambda s:s.update(delivery_pending=status=='pending'))
        return  # Job state is authoritative; no notification worker owns it.
    from app.services.followups import mark_status as legacy_status
    legacy_status(job_id,status)

def _from_call(job_id):
    try: return bool((state.read(job_id) or {}).get('from_call'))
    except (ValueError, OSError): return False


async def relay_request(chat, row, spec, job_id):
    """The copy of the request in the room the work runs in. Asked from another room (the command room), the work's room
    shows what was asked. Asked in this same room (a call in a project chat), the owner's own words are already there:
    the copy only showed 「あなたの依頼・Done経由」 and the job's internal rules (2026-09-27). Rules for the job model never
    reach the room either way. Asked in a call, nothing is copied: the copy was the call's whole transcript under
    「【作業の依頼】」 in whatever room he looked at, and he did not want it in the chat (2026-11-28). The job reads the task
    itself and its result is reported as usual."""
    if spec.get('origin_room_id') == row['room_id'] or spec.get('from_call') or _from_call(job_id):
        return None
    from app.services.voice_parts import VOICE_TASK
    from app.services.command_center import report_id
    text = spec['task'].replace(VOICE_TASK, '').split('\n参考の直前会話（')[0].removeprefix('今回のユーザー発言（原文）:\n').removeprefix('作業への引継ぎ:\n')
    return await chat.send_message(row['room_id'], row['user_id'], prompt_store.text('work/relay-header') + '\n' + text.strip(),
                                   sender_type='system', message_id=report_id(job_id + ':request'))

async def recover():
    """A restarted owner must not silently resume an uncertain transaction."""
    from app.services.run_service import RunService
    if not state.ROOT.exists(): return
    for path in state.ROOT.glob('*.json'):
        s = state.read(path.stem)
        if not s or s['state'] in state.TERMINAL: continue
        from app.services.job_process import alive
        if alive(s): continue
        if s.get('engine') in ('parallel', 'make') and s['state'] != 'queued':
            # Its CLI died with the Core; what it already did is not repeated. A new instruction continues it.
            from app.services import work_locks
            state.publish(s['id'], 'error', 'ダンの再起動で作業が中断しました。続けるには指示を足してください。',
                          state='failed', error='ダンの再起動で中断しました', current_tool=None, waiting_for=None)
            work_locks.release_owner('job:' + s['id'])
            continue
        if s.get('run_id'):
            state.publish(s['id'],'error','実行接続が切れたため停止しました。実行済み操作の確認が必要です。',state='failed',error='Core restarted')
            await RunService().update_run(s['run_id'],state='failed')
            await asyncio.to_thread(mark_status,s['id'],'failed')
        elif s.get('queue_owner') in ('core', 'process') and s['state']=='queued':
            dispatch({'id':s['id'],'user_id':s['user_id'],'room_id':s['room_id'],
                'spec':{key:s[key] for key in ('origin_room_id','origin_project_id','task')}})


async def dispatch_pending():
    """Core-only recovery of unstarted jobs and idempotent result delivery."""
    if not state.ROOT.exists(): return
    for path in state.ROOT.glob('*.json'):
        s=state.read(path.stem)
        if not s or s.get('queue_owner') not in ('core', 'process'): continue
        if ((s['state']=='queued' and not s.get('run_id')) or
            (s['state']=='completed' and s.get('delivery_pending'))):
            dispatch({'id':s['id'],'user_id':s['user_id'],'room_id':s['room_id'],
                'spec':{key:s[key] for key in ('origin_room_id','origin_project_id','task')}})

def dispatch(row):
    job_id = row['id']
    from app.services.restart_signal import draining
    saved = state.read(job_id)
    if saved and saved.get('queue_owner') == 'core' and draining():
        # Already durable: dispatch_pending will pick it up after the hold.
        # Existing tasks keep running; never cancel work to make room.
        return _tasks.get(job_id)
    if job_id not in _tasks or _tasks[job_id].done():
        from app.services.job_process import launch
        _tasks[job_id] = asyncio.create_task(launch(row))
    return _tasks[job_id]

async def run(row):
    from app.services.chat_service import ChatService
    from app.services.project_service import ProjectService
    from app.services.run_service import RunService
    from app.services.command_center import CONFIRMATION_RULE, report_id, execute
    from app.agent.cli_runner import _build_system_prompt
    job_id, spec = row['id'], row['spec']
    chat, projects, runs = ChatService(), ProjectService(), RunService()
    s = state.create(job_id, user_id=row['user_id'], room_id=row['room_id'],
        origin_room_id=spec['origin_room_id'], origin_project_id=spec['origin_project_id'],
        task=spec['task'], report_message_id=report_id(job_id))
    parallel = s.get('engine') in ('parallel', 'make')
    if s.get('engine') == 'make' and not s.get('voice_noted'):
        # Heavy making asked by voice: it gets its voice note, then runs as a parallel job.
        from app.services import make_job_runner
        s = await make_job_runner.note_request(row)
    if parallel and s.get('model') != 'astra':
        # Opus / Fable: a Claude Code session branched off the room's conversation (parallel_job_runner).
        from app.services import parallel_job_runner
        return await parallel_job_runner.run(row)
    if s.get('engine') == 'api' and not s.get('run_id'):
        # The API job (Responses API in a small worker) shares everything here except the model loop.
        from app.services import api_job_runner
        return await api_job_runner.run(row)
    # Restart recovery never replays a potentially committed transaction.
    if s.get('run_id'):
        if s['state'] == 'completed' and s.get('result'):
            try:
                if not s.get('internal_check'):
                    await execute({'action':'report','project_id':spec['origin_project_id'],'task':s['result'][:2800]},
                        row['room_id'],row['user_id'],report_message_id=report_id(job_id))
                await asyncio.to_thread(mark_status,job_id,'done')
            except Exception:
                await asyncio.to_thread(mark_status,job_id,'pending')
            return
        if s['state'] not in state.TERMINAL:
            state.publish(job_id, 'error', '実行接続が終了しました。実行済みの操作は再実行せず、状態確認が必要です。',
                          state='failed', error='実行接続が終了しました')
            await runs.update_run(s['run_id'], state='failed')
        await asyncio.to_thread(mark_status, job_id, 'done' if s['state']=='completed' else 'failed')
        return
    owner = None
    monitor = None
    receiving = None
    run_row = None
    lock_owner = 'job:' + job_id
    try:
        async with _slots:
            if state.read(job_id)['state'] in state.TERMINAL:
                return
            state.publish(job_id,'progress','実行先を確認しています')
            project = await projects.get_project_by_room_id(row['room_id'])
            if not project:raise RuntimeError('実行先のプロジェクトが見つかりません')
            message = await relay_request(chat, row, spec, job_id)
            if not parallel:
                # A parallel job is listed in the room's work list, not as the room's own live turn.
                run_row = await runs.create_run(project['id'], row['room_id'], origin_message_id=message['id'] if message else None,
                    metadata={'started_by':'command_center', 'watch_id':job_id, 'engine':'steerable_cli',
                              'origin_room_id':spec['origin_room_id']})
            initial_state = state.read(job_id)['state']
            state.publish(job_id, 'progress', '依頼内容を確認しています', **({'run_id':run_row['id']} if run_row else {}),
                          state='running' if initial_state=='queued' else initial_state)
            # answer_shapes stays off for every job here (parallel or not): a job writes prose. Its text does reach the
            # chat screen: the intermediate messages are saved as the room's 'reasoning' events (the live work view; also
            # the job feed), and the final result is reported (`execute report` below) as an ordinary AI message of the
            # target room (with a「…からの報告」heading and a link when it is another room; spoken instead of written
            # only when that report goes to the same room while the owner is on a call there). The screen could draw parts
            # in those. They stay prose by choice, for two reasons: the job has already ended when its report arrives, so
            # an answer to a Choice/Input could not reach the job that asked (it would start a new chat turn instead); and
            # the report is cut at 2800 characters, which can cut a part block in the middle.
            # tests/test_chat_shapes_prompt.py pins this (test_job_runners_stay_prose_only).
            async def build_instructions():
                text = await asyncio.to_thread(_build_system_prompt, project.get('title',''),
                    project.get('description') or '', project.get('status') or 'in_progress',
                    latest_user_message=spec['task'], room_id=row['room_id'], user_id=row['user_id'], include_room_role=False,
                    answer_shapes=False)
                from app.agent.backend_parity import parity_static
                static = await asyncio.to_thread(parity_static, 'codex')
                if static:
                    text += '\n\n---\n\n' + static
                if parallel:
                    from app.services.parallel_job_runner import JOB_RULES
                    text += '\n' + JOB_RULES + (s.get('origin_note') or '') + \
                        '\n共有のファイル（自分の作業フォルダ以外）を書き換える時は dan_job の write_file / edit_file を使う。ほかの作業との順番待ちがそこで自動で行われる。'
                text += '\n' + CONFIRMATION_RULE + '\n' + prompt_store.text('work/codex-job-rules') + '\n'
                from app.paths import localize as _localize
                return _localize(text)
            # Built while Codex starts (2026-12-16): a call's job waited 9 s for its first words, and 5 s of it were these
            # steps one after another (instructions 0.9 s, Codex 0.9 s, the login check 1.6 s, the room's record 2.0 s).
            instructions = asyncio.ensure_future(build_instructions())
            # Only the job-scoped Dan MCP is enabled; inherited connectors cannot
            # bypass the job's confirmation and pause boundary.
            config_path = Path(os.environ.get('CODEX_HOME', str(Path.home()/'.codex'))) / 'config.toml'
            names = re.findall(r'^\[mcp_servers\.([^\].]+)\]', config_path.read_text(encoding='utf-8'), re.M) if config_path.exists() else []
            mcp = {n.strip('"'): {'enabled':False} for n in names}
            mcp['dan_job'] = {'command':sys.executable, 'args':[str(Path(__file__).resolve().parents[2]/'app/mcp_server.py')],
                'tool_timeout_sec':3600, 'default_tools_approval_mode':'approve',
                'env_vars': ['SUPABASE_URL', 'SUPABASE_KEY', 'SUPABASE_SERVICE_ROLE_KEY', 'ENCRYPTION_KEY',
                             'DAN_DRAFT_HISTORY_DIR', 'DAN_PROMPTS_DIR'],
                'env': {'DAN_USER_ID':row['user_id'], 'DAN_SESSION_ID':row['room_id'],
                    'DAN_BROWSER_ROOM':state.browser_room(job_id), 'DAN_COMMAND_JOB_ID':job_id,
                    'DAN_COMMAND_JOB_ROOT':str(state.ROOT),
                    'DAN_BROWSER_HEADLESS':'1', 'DAN_BROWSER_OBSERVATION':'dom', 'DAN_CORE_PORT':'9000',
                    'DAN_WORK_DIR':f'{_dan_ws()}/jobs/{job_id[:8]}', **({'DAN_PARALLEL_JOB':'1'} if parallel else {})}}
            try:
                owner = take_warm(row['room_id']) if parallel else None
                owner = owner or CodexTurn()
            except BaseException:
                instructions.cancel()
                raise
            owner.receive_timeout = 3600
            sent = 0
            if parallel:
                await _start_parallel_codex(owner, job_id, row, project, instructions, mcp)
                sent = state.read(job_id)['applied_revision']
            else:
                recent = await chat.get_messages(row['room_id'],row['user_id'],limit=8)
                history = [{'role':'user','content':'部屋の記録（過去の発言）: '+str(m.get('content',''))[:6000]}
                    for m in sorted(recent,key=lambda m:m.get('created_at') or '') if not message or m.get('id')!=message['id']]
                await owner.start([*history,{'role':'user','content':await asyncio.to_thread(_with_memory,spec['task'])}], [{'type':'web_search'}], await instructions,
                    'gpt-6-astra', sandbox='danger-full-access',   # the same reach as chat Dan; the owner's decision 2026-09-22
                    config_overrides={'mcp_servers':mcp})
                state.change(job_id, lambda s:s.update(thread_id=owner.thread_id))
            trace_call = parallel and s.get('from_call')
            pending = {}
            turn_active = True
            async def controls():
                nonlocal sent
                heartbeat = 0
                while True:
                    await asyncio.sleep(.15)
                    s = state.read(job_id)
                    if s['state'] == 'cancelled':
                        owner.send({'id':900000, 'method':'turn/interrupt', 'params':{'threadId':owner.thread_id,'turnId':owner.turn_id}})
                        owner.close(); return
                    if not turn_active:
                        continue
                    for item in s['inputs']:
                        if item['revision'] > sent:
                            owner.serial += 1
                            pending[owner.serial] = item['revision']
                            owner.send({'id':owner.serial, 'method':'turn/steer', 'params':{
                                'threadId':owner.thread_id, 'expectedTurnId':owner.turn_id,
                                'input':[{'type':'text','text':item['text']}]}})
                            sent = item['revision']
                    if run_row and time.monotonic() - heartbeat > 10:
                        await runs.update_run(run_row['id'], state=s['state'] if s['state'] in {'paused','awaiting_confirmation'} else 'running',only_if_active=True)
                        heartbeat = time.monotonic()
            monitor = asyncio.create_task(controls())
            result = ''
            while True:
                event = await owner.receive()
                method, params = event.get('method'), event.get('params',{})
                if trace_call and method in ('item/started','item/completed'):
                    from app.services.job_operations import codex_item
                    codex_item(job_id, owner.turn_id, method, params.get('item') or {})
                if method and 'id' in event:
                    state.publish(job_id,'diagnostic','実行接続からの要求: '+method)
                if method is None and event.get('id') in pending:
                    revision = pending.pop(event['id'])
                    if event.get('error'):
                        state.publish(job_id, 'error', '追加指示を反映できなかったため停止しています', state='paused')
                    else:
                        def applied(s):
                            s['applied_revision'] = max(s['applied_revision'], revision)
                            state.event(s, 'applied', '追加指示を実行担当が受け取りました')
                        state.change(job_id, applied)
                elif method == 'item/completed' and params.get('item',{}).get('type') == 'agentMessage':
                    result = params['item']['text']
                    if params['item'].get('phase') != 'final_answer':
                        state.publish(job_id, 'progress', result)
                    if run_row:
                        await projects.save_execution_event(project['id'], row['room_id'], 'reasoning',
                            content=result, run_id=run_row['id'])
                elif parallel and method == 'item/started' and params.get('item',{}).get('type') == 'fileChange':
                    _note_file_changes(job_id, owner, params['item'])
                elif method == 'turn/completed':
                    turn_active = False
                    s = state.read(job_id)
                    if s['state'] == 'cancelled': break
                    if params['turn']['status'] != 'completed': raise RuntimeError(str(params['turn'].get('error') or params['turn']['status']))
                    if s['state'] in {'awaiting_confirmation','paused'} or s.get('approved') or s['revision'] > s['applied_revision']:
                        if run_row and s['state'] in {'awaiting_confirmation','paused'}:
                            await runs.update_run(run_row['id'],state=s['state'],only_if_active=True)
                        while s['state'] in {'awaiting_confirmation','paused'}:
                            await asyncio.sleep(.15)
                            s=state.read(job_id)
                        if s['state']=='cancelled': break
                        if s['state'] in state.TERMINAL: return
                        continuation={'state':s['state'],'confirmation':s.get('confirmation'),
                            'approved':bool(s.get('approved')),'new_inputs':[i for i in s['inputs'] if i['revision']>s['applied_revision']]}
                        resumed=await owner.rpc('turn/start',{'threadId':owner.thread_id,'input':[{'type':'text','text':
                            _with_memory('本人の返事を受け付けた現在の作業状態です。確定操作はまだ実行していません。画面を読み取り、承認済みの具体的な操作だけを再開してください。条件変更があれば以前の承認は無効です。\n'+json.dumps(continuation,ensure_ascii=False))}]})
                        owner.turn_id=resumed['turn']['id']
                        revision=s['revision']
                        sent=max(sent,revision)
                        state.change(job_id,lambda current:current.update(applied_revision=max(current['applied_revision'],revision)))
                        if run_row:
                            await runs.update_run(run_row['id'],state='running',only_if_active=True)
                        result=''
                        turn_active=True
                        continue
                    if not result: raise RuntimeError('作業結果が空でした')
                    state.publish(job_id, 'result', result[:3000] if parallel else result, result=result, state='completed',
                                  **({'current_tool':None,'waiting_for':None} if parallel else {}))
                    if parallel:
                        from app.services.parallel_job_runner import deliver
                        await deliver(job_id, result)
                        await asyncio.to_thread(mark_status, job_id, 'done')
                        return
                    await runs.update_run(run_row['id'], state='completed')
                    if not s.get('internal_check'):
                        await execute({'action':'report','project_id':spec['origin_project_id'],'task':result[:2800]},
                            row['room_id'], row['user_id'], report_message_id=report_id(job_id))
                    await asyncio.to_thread(mark_status, job_id, 'done')
                    return
                elif method == 'process/closed':
                    if state.read(job_id)['state'] == 'cancelled': break
                    raise RuntimeError('実行接続が終了しました')
                elif method and 'id' in event:
                    owner.send({'id':event['id'],'error':{'code':-32601,'message':'Use the job-scoped Dan tools.'}})
            if run_row:
                await runs.update_run(run_row['id'], state='superseded')
            await asyncio.to_thread(mark_status, job_id, 'cancelled')
    except Exception as exc:
        saved = state.read(job_id)
        if saved and saved['state'] == 'completed':
            state.publish(job_id,'error','作業結果は保存済みです。部屋への配達を再試行します。')
            await asyncio.to_thread(mark_status,job_id,'pending')
            return
        text = '作業を停止しました: ' + str(exc)[:600]
        s = state.publish(job_id, 'error', text, state='failed', error=text)
        if s.get('run_id'): await runs.update_run(s['run_id'], state='failed')
        if parallel:
            from app.services.parallel_job_runner import deliver
            try:
                await deliver(job_id, text)
            except Exception:
                pass
        await asyncio.to_thread(mark_status, job_id, 'failed')
    finally:
        if monitor:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        if owner: owner.close()
        from app.services import work_locks   # what this job took (a file, the screen, the phone) is free again
        work_locks.release_owner(lock_owner)


def _note_file_changes(job_id, owner, item):
    """GPT-6's own file edits cannot be held before they happen (only Dan's write_file/edit_file can). When one touches
    a file another piece of work holds, tell the job at once to undo that change and come back to it later."""
    from app.services import work_locks
    import os
    work_dir = f'{_dan_ws()}/jobs/{job_id[:8]}'
    title = (state.read(job_id) or {}).get('title') or ''
    for change in item.get('changes') or []:
        key = work_locks.file_key(change.get('path'), work_dir)
        other = work_locks.try_acquire(key, 'job:' + job_id, title) if key else None
        if other:
            state.publish(job_id, 'waiting', work_locks.waiting_text(other))
            owner.steer(f"{os.path.basename(change.get('path',''))} は{work_locks.waiting_text(other)}で、ほかの作業が使っています。"
                        'いまの変更は元に戻し、この部分はあとで（相手が終わってから）やり直してください。ほかの部分は先に進めてかまいません。')


async def _codex_ready(owner):
    await owner.rpc('initialize', {'clientInfo': {'name': 'dan_parallel_job', 'version': '1.0'}, 'capabilities': {'experimentalApi': True}})
    owner.send({'method': 'initialized'})
    account = await owner.rpc('account/read', {})
    if (account.get('account') or {}).get('type') not in ('chatgpt', 'chatgptAuthTokens'):
        raise RuntimeError('CodexをChatGPT契約でログインしてください。APIキー課金では実行しません。')
    owner.logged_in = True


# A spare runner's Codex, started and logged in before the call's next request (job_process.spare, 2026-12-17).
_warm = None
RESEED_FRESH_S = 20.0   # the room's record read longer ago than this is read again when the job starts


async def warm(room_id):
    """Start Codex, check the login and read the room's record now, for the call's next request in this room. On the
    owner's word (12/17 「1.5秒だとしても縮むなら入れるのはあり」): measured with the real Codex, a request then waits
    about 1.5 s less for its first words (Codex and its login 2.35 s, the room's record 1.7 s)."""
    global _warm
    from app.agent.cli_runner import _build_reseed_context
    from app.services.parallel_job_runner import room_model
    from app.services.project_service import ProjectService
    owner = CodexTurn()
    try:
        await _codex_ready(owner)
    except BaseException:
        owner.close()
        raise
    owner.reseed, owner.reseed_at = None, 0.0
    _warm = {'room': room_id, 'owner': owner}
    if room_model(room_id) == 'astra':
        return   # the job forks the room's own thread: no record is read
    project = await ProjectService().get_project_by_room_id(room_id) or {}
    while _warm and _warm['owner'] is owner:   # kept fresh while waiting (the call goes on and the room's record grows)
        try:
            text = await asyncio.to_thread(_build_reseed_context, room_id, project_id=project.get('id'), max_chars=12000)
            owner.reseed, owner.reseed_at = text, time.monotonic()
        except Exception:
            owner.reseed = None
        await asyncio.sleep(RESEED_FRESH_S / 2)


def ready(room_id):
    """Whether this spare runner's Codex is logged in for the room (and its record read when one is needed)."""
    w = _warm
    if not w or w['room'] != room_id:
        return False
    from app.services.parallel_job_runner import room_model
    return room_model(room_id) == 'astra' or getattr(w['owner'], 'reseed', None) is not None


def take_warm(room_id):
    """The spare's Codex for a job of its room (its record if read recently), or None."""
    global _warm
    w, _warm = _warm, None
    if not w:
        return None
    owner = w['owner']
    if w['room'] != room_id or owner.closed or owner.process.poll() is not None:
        owner.close()
        return None
    text = owner.reseed if time.monotonic() - getattr(owner, 'reseed_at', 0) < RESEED_FRESH_S else None
    fut = asyncio.get_running_loop().create_future()
    fut.set_result(text)
    owner.reseed = fut if text is not None else None
    return owner


def _with_memory(text):
    # As in codex_runner, keep the live index in turn input, even on fork/resume.
    from app.agent.backend_parity import parity_dynamic
    index = parity_dynamic('codex')
    return f'{index}\n\n---\n\n{text}' if index else text


async def _start_parallel_codex(owner, job_id, row, project, instructions, mcp):
    """GPT-6 parallel job: continue the room's own Codex thread as a fork when the room is on GPT-6 (it knows everything
    the room knows), continue the job's own thread when a finished job gets new words, otherwise start from the room's
    record rebuilt from the database. `instructions` may be a future still being built: Codex starts, checks the login
    and the room's record is read meanwhile."""
    import logging
    from app.agent.cli_runner import _load_session, _build_reseed_context
    from app.agent.codex_runner import thread_id_from_session
    from app.services.parallel_job_runner import MODELS, room_model
    log = logging.getLogger(__name__)
    s = state.read(job_id)
    # The room's record is needed only when no thread of the job or of the room is continued; known before Codex answers.
    reseed = None
    if not (s.get('thread_id') and s.get('persistent_thread')) and room_model(row['room_id']) != 'astra':
        ready = getattr(owner, 'reseed', None)   # read by a spare runner while the call went on (warm)
        reseed = ready if ready is not None else \
            asyncio.ensure_future(asyncio.to_thread(_build_reseed_context, row['room_id'], project_id=project.get('id'), max_chars=12000))
    try:
        if not getattr(owner, 'logged_in', False):
            await _codex_ready(owner)
        if isinstance(instructions, asyncio.Future):
            instructions = await instructions
    except BaseException:
        for pending in (reseed, instructions):
            if isinstance(pending, asyncio.Future):
                pending.cancel()
        raise
    common = {'model': _current_model(MODELS['astra']), 'cwd': str(Path(__file__).resolve().parents[2]), 'approvalPolicy': 'never',
              'sandbox': 'danger-full-access', 'developerInstructions': instructions,
              'config': {'model_reasoning_effort': 'high', 'web_search': 'live', 'mcp_servers': mcp}}
    fresh = [i['text'] for i in s['inputs'] if i['revision'] > s['applied_revision']]
    thread, text = None, s['task']
    if s.get('thread_id') and s.get('persistent_thread'):
        try:
            thread = (await owner.rpc('thread/resume', {'threadId': s['thread_id'], **common}))['thread']['id']
            text = '\n'.join(fresh) or s['task']
        except Exception as exc:
            log.warning('parallel job %s: resume failed: %s', job_id[:8], exc)
    # The first turn can start after additional voice instructions have arrived.
    # On a new thread those inputs must accompany the task before marking them applied.
    if not thread and fresh:
        text += '\n' + '\n'.join(fresh)
    if not thread and room_model(row['room_id']) == 'astra':
        room_thread = thread_id_from_session(_load_session(row['room_id']))
        if room_thread:
            try:
                thread = (await owner.rpc('thread/fork', {'threadId': room_thread, 'ephemeral': False, **common}))['thread']['id']
                text = '（ここから並行作業）\n' + text
            except Exception as exc:
                log.warning('parallel job %s: fork failed: %s', job_id[:8], exc)
    persistent = bool(thread)
    if not thread:
        context = await reseed if reseed is not None else \
            await asyncio.to_thread(_build_reseed_context, row['room_id'], project_id=project.get('id'), max_chars=12000)
        thread = (await owner.rpc('thread/start', {**common, 'ephemeral': True}))['thread']['id']
        if context:
            text = f"{context}\n\n（ここから並行作業）\n{text}"
    owner.thread_id = thread
    text = await asyncio.to_thread(_with_memory, text)
    owner.turn_id = (await owner.rpc('turn/start', {'threadId': thread, 'input': [{'type': 'text', 'text': text}]}))['turn']['id']
    revision = s['revision']
    state.change(job_id, lambda x: x.update(thread_id=thread, persistent_thread=persistent,
                                            applied_revision=max(x['applied_revision'], revision)))
