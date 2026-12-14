"""Shared cross-project capabilities for text Dan and the voice command center."""
from __future__ import annotations

import asyncio
import time
from typing import Any
from uuid import uuid4, uuid5, NAMESPACE_URL

from app.services.chat_service import ChatService
from app.services.project_service import ProjectService
import logging
from app.services import prompt_store

logger = logging.getLogger(__name__)


async def _wake_job(job_id):
    """Retry only the idempotent durable-queue claim, never the job's actions."""
    import httpx
    from app.services.browser_lifecycle import _token_path
    from app.core.generations import target
    port = target('core')
    async with httpx.AsyncClient(timeout=5,trust_env=False) as client:
        for delay in (0,.3,1,2):
            if delay:await asyncio.sleep(delay)
            try:
                response=await client.post(f'http://127.0.0.1:{port}/internal/command-jobs/wake',
                    json={'job_id':job_id},headers={'x-dan-browser-token':_token_path().read_text().strip()})
                response.raise_for_status()
                if not response.json().get('accepted'):
                    raise RuntimeError('作業担当が依頼を受け付けられませんでした')
                return
            except (OSError,httpx.HTTPError) as exc:
                logger.warning('command_job_wake_retry job=%s cause=%s',job_id,type(exc).__name__)
    raise RuntimeError('作業担当への接続を確認できませんでした')


# CONFIRMATION_RULE: the text is ~/.dan/workspace/prompts/work/confirmation-rule.md (seed app/prompts/seed/), read at each use (prompt_store).

INSTRUCTIONS = """ここはDone。音声とテキストで共用する全体の窓口として、各プロジェクトの確認、相談、雑用を扱う。
継続的なプロジェクトに育った話は、専用の部屋で進めることを提案し、合意したら背景を引き継ぐ。
command_centerで各部屋の履歴を自分で読み、話の内容から部屋を探せる。overviewは最近使った部屋の会話、searchは古い部屋も含む会話検索、readは詳しい履歴とエディタ状態。
各部屋の実作業はdelegateでその部屋のダンへ依頼でき、結果はここに届く。この部屋の雑用や深い作業も自分で実行できる。"""

TOOL = {
    "name": "command_center",
    "description": "各プロジェクトを横断して調べる・操作する。overview=最近30日以内にユーザーが発言した部屋と実行中の部屋の直近4件、list=一覧、search=話の内容で履歴を検索（古い部屋も対象）、status=process monitor, read=履歴とエディタ状態、delegate=その部屋で実作業、report=別室へ報告。読むだけなら他の部屋に投稿も起動もしない。delegateは受付を返し、完了報告は後で届く。",
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["overview", "list", "search", "read", "status", "stop_run", "requests", "delegate", "report"]},
            "run_id": {"type": "string", "description": "statusで確認した対象のrun.id。stop_runに必須。"},
            "query": {"type": "string", "description": "一覧の絞り込み、会話の検索語、またはstatusで確認する部屋名。"},
            "keywords": {"type": "array", "items": {"type": "string"}, "maxItems": 6, "description": "search用。説明された話の内容から検索語や言い換えを選ぶ。部屋名は不要。一致した会話を読んで対象を判断できる。"},
            "days": {"type": "integer", "minimum": 1, "maximum": 3650, "description": "overviewの対象期間。既定30日。"},
            "offset": {"type": "integer", "minimum": 0, "description": "overview/searchの続き。next_offsetを指定。"},
            "project_id": {"type": "string", "description": "search/list/overviewの対象プロジェクトのid（room_idではない）。read/status/delegate/reportに必要。searchではそのプロジェクト内だけを検索する任意の絞り込み。"},
            "task": {"type": "string", "description": "delegateは本人の依頼・決めた条件・必要な参照先を渡す。動画制作では編集手順や案件のテイストを書き写さない。reportは報告本文。"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            "before": {"type": "string", "description": "readの続き。返されたnext_beforeを指定する。"},
        },
        "required": ["action"],
    },
}


def summary(project: dict) -> dict:
    return {k: project.get(k) for k in (
        "id", "title", "room_id", "status", "summary", "updated_at", "has_active_run",
    )}


_hub_rooms: dict[str, tuple[float, set[str]]] = {}


def room_instructions(room_id: str, user_id: str) -> str:
    """Hub-only role; ordinary project prompts retain their existing capabilities."""
    if not room_id or not user_id:
        return ''
    cached = _hub_rooms.get(user_id)
    if not cached or time.monotonic() - cached[0] > 60:
        # Rooms that stand in for Done (ダン開発室「会話の流れ」の試しの部屋, metadata.acts_as): the same role, so a trial call
        # and chat there behave as they do in Done (the call screen's editor and map need it). They stay hidden from the list.
        rows = ProjectService().supabase.table('projects').select('room_id').eq('user_id', user_id).or_(
            'metadata->>role.eq.command_center,metadata->>acts_as.eq.command_center').execute().data or []
        cached = (time.monotonic(), {row['room_id'] for row in rows})
        _hub_rooms[user_id] = cached
    return INSTRUCTIONS if room_id in cached[1] else ''


def report_id(watch_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, 'dan-command-center:' + watch_id))


async def _approves(user_id, room_id, job_id, spoken):
    """Is the owner's reply an approval of the presented confirmation? A fixed choice for Jev, which reads the proposal
    and the reply together (the word lists it replaces blocked 「問題ない、買って」 on 「ない」). Unavailable: not approved."""
    if not spoken: return False
    from app.services.command_job_state import owned
    from app.services.jev_decisions import Decisions
    proposal = ((owned(job_id, user_id, room_id).get('confirmation') or {}).get('summary') or '')[:1500]
    async with Decisions(user_id, timeout=2, max_calls=1) as judge:
        decision = await judge.choose({'presented': proposal, 'reply': spoken[:500]}, {'reply': {'type': 'choice', 'criteria': {
            'approve': '提示した内容をそのまま確定してよいという返事。',
            'change_or_question': '条件の変更・質問・保留・中止・別の案。',
            'unclear': 'どちらとも取れない。'}, 'instructions': '本人の返事が、提示した確定内容への承認かを選ぶ。'}})
    answer = (decision.get('answers') or {}).get('reply') or {}
    return bool(decision.get('available')) and answer.get('choice') == 'approve' and (answer.get('probabilities') or {}).get('approve', 0) >= .85


async def execute(params: dict[str, Any], room_id: str, user_id: str, *, report_message_id: str | None = None, voice_handoff: bool = False, internal_check: bool = False, draft_context: dict | None = None) -> dict:
    """Never accept user identity from model arguments; validate both room ends."""
    if not user_id or not room_id:
        raise ValueError("利用者と会話の部屋が必要です")
    chat, projects = ChatService(), ProjectService()
    if not await chat.get_room(room_id, user_id):
        raise ValueError("この部屋へのアクセス権がありません")
    action = params.get("action")
    if action == 'requests':
        from app.services.command_job_state import list_owned, public
        live_jobs = [public(s) for s in await asyncio.to_thread(list_owned,user_id,room_id)]
        from app.services.followups import decode_watch_row
        from app.services.command_handoff import lineage
        rows = await asyncio.to_thread(lambda: chat.supabase.table('pending_followups').select('*')
            .eq('user_id', user_id).order('created_at', desc=True).limit(200).execute())
        jobs = []
        for raw in rows.data or []:
            row = decode_watch_row(raw)
            spec = row['spec']
            if spec.get('engine') == 'steerable_cli':
                continue
            if not spec.get('command_center') or spec.get('origin_room_id') != room_id:
                continue
            if not await chat.get_room(row['room_id'], user_id):
                continue
            runs = await lineage(spec['run_id']) if spec.get('run_id') else []
            recent = max(runs, key=lambda r: r['created_at']) if runs else None
            activity = await projects.get_execution_events(recent['project_id'], run_id=recent['id'], limit=8) if recent else []
            jobs.append({'id': row['id'], 'task': row['plain_note'], 'status': row['status'],
                'room_id': row['room_id'], 'runs': runs, 'activity': activity, 'report': spec.get('report'),
                'outcome': spec.get('outcome'),
                'report_message_id': report_id(row['id'])})
            if len(jobs) >= 10:
                break
        return {'requests': jobs, 'live_jobs': live_jobs}
    if action == 'jobs':
        from app.services.command_job_state import list_owned, public
        from app.services.voice_parts import status_line
        owned_jobs = await asyncio.to_thread(list_owned,user_id,room_id)
        return {'jobs':[public(s) for s in owned_jobs], 'line': status_line(owned_jobs)}
    if action == 'control_job':
        from app.services.command_job_state import control, public
        operation = str(params.get('operation') or '')
        if operation == 'confirm':
            spoken = str(params.get('approval_text') or '').strip()
            if not await _approves(user_id, room_id, str(params.get('job_id') or ''), spoken):
                raise ValueError('提示した内容への本人の明確な承認を確認できませんでした。確定操作は行っていません。')
            recent = await chat.get_messages(room_id,user_id,limit=8)
            humans = sorted((m for m in recent if m.get('sender_type') in {'human','user'}),key=lambda m:m.get('created_at') or '',reverse=True)
            if not humans or spoken not in humans[0].get('content',''):
                raise ValueError('本人の最新の返事を確認できません。会話の記録を待って再度確認してください。')
            from datetime import datetime
            from app.services.command_job_state import owned
            proposal = (owned(str(params.get('job_id') or ''),user_id,room_id).get('confirmation') or {})
            if (not proposal.get('created_at') or not humans[0].get('created_at') or
                datetime.fromisoformat(humans[0]['created_at'].replace('Z','+00:00')) <=
                datetime.fromisoformat(proposal['created_at'])):
                raise ValueError('今回の確認内容を提示した後の返事が必要です。以前の返事では確定しません。')
        result = await asyncio.to_thread(control, str(params.get('job_id') or ''),user_id,room_id,
            operation,str(params.get('task') or ''),params.get('confirmation_id'))
        return {'job':public(result)}
    if action == "overview":
        from app.services.command_center_overview import recent_conversations
        return await recent_conversations(user_id, days=min(3650, max(1, int(params.get('days') or 30))),
            limit=min(50, max(1, int(params.get('limit') or 20))), offset=max(0, int(params.get('offset') or 0)))
    if action == "search":
        from app.services.command_center_overview import search_conversations
        terms = params.get('keywords') or str(params.get('query') or '').split()
        if not isinstance(terms, list) or not all(isinstance(t, str) and len(t) <= 120 for t in terms):
            raise ValueError('検索語は120文字以内の文字列で指定してください')
        return await search_conversations(user_id, terms, limit=min(50, max(1, int(params.get('limit') or 10))),
            offset=max(0, int(params.get('offset') or 0)), project_id=params.get('project_id'))
    if action == "list":
        rows = await projects.list_projects(user_id)
        query = str(params.get("query") or "").strip().casefold()
        rows = [p for p in rows if not query or query in " ".join(
            str(p.get(k) or "") for k in ("title", "description", "summary")
        ).casefold()]
        return {"projects": [summary(p) for p in rows], "count": len(rows)}
    if action not in ("read", "status", "stop_run", "delegate", "report", "work"):
        raise ValueError("未対応の操作です")
    if action == "status" and not params.get("project_id"):
        candidates = await projects.find_status_projects(user_id, str(params.get("query") or ""))
        if len(candidates) != 1:
            return {"projects": [summary(p) for p in candidates[:10]], "count": len(candidates),
                    "resolved": False,
                    "note": "部屋を一つに特定できません。候補を確認してください。作業が停止したという意味ではありません。"}
        params = {**params, "project_id": candidates[0]["id"]}
    # A call's work goes to the room on the owner's screen when he asked (voice_router.work_room), reporting to the call's
    # room (origin). Only the call's own handoff names another room; a public tool's arguments cannot.
    work_room = str(params.get('target_room_id') or '') if voice_handoff else ''
    target = (await projects.get_project_by_room_id(work_room or room_id) if action == 'work'
              else await projects.get_project(str(params.get("project_id") or ""), user_id))
    if not target or not target.get("room_id"):
        raise ValueError("対象プロジェクトが見つからないか、アクセス権がありません")
    target_room = target["room_id"]
    if not await chat.get_room(target_room, user_id):
        raise ValueError("対象の部屋へのアクセス権がありません")
    if action == 'stop_run':
        from app.services.run_service import RunService
        from app.services.run_stop import request_stop
        run_id = str(params.get('run_id') or '')
        if not run_id:
            return {'accepted': False, 'stopped': False, 'note': '停止する作業のrun_idを指定してください。'}
        run = await RunService().get_run(run_id)
        if not run or run.get('project_id') != target['id'] or run.get('room_id') != target_room:
            return {'accepted': False, 'stopped': False, 'note': '対象の部屋と作業が一致しません。'}
        return await request_stop(run, user_id)
    if action == "status":
        from app.services.run_service import RunService
        from app.services.run_stop import status as stop_status
        runs = RunService()
        run = await runs.get_run(str(params['run_id'])) if params.get('run_id') else await runs.get_current_run(target['id'])
        if run and (run.get('project_id') != target['id'] or run.get('room_id') != target_room):
            raise ValueError('対象の部屋と作業が一致しません')
        activity = await projects.get_execution_events(target['id'], run_id=run['id'], limit=20) if run else []
        return {'project': summary(target), 'run': run, 'activity': activity, 'stop_status': stop_status(run)}
    if action == "read":
        limit = min(50, max(1, int(params.get("limit") or 4)))
        messages = await chat.get_messages(target_room, user_id, limit=limit, before=params.get("before"))
        messages.sort(key=lambda message: message.get('created_at') or '')
        result = {"project": summary(target), "messages": [
            {k: m.get(k) for k in ("id", "sender_type", "content", "created_at")} for m in messages
        ], "next_before": min((m["created_at"] for m in messages), default=None) if len(messages) == limit else None}
        from app.services import timeline_live
        result["editor"] = await asyncio.to_thread(timeline_live.editor_state, target_room)
        from app.services.run_service import RunService
        run = await RunService().get_current_run(target['id'])
        result['run'] = run
        result['activity'] = await projects.get_execution_events(target['id'], run_id=run['id'], limit=20) if run else []
        from app.services.command_cards import outbound_cards
        result['outbound'] = await outbound_cards(target_room)
        return result
    task = str(params.get("task") or "").strip()
    # Internal voice handoffs include the verbatim conversation. Public tool arguments cannot raise this limit.
    limit = 64000 if action == 'work' and voice_handoff else (12000 if action == 'work' and params.get('engine') == 'parallel' else 2800)
    if not task or len(task) > limit:
        raise ValueError(f"作業・報告の本文は1〜{limit}文字で指定してください")
    source = await projects.get_project_by_room_id(room_id)
    if not source or source.get("user_id") != user_id:
        raise ValueError("依頼元プロジェクトを確認できません")
    if action == "report":
        if report_message_id and target_room == room_id:
            from app.services import voice_calls
            if voice_calls.active(target_room):
                # The owner is on a call in this room: the result is spoken there (sideband job_feed). Writing it into the
                # chat as well put a second Dan's text beside the call (2026-10-01). After the call it is written as usual.
                return {"reported": False, "spoken_in_call": True}
        # Work asked in this same room (a call in a project chat) reports as the room's own reply: the 「…からの報告」 heading
        # and the link to 「作業の部屋」 pointed at the room the owner was already in (2026-09-27).
        same_room = target_room == room_id
        if not same_room:
            # A report from another room is not written into that room's chat (「【…からの報告】」 flooded it, 2026-11-25).
            # The room's Dan reads it with its next turn and tells the owner only what matters (room_reports).
            from app.services import room_reports
            await asyncio.to_thread(room_reports.add, target_room, source_title=source.get('title') or '',
                                    source_room_id=source.get('id') or '', text=task)
            return {"reported": True, "kept_for_room_dan": True, "project": summary(target),
                    "note": "相手の部屋の会話には書かず、その部屋のダンが次に読む報告として残しました。"}
        message = await chat.send_message(target_room, user_id, task, sender_type="ai", message_id=report_message_id)
        return {"reported": True, "message_id": message["id"], "project": summary(target)}
    if target_room == room_id and action != 'work':
        raise ValueError("今の部屋の作業は自分の作業モードで実行してください")
    if action == 'delegate':
        from app.services.editor_handoff import from_chat
        task = await from_chat(params, target.get('title') or target_room, room_id, user_id)
    # Immediate work has one durable owner. The shared watch table can be
    # consumed by older notification workers, which cannot execute this job.
    from app.services import command_job_state
    job_id = str(uuid4())
    requested = str(params.get('engine') or '')
    # api: Responses API worker (operating: browser, sites, lookups); make: heavy making asked by voice; parallel: a job
    # branched off this room's conversation (parallel_job_runner) on the chosen model; cli: Codex CLI (default)
    engine = requested if requested in ('api', 'make', 'parallel') else 'cli'
    extra = {}
    if engine in ('make', 'parallel'):
        from app.services.parallel_job_runner import DEFAULT_MODEL, model_key, placeholder_name, title_of
        # 名前が無い時は頼んだ文の頭を名前にしない（仮の名前の後、下で短い名前を付ける。2026-10-23）
        named = str(params.get('title') or '').strip()
        extra = {'model': model_key(params.get('model')) or DEFAULT_MODEL,
                 'title': title_of(named) if named else placeholder_name(task)}
        if not named:
            extra['auto_title'] = True   # 作業を走らせる Core が短い名前を付ける（parallel_job_runner.name_job）
        if engine == 'parallel' and params.get('quiet'):
            extra['quiet'] = True   # asked from a site (X運用室): its result is not posted in the room's chat
        if engine == 'parallel' and params.get('receiver'):
            extra['receiver'] = True   # the room's receiver of notices while the owner's work runs (room_receiver)
    elif engine == 'api' and params.get('model'):
        extra = {'model': str(params['model'])[:60]}
    if internal_check:
        extra['internal_check'] = True
    if draft_context and voice_handoff:
        extra['draft_context'] = draft_context
    if voice_handoff:
        extra['call_project'] = target.get('title') or ''
        extra['from_call'] = True   # no 【作業の依頼】 copy in the work's room (command_job_runner.relay_request)
    from app.core.generations import read as generation_read
    queue_owner = 'process' if generation_read('active') else 'core'
    command_job_state.create(job_id,user_id=user_id,room_id=target_room,origin_room_id=room_id,
        origin_project_id=source['id'],task=task,report_message_id=report_id(job_id),queue_owner=queue_owner,engine=engine,
        **extra,
        **({'replay':{'id':str(params['replay'].get('id'))[:40],'values':{str(k)[:60]:str(v)[:200] for k,v in (params['replay'].get('values') or {}).items()}}}
           if engine=='api' and isinstance(params.get('replay'),dict) else {}))
    if draft_context and voice_handoff:
        from app.services import draft_voice_history
        await asyncio.to_thread(draft_voice_history.save, user_id, draft_context.get('proposal'),
            draft_context['provider'], draft_context['session'], job_id, 'work',
            {'text': draft_context['instruction'], 'job': job_id})
    try:
        await _wake_job(job_id)
    except Exception:
        # A timeout is not proof the command failed: the Core may already have
        # acknowledged it in durable state. Never rerun or fail active work.
        saved = command_job_state.read(job_id)
        if not saved.get('accepted_at'):
            def reject(s):
                if s['state']=='queued' and not s.get('accepted_at'):
                    s.update(state='failed',error='作業担当への接続を確認できませんでした')
                    command_job_state.event(s,'error',s['error'])
            saved = command_job_state.change(job_id,reject)
            if saved['state']=='failed':
                if draft_context:
                    await asyncio.to_thread(draft_voice_history.save, user_id, draft_context.get('proposal'),
                        draft_context['provider'], draft_context['session'], job_id, 'result',
                        {'state': 'failed', 'message': saved['error'], 'job': job_id})
                return {'accepted':False,'job_id':job_id,'error':saved['error']}
    return {"accepted": True, "engine":"steerable_cli", "receipt": {'scheduled':True,'id':job_id},
        "project": summary(target), "report_message_id": report_id(job_id)}


_PROMPTS = {
    'CONFIRMATION_RULE': lambda: prompt_store.text('work/confirmation-rule'),
}


def __getattr__(name):
    """The sentences moved to prompts/ (2026-11-17), read when used so a change on the /prompts screen works at once."""
    if name in _PROMPTS: return _PROMPTS[name]()
    raise AttributeError(name)
