import json
import uuid
import pytest
from app.services import command_job_state as state, conversation_circuit as circuit, job_operations as ops


@pytest.fixture
def call(tmp_path, monkeypatch):
    monkeypatch.setattr(state, 'ROOT', tmp_path)
    key = str(uuid.uuid4())
    state.create(key, from_call=True, model='astra', task='予定')
    return key


def read(key):
    return circuit.call_jobs([{'phase':'route_job_started','job_id':key}])[key[:8]]


def test_codex_call_operations(call):
    item = dict(type='commandExecution', id='1', command="""/bin/zsh -lc 'cat .claude/skills/calendar/SKILL.md; python scripts/dan_calendar.py list --private password123'""")
    ops.codex_item(call, 'turn', 'item/started', item)
    assert read(call)['operations'][0]['status']=='running'
    ops.codex_item(call, 'turn', 'item/completed', dict(item, durationMs=121, exitCode=0, aggregatedOutput='secret body'))
    ops.codex_item(call, 'turn', 'item/completed', dict(type='webSearch',id='2',query='大阪 天気'))
    job=read(call)
    run,web = job['operations']
    assert run['programs']==['cat','python dan_calendar.py']
    assert run['skills']==['.claude/skills/calendar/SKILL.md']
    assert run['ms']==121 and run['status']=='finished' and run['end']>=run['at']
    assert web['end_only'] and 'ms' not in web
    assert web['targets']==['大阪 天気']
    assert 'password123' not in json.dumps(job) and 'secret body' not in json.dumps(job)
    assert job['events']==[]


def test_tools_and_old_records(call):
    def record(s):
        args = {'command':'python scripts/show.py --token secret'}
        ops.observe(s,'a','bash',args,source='mcp_server.py')
        ops.observe(s,'a','bash',args,source='mcp_server.py',status='timeout',ms=120001)
        state.event(s,'tool','bash',ms=120001)
        s['events'][-1]['operation']='a'
        state.event(s,'tool','check_skill',ms=0,prompt='skill/calendar')
    state.change(call,record)
    ops.codex_item(call,'turn','item/completed',dict(type='mcpToolCall',id='a',server='dan_job',tool='bash'))
    job=read(call)
    op,=job['operations']
    assert op['status']=='timeout' and op['ms']==120001 and op['programs']==['python show.py']
    assert job['events'][0]['operation']==op['id']
    assert job['events'][1]['prompt']=='skill/calendar' and job['events'][1]['ms']==0
    assert not ops.describe('get_credentials',dict(name='not_visible'))
    assert not ops.describe('webSearch',dict(query='token=secret'))
    assert not ops.describe('bash',dict(command='echo calendar/SKILL.md'))
    assert ops.describe('read_file',dict(path='/a/b/goal-test/SKILL.md'))['skills']==['b/goal-test/SKILL.md']
