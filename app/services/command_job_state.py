"""Local durable state shared by Core, voice API and isolated job MCP workers."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
import uuid

ROOT = Path(os.environ.get('DAN_COMMAND_JOB_ROOT') or Path.home() / '.dan' / 'command-jobs')
TERMINAL = {'completed', 'failed', 'cancelled'}

def now():
    return datetime.now(timezone.utc).isoformat()

def path(job_id):
    return ROOT / (str(uuid.UUID(job_id)) + '.json')

@contextmanager
def locked(job_id):
    from app.services.file_lock import lock as file_lock
    ROOT.mkdir(parents=True, exist_ok=True)
    with path(job_id).with_suffix('.lock').open('a+b') as lock:
        if lock.tell() == 0:
            lock.write(b'0'); lock.flush()
        deadline = time.monotonic() + 10
        while True:
            try:
                lock.seek(0); file_lock(lock.fileno(), True)
                break
            except OSError:
                if time.monotonic() >= deadline: raise TimeoutError('作業状態の更新が混み合っています')
                time.sleep(.01)
        try: yield
        finally:
            lock.seek(0); file_lock(lock.fileno(), False)

def read(job_id):
    try: return json.loads(path(job_id).read_text(encoding='utf-8'))
    except FileNotFoundError: return None

def change(job_id, fn):
    with locked(job_id):
        state = read(job_id)
        result = fn(state)
        if result is not None: state = result
        state['updated_at'] = now()
        temp = path(job_id).with_suffix('.tmp')
        temp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        # Windows readers briefly open the destination without delete sharing.
        # Retry the atomic rename, not fn(state): repeating the state mutation
        # could duplicate a control event or consume an approval twice.
        deadline=time.monotonic()+2
        while True:
            try:
                os.replace(temp, path(job_id));break
            except PermissionError:
                if time.monotonic()>=deadline:raise
                time.sleep(.01)
        from app.services.restart_signal import notify
        notify()
        return state

def event(state, kind, text, label=None, *, activity=None, ms=None, prompt=None):
    seq = state.get('seq', 0) + 1
    state['seq'] = seq
    item = {'seq': seq, 'kind': kind, 'text': text[:3000], 'at': now()}
    if kind == 'result':
        # Preserve which instructions the worker had received when this result
        # was produced. Later controls must not relabel an earlier result.
        revision = state.get('applied_revision', 0)
        item['applied_revision'] = revision
        item['applied_inputs'] = [dict(i) for i in state.get('inputs', [])
                                  if i.get('revision', 0) <= revision]
    if kind == 'tool':
        from app.agent.activity_line import activity_phrase
        name, _, action = text.partition(':')
        item['activity'] = activity or activity_phrase(name, {'action': action}) or '道具を使いました。'
        if ms is not None:
            item['ms'] = ms
        if prompt:
            item['prompt'] = prompt
    if label: item['label'] = label[:300]
    state.setdefault('events', []).append(item)
    state['events'] = state['events'][-300:]   # 40 lost the first minutes of a 75-step job (2026-09-23): the start is where the cause usually is

def publish(job_id, kind, text, label=None, **fields):
    def update(s):
        s.update(fields); event(s, kind, text, label)
    saved = change(job_id, update)
    context = saved.get('draft_context')
    if context and fields.get('state') in TERMINAL:
        from app.services import draft_voice_history
        proposal = (saved.get('proposal_change') or {}).get('proposal') or context.get('proposal')
        draft_voice_history.save(saved['user_id'], proposal, context['provider'], context['session'],
                                 job_id, 'result', {'state': saved['state'], 'message': text, 'job': job_id})
    return saved

def create(job_id, **fields):
    def init(s):
        return s or {'id': job_id, 'state': 'queued', 'revision': 0, 'applied_revision': 0,
                     'inputs': [], 'events': [], 'seq': 0, 'created_at': now(), **fields}
    return change(job_id, init)

def delegated(s):
    """An owner's visible job executed in another room."""
    return bool(s and s.get('origin_room_id') and s.get('room_id')
                and s['origin_room_id'] != s['room_id']
                and not s.get('internal_check') and not s.get('quiet'))


def owned(job_id, user_id, origin_room_id):
    s = read(job_id)
    if not s or s['user_id'] != user_id or s['origin_room_id'] != origin_room_id:
        raise ValueError('この作業へのアクセス権がありません')
    return s

def browser_room(job_id):
    """Reuse this user's idle browser without sharing it with parallel jobs."""
    job = read(job_id)
    lease = str(uuid.uuid5(uuid.NAMESPACE_URL,'dan-browser:'+job['user_id']+':'+job['origin_room_id']))
    with locked(lease):
        job = read(job_id)
        if job.get('browser_room'): return job['browser_room']
        rows = [read(p.stem) for p in ROOT.glob('*.json')]
        rows = [s for s in rows if s and s.get('user_id')==job['user_id'] and s.get('origin_room_id')==job['origin_room_id']]
        from app.services.browser_lifecycle import profile_for_room
        for previous in rows:
            legacy = 'voice-job-'+previous['id']
            if not previous.get('browser_room') and profile_for_room(legacy).exists():
                previous['browser_room'] = legacy
        busy = {s.get('browser_room') for s in rows if s['state'] not in TERMINAL}
        idle = sorted((s for s in rows if s.get('browser_room') and s['browser_room'] not in busy
                       and not (profile_for_room(s['browser_room']) / '.dan-reserved').exists()),
                      key=lambda s:s['updated_at'],reverse=True)
        room = idle[0]['browser_room'] if idle else 'voice-job-'+job_id
        change(job_id,lambda s:s.update(browser_room=room))
        return room

def control(job_id, user_id, origin_room_id, action, text='', confirmation_id=None):
    owned(job_id, user_id, origin_room_id)
    def update(s):
        if s['state'] in TERMINAL: raise ValueError('この作業は終了しています。結果を確認してください')
        if action == 'confirm':
            proposal = s.get('confirmation')
            if not proposal or proposal['id'] != confirmation_id or proposal['revision'] != s['revision']:
                raise ValueError('確認内容が更新されています。最新の確認内容を提示してください')
            if s['state'] != 'awaiting_confirmation': raise ValueError('現在は確定の確認待ちではありません')
            s['approved'] = proposal['id']; s['state'] = 'running'
            event(s, 'control', '提示した内容への本人の承認を受け付けました')
            return
        if action not in {'update', 'pause', 'resume', 'cancel'}: raise ValueError('未対応の作業操作です')
        if action == 'update' and not text.strip(): raise ValueError('追加指示が必要です')
        s['revision'] += 1
        s.pop('approved', None); s.pop('confirmation', None)
        s['state'] = 'cancelled' if action == 'cancel' else 'paused' if action == 'pause' else 'running'
        if action in {'update', 'resume'}:
            s['inputs'].append({'revision': s['revision'], 'text': text or '作業を再開してください。確定操作は改めて本人への確認が必要です。'})
        # Closing the tool gate is not proof that a running operation stopped.
        event(s, 'control', {'update':'追加指示を受け付けました（反映待ち）', 'pause':'一時停止を受け付けました（実停止は未確認）',
                             'resume':'再開を受け付けました', 'cancel':'停止を受け付けました（実停止は未確認）'}[action])
    return change(job_id, update)

def public(s):
    return {k:s.get(k) for k in ('id','task','state','revision','applied_revision','events','seq',
        'confirmation','result','error','created_at','updated_at','run_id','room_id','report_message_id','current_tool','last_tool','last_observation')}

def list_owned(user_id, origin_room_id, meeting_since=None):
    """Recent work, plus live jobs and this meeting’s results when requested."""
    if not ROOT.exists(): return []
    rows = []
    for p in ROOT.glob('*.json'):
        s = read(p.stem)
        if s and not s.get('internal_check') and s.get('user_id') == user_id and s.get('origin_room_id') == origin_room_id:
            rows.append(s)
    rows.sort(key=lambda s: s['created_at'], reverse=True)
    if meeting_since is None:
        return rows[:20]
    return [s for index, s in enumerate(rows) if index < 20 or s['state'] not in TERMINAL
            or (meeting_since and s['created_at'] >= meeting_since)]
