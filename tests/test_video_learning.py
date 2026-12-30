"""本人の動画への指摘の記録・学習の仕事・関所（app/services/video_learning.py, scripts/hook_video_feedback_gate.py）。"""
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.services import video_learning as V

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import hook_video_feedback_gate as G  # noqa: E402

ROOM = 'room-1'


def msg(i, who, text, at):
    return {'id': i, 'sender_type': who, 'content': text, 'created_at': f'2026-11-09T0{at}:00:00+00:00'}


MESSAGES = [
    msg('h1', 'human', '効果音を足して', 1),
    msg('a1', 'ai', 'v12です\n[添付動画: v12.mp4 (/api/v1/files/v12.mp4)]', 2),
    msg('h2', 'human', '動画が再生できない', 3),
    msg('a2', 'ai', '直しました', 4),
    msg('h3', 'human', '「中村さんのYouTube」はおかしい。視聴者からどう見えるか考えて', 5),
    msg('h4', 'human', '先の部分も共通の改善点があれば直して', 6),
]


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(V, 'ROOT', tmp_path)
    monkeypatch.setattr(V, 'LEDGER', tmp_path / 'ledger.json')
    return tmp_path


def test_only_owner_words_after_the_last_video_are_open(ledger):
    assert [m['id'] for m in V.pending(ROOM, MESSAGES)] == ['h2', 'h3', 'h4']
    assert V.pending(ROOM, MESSAGES[:1]) == []          # 動画をまだ渡していない部屋は何も求めない


def test_record_accounts_every_word_and_queues_one_job(ledger):
    started = []
    out = V.record(ROOM, ['h3', 'h4'], [], applied='札を全部「YouTube」に。3:10 と 9:42 も同じ型だったので直した',
                   video='v13', rest_other=True, messages=MESSAGES, start=lambda: started.append(1) or 'job')
    assert out['still_open'] == [] and out['other'] == 1 and out['job'] == 'job' and started == [1]
    assert V.pending(ROOM, MESSAGES) == []
    rec = V.load()['records'][0]
    assert [f['id'] for f in rec['feedback']] == ['h3', 'h4'] and '中村さんのYouTube' in rec['feedback'][0]['text']


def test_feedback_needs_where_it_was_applied(ledger):
    with pytest.raises(ValueError, match='applied'):
        V.record(ROOM, ['h3'], [], applied='', messages=MESSAGES, start=lambda: None)
    with pytest.raises(ValueError, match='本人の発言ではない'):
        V.record(ROOM, ['a2'], [], applied='どこにも当てはまらなかった。理由: …', messages=MESSAGES, start=lambda: None)


def test_other_talk_alone_starts_no_job(ledger):
    out = V.record(ROOM, [], ['h2', 'h3', 'h4'], messages=MESSAGES, start=lambda: pytest.fail('no job'))
    assert out['job'] is None


def test_one_job_at_a_time_and_three_a_day(ledger, monkeypatch):
    made = []
    monkeypatch.setattr(V, '_job_alive', lambda job: True)
    V.record(ROOM, ['h3'], [], applied='同じ型の札は他に無かった（全編を確認）', messages=MESSAGES, start=lambda: None)
    first = V.maybe_start(create=lambda j, r: made.append(j))
    assert first and made == [first]
    V.record(ROOM, ['h4'], [], applied='寄りの決まりを 5:02 と 11:40 にも当てはめた', messages=MESSAGES, start=lambda: None)
    assert V.maybe_start(create=lambda j, r: made.append(j)) is None          # 動いている間は起こさない
    monkeypatch.setattr(V, '_job_alive', lambda job: False)                  # 報告書を出さずに終わった
    second = V.maybe_start(create=lambda j, r: made.append(j))
    data = V.load()
    assert data['jobs'][first]['status'] == 'needs_attention'
    assert set(data['jobs'][second]['feedback']) == {'h3', 'h4'}             # 前の仕事の指摘も次へ回す
    assert V.maybe_start(today_max=2, create=lambda j, r: made.append(j)) is None


def _job(ledger):
    V.record(ROOM, ['h3'], [], applied='同じ型の札は他に無かった（全編を確認）', messages=MESSAGES, start=lambda: None)
    return V.maybe_start(create=lambda j, r: None)


def test_complete_rejects_prose_and_missing_evidence(ledger, monkeypatch):
    monkeypatch.setattr(V, '_job_alive', lambda job: False)
    job = _job(ledger)
    with pytest.raises(ValueError, match='feedback_ids'):
        V.complete(job, {'outcome': 'no_lesson', 'feedback_ids': [], 'reason': 'x'})
    with pytest.raises(ValueError, match='候補版が勝った'):
        V.complete(job, {'outcome': 'promoted', 'feedback_ids': ['h3'], 'reason': 'x', 'commit': 'abc1234',
                         'skill_paths': [V.LOG], 'lessons': [{'rule': 'r', 'why': 'w', 'layer': 'skill', 'layer_reason': 'x',
                                                             'basis': 'inferred', 'evidence_ids': ['h3'],
                                                             'elsewhere': '別の案件の札'}], 'scene_fixes': []})
    assert V.complete(job, {'outcome': 'deferred', 'feedback_ids': ['h3'], 'reason': '比べで差が出ない'})['status'] == 'deferred'


def test_complete_checks_the_skill_was_saved_and_delivered(ledger, monkeypatch, tmp_path):
    monkeypatch.setattr(V, '_job_alive', lambda job: False)
    job = _job(ledger)
    repo, live = tmp_path / 'repo', tmp_path / 'live'
    for d in (repo, live):
        (d / V.SKILL / 'references').mkdir(parents=True)
        (d / V.SKILL / 'sources').mkdir(parents=True)
    log = f'## 11/9 札の書き方\n- 種類: 指摘の学習（仕事 {job}）\n'
    ref = '- 出どころの札は「YouTube」だけ\n'
    for d in (repo, live):
        (d / V.LOG).write_text(log)
        (d / V.SKILL / 'references/nakamura-line-gift.md').write_text(ref)
    subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
    subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
    subprocess.run(['git', '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', 'x'], cwd=repo, check=True)
    commit = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=repo, capture_output=True, text=True).stdout.strip()
    monkeypatch.setenv('DAN_LIVE_TREE', str(live))
    report = {'outcome': 'case_only', 'feedback_ids': ['h3'], 'reason': '案件の札だけ', 'commit': commit,
              'repository': str(repo), 'skill_paths': [V.LOG, V.SKILL + 'references/nakamura-line-gift.md'],
              'scene_fixes': []}
    with pytest.raises(ValueError, match='references'):
        V.complete(job, {**report, 'skill_paths': [V.LOG, V.SKILL + 'SKILL.md']})
    (live / V.LOG).write_text('古いまま')
    with pytest.raises(ValueError, match='本番'):
        V.complete(job, report)
    (live / V.LOG).write_text(log)
    assert V.complete(job, report)['status'] == 'case_only'


# --- 関所 ------------------------------------------------------------------------------------------------------------

def _transcript(tmp_path, lines):
    p = tmp_path / 't.jsonl'
    p.write_text('\n'.join(json.dumps(x, ensure_ascii=False) for x in lines))
    return str(p)


def _turn(text):
    return {'type': 'user', 'message': {'content': [{'type': 'text', 'text': text}]}}


def _tool(i, name, inp, out):
    return [{'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': i, 'name': name, 'input': inp}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': i, 'content': out}]}}]


def _run(monkeypatch, path, room='room-1', last='', lock_owner=None):
    monkeypatch.setenv('DAN_ROOM_ID', room)
    monkeypatch.delenv('DAN_SESSION_ID', raising=False)
    if lock_owner is None:
        monkeypatch.delenv('DAN_LOCK_OWNER', raising=False)
    else:
        monkeypatch.setenv('DAN_LOCK_OWNER', lock_owner)
    monkeypatch.setattr(sys, 'stdin', io.TextIOWrapper(io.BytesIO(json.dumps(
        {'hook_event_name': 'Stop', 'transcript_path': path, 'session_id': 's', 'last_assistant_message': last}).encode())))
    out = io.StringIO()
    monkeypatch.setattr(sys, 'stdout', out)
    G.main()
    return out.getvalue()


@pytest.fixture
def gate(tmp_path, monkeypatch):
    monkeypatch.setattr(G, 'STORE', tmp_path / 'gate')
    monkeypatch.setattr(G, 'seconds', lambda url: 5.0 if 'clip' in url else 600.0)
    return tmp_path


SKILL_TEXT = (ROOT / '.claude/skills/talking-demo-editing/SKILL.md').read_text(encoding='utf-8')
VIDEO = '[添付動画: 中村さんLINE特典_全編v13.mp4 (/api/v1/files/v13.mp4)]'


def test_gate_stops_a_video_delivered_without_reading_the_skill(gate, monkeypatch):
    monkeypatch.setattr(G, 'open_feedback', lambda room: [])
    lines = [_turn('直して'), *_tool('1', 'mcp__dan-tools__attach_image', {'source': 'v13.mp4'}, VIDEO)]
    out = _run(monkeypatch, _transcript(gate, lines))
    assert '"block"' in out and 'talking-demo-editing' in out


def test_gate_passes_after_reading_and_recording(gate, monkeypatch):
    monkeypatch.setattr(G, 'open_feedback', lambda room: [])
    lines = [_turn('直して'), *_tool('0', 'Read', {'file_path': 'SKILL.md'}, SKILL_TEXT),
             *_tool('1', 'mcp__dan-tools__attach_image', {'source': 'v13.mp4'}, VIDEO)]
    assert _run(monkeypatch, _transcript(gate, lines)) == ''


def test_gate_asks_to_record_open_feedback(gate, monkeypatch):
    monkeypatch.setattr(G, 'open_feedback', lambda room: [{'id': 'h3', 'created_at': '2026-11-09T06:57', 'content': '視聴者からどう見えるか'}])
    lines = [_turn('直して'), *_tool('0', 'Read', {'file_path': 'SKILL.md'}, SKILL_TEXT)]
    out = _run(monkeypatch, _transcript(gate, lines), last='v13です\n' + VIDEO)
    assert '"block"' in out and 'h3' in out and 'record' in out
    # 同じ理由で止めるのは2回まで
    _run(monkeypatch, _transcript(gate, lines), last='v13です\n' + VIDEO)
    assert _run(monkeypatch, _transcript(gate, lines), last='v13です\n' + VIDEO) == ''


def test_gate_ignores_old_videos_seen_in_lookups_and_short_clips(gate, monkeypatch):
    monkeypatch.setattr(G, 'open_feedback', lambda room: pytest.fail('should not ask'))
    lines = [_turn('前の動画どこ？'), *_tool('0', 'mcp__dan-tools__lookup', {'source': 'messages'}, '過去: ' + VIDEO),
             *_tool('1', 'mcp__dan-tools__attach_image', {'source': 'clip.mp4'}, '[添付動画: 声 (/api/v1/files/clip.mp4)]')]
    assert _run(monkeypatch, _transcript(gate, lines)) == ''
    # 前のターンで渡した動画は、次のターンでは数えない
    lines = [_turn('直して'), *_tool('1', 'mcp__dan-tools__attach_image', {}, VIDEO), _turn('ありがとう')]
    assert _run(monkeypatch, _transcript(gate, lines)) == ''


def test_gate_reads_codex_rollouts(gate, monkeypatch):
    monkeypatch.setattr(G, 'open_feedback', lambda room: [])
    lines = [{'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '直して'}]}},
             {'type': 'response_item', 'payload': {'type': 'function_call', 'call_id': 'c1', 'name': 'mcp__dan_tools__attach_image', 'arguments': '{}'}},
             {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'c1', 'output': VIDEO}}]
    out = _run(monkeypatch, _transcript(gate, lines))
    assert '"block"' in out


def test_gate_without_room_passes(gate, monkeypatch):
    lines = [_turn('直して'), *_tool('1', 'mcp__dan-tools__attach_image', {}, VIDEO)]
    assert _run(monkeypatch, _transcript(gate, lines), room='') == ''


def test_changing_the_body_needs_a_comparison_on_another_case(ledger, monkeypatch, tmp_path):
    monkeypatch.setattr(V, '_job_alive', lambda job: False)
    job = _job(ledger)
    files = {k: tmp_path / f'{k}.md' for k in ('req', 'old', 'new')}
    for f in files.values():
        f.write_text('x')
    lesson = {'rule': 'r', 'why': 'w', 'layer': 'skill', 'layer_reason': '2案件', 'basis': 'inferred', 'evidence_ids': ['h3'],
              'elsewhere': '料理の動画の材料の札'}
    same_case = {'held_out': True, 'winner': 'candidate', 'reason': 'r', 'request_path': str(files['req']),
                 'old_output_path': str(files['old']), 'new_output_path': str(files['new'])}
    report = {'outcome': 'promoted', 'feedback_ids': ['h3'], 'reason': 'x', 'commit': 'abc1234', 'repository': str(tmp_path),
              'skill_paths': [V.SKILL + 'SKILL.md', V.LOG], 'lessons': [lesson], 'evaluations': [same_case],
              'scene_fixes': []}
    with pytest.raises(ValueError, match='別の案件'):
        V.complete(job, report)
    with pytest.raises(ValueError, match='layer'):
        V.complete(job, {**report, 'lessons': [{**lesson, 'layer': 'everywhere'}]})


def test_gate_keeps_the_turn_across_image_notes_and_task_notices(gate, monkeypatch):
    monkeypatch.setattr(G, 'open_feedback', lambda room: [])
    note = {'type': 'user', 'isMeta': True, 'turnCompanion': True,
            'message': {'content': [{'type': 'text', 'text': '[Image: original 2400x2700, displayed at 1817x2044.]'}]}}
    notice = {'type': 'user', 'origin': {'kind': 'task-notification'},
              'message': {'content': '<task-notification><status>stopped</status></task-notification>'}}
    lines = [_turn('直して'), *_tool('1', 'mcp__dan-tools__attach_image', {}, VIDEO), note, notice]
    assert '"block"' in _run(monkeypatch, _transcript(gate, lines))


# --- 2026-11-12: 部屋の見分け・作る前の指示・エディターの部屋の裏の仕分け ---------------------------------------------

def test_room_comes_from_the_lock_owner_of_a_resident_claude_session(monkeypatch):
    monkeypatch.delenv('DAN_ROOM_ID', raising=False)
    monkeypatch.delenv('DAN_SESSION_ID', raising=False)
    monkeypatch.setenv('DAN_LOCK_OWNER', 'room:abc-123')
    assert V.room_from_env() == 'abc-123'
    monkeypatch.setenv('DAN_ROOM_ID', 'xyz')
    assert V.room_from_env() == 'xyz'


def test_gate_in_a_resident_claude_room_asks_to_record(gate, monkeypatch):
    seen = []
    monkeypatch.setattr(G, 'open_feedback', lambda room: seen.append(room) or [{'id': 'h1', 'created_at': '', 'content': 'マーカー要らない'}])
    lines = [_turn('直して'), *_tool('0', 'Read', {'file_path': 'SKILL.md'}, SKILL_TEXT)]
    out = _run(monkeypatch, _transcript(gate, lines), room='', last='v15です\n' + VIDEO, lock_owner='room:dc33')
    assert '"block"' in out and 'h1' in out and seen == ['dc33']


PRE = [
    msg('h0', 'human', 'この参考動画のサムネと編集を参考にして [添付動画: ref.mp4 (/api/v1/files/ref.mp4)]', 1),
    msg('a0', 'ai', '見ました', 2),
    msg('h5', 'human', 'うん進めて', 3),
]


def test_first_video_also_sees_the_words_before_it(ledger):
    assert V.pending(ROOM, PRE) == []
    assert [m['id'] for m in V.pending(ROOM, PRE, before_first=True)] == ['h0', 'h5']


def test_direction_is_learned_without_applied(ledger):
    started = []
    out = V.record(ROOM, [], [], direction=['h0'], rest_other=True, messages=PRE, start=lambda: started.append(1) or 'job')
    assert out['job'] == 'job' and out['still_open'] == [] and out['other'] == 1
    rec = V.load()['records'][0]
    assert rec['feedback'][0]['kind'] == 'direction' and 'サムネ' in rec['feedback'][0]['text']


def test_no_jobs_flag_keeps_dry_runs_out_of_the_queue(ledger, monkeypatch):
    monkeypatch.setenv('DAN_VIDEO_LEARNING_NO_JOBS', '1')
    V.record(ROOM, [], [], direction=['h0'], messages=PRE, start=None)
    assert V.load()['jobs'] == {}


def test_sweep_classifies_and_records(ledger):
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return '仕分けました {"feedback": [], "direction": ["h0"], "other": ["h5"]}'
    out = V.sweep(ROOM, messages=PRE, ask=ask, start=lambda: 'job')
    assert out['job'] == 'job' and 'id=h0' in asked[0] and 'id=h5' in asked[0]
    assert V.pending(ROOM, PRE, before_first=True) == []
    assert V.load()['records'][0]['by'] == 'sweep'
    assert V.sweep(ROOM, messages=PRE, ask=lambda p: pytest.fail('nothing open')) == {'open': 0}


def test_sweep_puts_forgotten_ids_into_other_and_rejects_prose(ledger):
    out = V.sweep(ROOM, messages=PRE, ask=lambda p: '{"feedback": ["h0"]}', start=lambda: None)
    assert out['feedback'] == 1 and out['other'] == 1
    with pytest.raises(ValueError):
        V.classify(PRE[:1], [], ask=lambda p: 'わかりません')


def test_editor_rooms_are_remembered(ledger):
    V.remember_editor_room('ed-1')
    V.remember_editor_room('ed-1')
    assert V.editor_rooms() == ['ed-1']


def test_gate_starts_a_sweep_in_editor_rooms_without_blocking(gate, monkeypatch):
    started = []
    monkeypatch.setattr(G, 'start_sweep', lambda room: started.append(room))
    monkeypatch.setattr(G, 'is_editor_room', lambda room: room == 'ed-1')
    lines = [_turn('このテロップ要らない')]
    assert _run(monkeypatch, _transcript(gate, lines), room='ed-1') == '' and started == ['ed-1']
    assert _run(monkeypatch, _transcript(gate, lines), room='room-1') == '' and started == ['ed-1']


def test_scene_fixes_are_not_written_as_rules(ledger, monkeypatch, tmp_path):
    """2026-11-12: 「沖縄に着いた絵を4秒」「中性脂肪にマーカーを引かない」が中村さんの決まりとして書かれた件。"""
    monkeypatch.setattr(V, '_job_alive', lambda job: False)
    job = _job(ledger)
    repo, live = tmp_path / 'repo', tmp_path / 'live'
    for d in (repo, live):
        (d / V.SKILL / 'references').mkdir(parents=True)
        (d / V.SKILL / 'sources').mkdir(parents=True)
    log = f'## 11/12 絵の長さ\n- 種類: 指摘の学習（仕事 {job}）\n'

    def commit(ref):
        for d in (repo, live):
            (d / V.LOG).write_text(log)
            (d / V.SKILL / 'references/nakamura-line-gift.md').write_text(ref)
        if not (repo / '.git').exists():
            subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
        subprocess.run(['git', 'add', '.'], cwd=repo, check=True)
        subprocess.run(['git', '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', 'x'], cwd=repo, check=True)
        return subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=repo, capture_output=True, text=True).stdout.strip()

    monkeypatch.setenv('DAN_LIVE_TREE', str(live))
    lesson = {'rule': '絵は4秒以上', 'why': '見えない', 'layer': 'case', 'layer_reason': '中村さんのテイスト',
              'basis': 'explicit', 'evidence_ids': ['h3']}
    fix = {'feedback_id': 'h3', 'fix': '沖縄に着いた絵を4秒見せた', 'why_not_rule': '裏の判断は本文の「読める長さ」にある'}
    sha = commit('- 沖縄に着いた絵は v14 で一瞬だったので4秒以上見せる\n')
    report = {'outcome': 'case_only', 'feedback_ids': ['h3'], 'reason': 'x', 'commit': sha, 'repository': str(repo),
              'skill_paths': [V.LOG, V.SKILL + 'references/nakamura-line-gift.md'], 'lessons': [lesson]}
    with pytest.raises(ValueError, match='elsewhere'):                 # 別の場面を挙げられない決まり
        V.complete(job, {**report, 'scene_fixes': [fix]})
    lesson['elsewhere'] = '次の動画の場所の話の絵'
    with pytest.raises(ValueError, match='scene_fixes'):                # 場面の直しを分けていない
        V.complete(job, report)
    with pytest.raises(ValueError, match='scene_fixes'):
        V.complete(job, {**report, 'scene_fixes': [{**fix, 'feedback_id': 'other'}]})
    with pytest.raises(ValueError, match='版の名前'):                     # 版を名指す行は場面の直し
        V.complete(job, {**report, 'scene_fixes': [fix]})
    sha = commit('- 場所の話では、その場所と分かる実物の写真を、読める長さで出す\n- 書き出しは build_full_v15.py の形\n')
    assert V.complete(job, {**report, 'commit': sha, 'scene_fixes': [fix]})['status'] == 'case_only'


@pytest.mark.parametrize('backend', ['claude', 'codex'])
def test_loom_gate_needs_each_recording_on_this_work(backend, gate, ledger, monkeypatch):
    from app.services import editor_rooms, edit_feedback_sources as sources
    from app.services import owner_recordings
    monkeypatch.setattr(owner_recordings, 'CACHE_DIR', ledger / 'recordings')
    monkeypatch.setattr(editor_rooms, 'feedback_scope', lambda room: ('case', 'second'))
    monkeypatch.setattr(G, 'is_editor_room', lambda room: True)
    monkeypatch.setattr(G, 'start_sweep', lambda room: None)
    urls = ['https://www.loom.com/share/' + ident * 32 for ident in 'ab']
    words = '直す所です ' + urls[0] + '?sid=1 ' + urls[1]
    content = '<latest_user_message>' + words + '</latest_user_message>'
    line = _turn(content) if backend == 'claude' else {
        'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                                             'content': [{'type': 'input_text', 'text': content}]}}
    path = _transcript(gate, [line])
    transcript = gate / 'loom.txt'
    transcript.write_text('[0:07] ここは用紙が見たい')
    sources.loom_transcript('case', 'other', 'b' * 32, transcript.read_text().splitlines())
    owner_recordings.CACHE_DIR.mkdir()
    (owner_recordings.CACHE_DIR / ('loom_' + 'a' * 32 + '.json')).write_text(json.dumps({
        'words': [[0, 1, '用紙を'], [1, 2, '大きく'], [30, 31, '字幕は右に']]}))
    sources.loom('case', 'second', urls[1], transcript, '0:07', 'ここは用紙が見たい')
    for _ in range(3):
        blocked = _run(monkeypatch, path, room='editor')
        assert blocked and json.loads(blocked)['decision'] == 'block'
        assert urls[1] in blocked and urls[0] not in blocked
    sources.loom_transcript('case', 'second', 'b' * 32, transcript.read_text().splitlines())
    assert _run(monkeypatch, path, room='editor') == ''
    auto = next(row for row in sources.read('case', 'second', 'loom') if row['detail']['recording'] == urls[0])
    assert auto['detail']['quote'] == '[0:00] 用紙を大きく\n[0:30] 字幕は右に'


def test_sweep_recovers_loom_after_link_turn_was_already_accounted(ledger, monkeypatch):
    from app.services import editor_rooms, edit_feedback_sources as sources, owner_recordings
    monkeypatch.setattr(editor_rooms, 'feedback_scope', lambda room: ('case', 'later'))
    monkeypatch.setattr(owner_recordings, 'CACHE_DIR', ledger)
    ident = 'c' * 32
    url = 'https://loom.com/embed/' + ident
    messages = [msg('owner', 'human', url, 1), msg('dan', 'ai', url.replace(ident, 'd' * 32), 2)]
    V.record(ROOM, [], ['owner'], messages=messages)
    assert V.sweep(ROOM, messages=messages) == {'open': 0}
    assert not sources.read('case', 'later', 'loom')
    (ledger / f'loom_{ident}.json').write_text(json.dumps({'words': [[74, 75, '音を下げたい']]}))
    for _ in range(2):
        V.sweep(ROOM, messages=messages)
    rows = sources.read('case', 'later', 'loom')
    assert len(rows) == 1 and rows[0]['detail']['quote'] == '[1:14] 音を下げたい'
    assert sources.decisions('case', 'later') == []


@pytest.mark.parametrize('title', ['スヤさん４本目', '中村さん LINE特典'])
def test_no_unchecked_editor_first_draft(title, gate, ledger, monkeypatch):
    from app.services import editor_rooms, timeline_draft as td
    monkeypatch.setattr(G, 'start_sweep', lambda _: None)
    monkeypatch.setattr(G, 'is_editor_room', lambda _: True)
    monkeypatch.setattr(editor_rooms, 'feedback_scope', lambda _: ('asset', 'work'))
    monkeypatch.setattr(td, '_read_contents_raw', lambda _: [
        dict(id='work', title=title, timeline=dict(sequence=dict(duration=90, tracks=[])))])
    lines = [_turn('次の動画も前のように編集して'),
             *_tool('2', 'mcp__timeline__append_clips', {}, 'saved')]
    assert '初稿' in _run(monkeypatch, _transcript(gate, lines), last='初稿ができました。')


@pytest.fixture
def draft_case(tmp_path, ledger, monkeypatch):
    from app.services import video_first_draft as D, editor_rooms
    monkeypatch.setenv('DAN_PROMPTS_DIR', str(tmp_path / 'prompts'))
    monkeypatch.setattr(D, 'WORKSPACE', tmp_path)
    monkeypatch.setattr(D, 'UPLOADS', tmp_path / 'uploads')
    monkeypatch.setattr(editor_rooms, 'feedback_scope', lambda _: ('asset', 'work'))
    monkeypatch.setattr(V, 'fetch_messages', lambda _: [])
    item = dict(id='work', title='スヤさん４本目', timeline=dict(sequence={
        'tracks': [{'type': 'video', 'clips': [dict(id='v1', timeline_start=0, timeline_end=12)]}],
        'duration': 12}))
    monkeypatch.setattr(D.td, '_read_contents_raw', lambda _: [item])
    for case in D.CASES:
        import re
        base = ROOT / V.SKILL / 'references'
        text = ''.join(p.read_text() for p in (base / (case + '.md'), base / 'suya-checklist.md') if p.exists())
        for ref in re.findall(r'(?<= )[a-z0-9_-]+/[^ |\n]+\.(?:md|json|txt|jpg|mp4|png)(?= )', text):
            target = tmp_path / ref
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('見本')
    return D, item


def test_case_sheets_open_only_the_right_examples(draft_case):
    D, _ = draft_case
    for case, client in D.CASES.items():
        plan = D.sheet(case)
        assert all(any(n in v['example']['case'] for n in client) for v in plan['opened'].values()
                   if isinstance(v, dict) and 'example' in v)
    plan = D.sheet('suya-youtube')
    assert {'caption', 'accent', 'real', 'cut', 'privacy', 'ending'} <= plan['checks'].keys()
    assert 'suya-interview-kata/presets.json' in plan['checks']['caption']['refs']
    (D.WORKSPACE / 'suya-interview-kata/presets.json').unlink()
    with pytest.raises(ValueError, match='見本'):
        D.sheet('suya-youtube')


def test_draft_must_match_the_current_edit_and_examples(draft_case, monkeypatch, gate):
    D, item = draft_case
    monkeypatch.setattr(G, 'start_sweep', lambda _: None)
    monkeypatch.setattr(D, 'automatic', lambda case, seq=None, docs=None: {
        k: ['0:32.0 から曲が途切れる'] if k == 'music' and seq else [] for k in kata_keys()})
    plan = D.start('asset', 'work', 'suya-youtube', 'editor')
    assert plan['violations'] == {'music': ['0:32.0 から曲が途切れる']}
    assert not any(k.startswith('thumb-') for k in plan['checks'])
    rows = {k: dict(clips=['v1'], refs=v['refs'], observed=k + 'の完成画面は元資料と同じ範囲')
            for k, v in plan['checks'].items() if v['refs'] != ['自動']}
    report = dict(checks=rows, sequence=plan['sequence'], revision=plan['revision'])
    def check():
        D.verify('asset', 'work', report)
    with pytest.raises(ValueError, match='途切れる'):
        check()
    rows['music'] = dict(skip='題の無音を本人が指定した回')
    cap = rows.pop('caption')
    with pytest.raises(ValueError, match='過不足'):
        check()
    rows['caption'] = dict(cap, refs=['@sy3-topic'])
    with pytest.raises(ValueError, match='実例'):
        check()
    rows['caption'] = dict(cap, clips=['foreign'])
    with pytest.raises(ValueError, match='クリップ'):
        check()
    rows['caption'] = cap
    check()
    item['timeline']['sequence']['duration'] = 14
    assert '初稿' in D.delivery('editor', '初稿です')
    with pytest.raises(ValueError, match='タイムライン'):
        check()
    report['sequence'] = D.td.sequence_hash(item['timeline']['sequence'])
    check()
    path = _transcript(gate, [{'type':'response_item', 'payload':{
        'type':'function_call','name':'mcp__timeline__apply_edits','call_id':'t'}}])
    assert _run(monkeypatch, path, room='editor', last='初稿です') == ''
    with D.sources.database() as db:
        assert D.state('asset','work',db)['delivered']


def _saved_link(D, monkeypatch, gate, ago):
    import time
    feed = gate / 'feed.jsonl'
    feed.write_text(json.dumps({'n': 1, 't': time.time() - ago}))
    monkeypatch.setattr(D.td, 'edit_feed_path', lambda room, work: feed)
    monkeypatch.setattr(G, 'is_editor_room', lambda _: False)
    from datetime import datetime, timedelta, timezone
    turn = dict(_turn('編集しといて'), timestamp=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat())
    return _transcript(gate, [turn])


LINK = '[エディターで開く](https://dan.paina.info/production-workspace?room_id=asset&content_id=work)'


def test_work_built_outside_the_editor_room_is_checked_before_its_link(draft_case, monkeypatch, gate):
    D, _ = draft_case
    path = _saved_link(D, monkeypatch, gate, ago=60)
    out = _run(monkeypatch, path, last='16分に編集して保存しました。' + LINK)
    assert 'block' in out and '点検が未完了' in out and '--work work' in out
    with D.sources.database() as db:   # 一度渡した作品は、直しのたびに止めない
        D.save('asset', 'work', db, dict(case='suya-youtube', delivered=True))
    assert _run(monkeypatch, path, last='直しました。' + LINK) == ''


def test_a_link_to_a_work_not_touched_this_turn_passes(draft_case, monkeypatch, gate):
    D, _ = draft_case
    path = _saved_link(D, monkeypatch, gate, ago=3600)
    assert _run(monkeypatch, path, last='リンクです。' + LINK) == ''


def test_late_feedback_of_the_previous_work_must_be_answered(draft_case, monkeypatch):
    D, item = draft_case
    from app.services import editor_rooms
    old = dict(id='old', title='スヤさん3本目', timeline={})
    other = dict(id='nk', title='中村さん LINE特典', timeline={})
    monkeypatch.setattr(D.td, '_read_contents_raw', lambda _: [item, old, other])
    monkeypatch.setattr(editor_rooms, 'feedback_scope', lambda r: ('asset', {'e-old': 'old', 'e-nk': 'nk'}.get(r, 'work')))
    begun = []
    monkeypatch.setattr(V, 'maybe_start', lambda today_max=3, create=None: begun.append(today_max))
    say = lambda i: [dict(id=i, kind='feedback', text='15分以下にして')]
    with V.editing() as data:
        data['jobs']['j'] = dict(id='j', status='case_only')
        data['records'] += [dict(id='1', room='e-old', feedback=say('late'), job=None),
                            dict(id='2', room='e-old', feedback=say('learned'), job='j'),
                            dict(id='3', room='e-nk', feedback=say('other-case'), job=None),
                            dict(id='4', room='e-now', feedback=say('own'), job=None)]
    plan = D.start('asset', 'work', 'suya-youtube', 'e-now')
    assert set(plan['waiting']) == {'late'} and begun == [None]
    report = dict(sequence=plan['sequence'], revision=plan['revision'], checks={})
    with pytest.raises(ValueError, match='15分以下にして'):
        D.verify('asset', 'work', report)
    with pytest.raises(ValueError, match='点検項目'):   # 答えた後は、いつもの点検へ進む
        D.verify('asset', 'work', dict(report, waiting={'late': '14分20秒に収めた'}))


@pytest.mark.parametrize('title,case', [
    ('投資チャンネル①｜S&P500だけで十分？', 'kosmos-invest'), ('VSL｜エンジェル投資家養成講座（バフェ犬さんインタビュー）', 'kosmos-invest'),
    ('スヤさん6本目｜2026年 課金してよかったAI', 'suya-youtube')])
def test_case_is_read_from_the_title(title, case):
    from app.services import video_first_draft as D
    assert D.infer(title) == case


def kata_keys():
    from app.services import suya_kata as K
    return [*K.check({}), *K.check_thumbnails([])]


def test_two_line_thumbnail_follows_the_published_one():
    from app.services import suya_kata as K
    pic = dict(id='c', type='image')
    layout = lambda parts: K.check_thumbnails([dict(parts=parts)])['thumb-layout']
    assert layout([pic, *K.thumb_text('この8体いれば', '何でもできる')]) == []
    # 公開した2本目の実際の値
    real = [dict(K.THUMB['top'], type='text', text='予算100万', x=514.1), dict(K.THUMB['main'], type='text', text='会社を買う', x=361.7)]
    assert layout([pic, *real, dict(type='text', text='↓', size=134.3)]) == []
    # みきさんに「全然違う」と言われた5本目の案
    old = [dict(type='text', text='この8体いれば', x=62, y=258, size=274, font='hiragino-w9', fill='#FFFFFF', stroke_width=33, letter_spacing=-12.33),
           dict(type='text', text='何でもできる', x=48, y=1026, size=316, font='hiragino-w9', fill='#FFE400', stroke_width=38, letter_spacing=-14.22)]
    assert len(layout([pic, *old])) >= 4


def test_thumbnail_is_checked_on_its_own_before_the_first_handoff(draft_case, monkeypatch):
    D, video = draft_case
    word = lambda t: dict(id='t1', type='text', text=t)
    def thumb(ident, text):
        return dict(id=ident, title=ident, format='thumbnail', video_id='work',
                    timeline=dict(thumbnail=dict(background='#000', parts=[word(text)])))
    a, b = thumb('a', 'スヤさんのAI'), thumb('b', '全部AI')
    monkeypatch.setattr(D.td, '_read_contents_raw', lambda _: [video, a, b])
    assert 'サムネ' in D.thumbnail_gate('asset', a)
    plan = D.start('asset', 'a', 'suya-youtube', 'editor')
    assert plan['checks'] and all(k.startswith('thumb-') for k in plan['checks'])
    assert plan['violations'] == {'thumb-name': ['スヤさんのAI']}
    rows = {k: dict(clips=['t1'], refs=v['refs'], observed=k + 'を縮めた絵で見比べた結果')
            for k, v in plan['checks'].items() if v['refs'] != ['自動']}
    def check():
        D.verify('asset', 'a', dict(checks=rows, sequence=plan['sequence'], revision=plan['revision']))
    with pytest.raises(ValueError, match='スヤさん'):
        check()
    a['timeline']['thumbnail']['parts'] = [word('AI社員12体')]
    plan = D.start('asset', 'a', 'suya-youtube', 'editor')
    check()
    a['timeline']['thumbnail']['parts'] = [word('AI社員は12体')]
    assert '点検後' in D.thumbnail_gate('asset', a)
    a['timeline']['thumbnail']['parts'] = [word('AI社員12体')]
    assert D.thumbnail_gate('asset', a) == ''
    a['timeline']['thumbnail']['parts'] = [word('見せた後の直し')]
    assert D.thumbnail_gate('asset', a) == ''


def test_kata_builds_what_its_own_check_accepts():
    from app.services import suya_kata as K
    names = [*K.AID.values(), *(v[0] for v in K.SE.values()), *(v[0] for v in K.BGM.values()), 'cam', 'cam2']
    k = K.Kata({n: dict(metadata=dict(duration=9999)) for n in names}, lambda path, name: 'cam2', 'suya-youtube')
    k.media(0, 0, 32, 'cam', 'ダイジェスト'); k.bgm('open', 0, 32); k.title(32, '一', '二', '三', 'cam', 0)
    k.media(0, 35, 400, 'cam', '本編'); k.bgm('main', 34.8, 380); k.closing(380, 410); k.center(50, 52, '誰が？'); k.topics([(35, '話題')], 400)
    k.talk(36, 38, 'S', '答えは{y:これ}'); k.question(38, 40, 'q.png', '何？'); k.talk(40, 42, 'M', 'なるほど')
    for t in (60, 120, 180):
        k.small(t, t + 20, 'small.png')
    seq = k.sequence({}, k.ending(400, 'band.png'))
    assert not {n: v for n, v in K.check(seq).items() if v}
    talk = next(c for t in seq['tracks'] for c in t['clips'] if c.get('text') == '答えはこれ')
    talk['timeline_end'] = 39; talk['style']['color'] = '#00ff00'
    seq['tracks'][0]['clips'][0]['timeline_end'] = 30
    bad = K.check(seq)
    assert bad['caption-overlap'] and bad['caption-color'] and bad['lanes']


def test_repeat_requires_prior_and_words_count_once_per_issue(draft_case):
    D, item = draft_case
    D.start('asset', 'work', 'suya-youtube', 'editor')
    def score(changes=None):
        return D.score('asset', 'work', changes)
    assert score()['count'] is None
    with V.editing() as data:
        for user, mid, msg in [('editor','1','また声より前に出ている'), ('editor','2','字幕が先でした'),
                               ('editor','3','今度は青で'),('another','4','別の部屋')]:
            data['records'].append(dict(room=user,feedback=[dict(id=mid,kind='feedback',text=msg)]))
    assert '初稿' in D.delivery('editor', '')
    assert set(score()['pending']) == {'1','2','3'}
    hit = dict(key='caption', prior='suya-interview-kata/KATA.md', words='声より前に')
    with pytest.raises(ValueError, match='根拠'):
        score({'1':dict(reason='同じ',repeat=[dict(hit,prior='@nk-yt-01-gift15')])})
    with pytest.raises(ValueError, match='原文'):
        score({'1':dict(reason='同じ',repeat=[dict(hit,words='捏造')])})
    review = {'1':dict(reason='タイミングの再指摘',repeat=[hit,hit]),
              '2':dict(reason='1の転記',duplicate='1',repeat=[]),
              '3':dict(reason='初めての色指定',repeat=[])}
    assert score(review)['count'] == 1
    assert score(review)['summary'] == '再指摘は1件'
    with D.sources.database() as db:
        state = D.state('asset','work',db)
        state['delivered'] = True
        D.save('asset','work',db,state)
    assert '再指摘は1件' in D.delivery('editor','直しました')
    assert D.delivery('editor','直しました。再指摘は1件です。') == ''
    assert score({'2':dict(reason='直した版で再発',repeat=[dict(hit,words='字幕が先でした')])})['count'] == 2


def test_late_cut_rejection_preserves_the_eight_visual_examples(tmp_path):
    from app.services import video_first_draft as D
    ex = ROOT / V.SKILL / 'examples'
    rows = json.loads((ex/'pairs.json').read_text())
    rules = D.exclusions(ex)
    visual = {p['id'] for p in rows if p['id'].startswith('sy3-') and not D.rejected(p,rules)}
    assert {'sy3-topic','sy3-later','sy3-brands','sy3-warm','sy3-lower','sy3-operator',
            'sy3-monitor','sy3-thumb'} <= visual
    attempt = dict(id='bad',work='8d099b31-ddd2-435e-aeaf-4484bb02fa5f',aspect='cut',
                   basis='公開した',kind='対談',role='会話',video='第三回')
    spec = tmp_path/'bad.json'
    spec.write_text(json.dumps([attempt]))
    result = subprocess.run([sys.executable,str(ex/'tools/add_pairs.py'),str(spec),'--no-image'],
                            capture_output=True,text=True)
    assert result.returncode and '失敗' in result.stderr


def test_outside_editor_handoff_uses_link_not_origin(draft_case, gate, monkeypatch):
    D, item = draft_case
    monkeypatch.setattr(G, 'is_editor_room', lambda _: False)
    path = _transcript(gate, [_turn('今の作品を見せて')])
    link = '[確認](https://dan.paina.info/production-workspace?content_id=work&amp;room_id=asset)'
    def stop(text):
        return _run(monkeypatch, path, room='development', last=text)
    assert '初稿' in stop(link)
    assert '初稿' in stop('作業途中です。' + link)
    assert not stop('次回の動画の作り方を変えました。')
    assert not stop('https://example.org/production-workspace?room_id=asset&content_id=work')
    plan = D.start('asset', 'work', 'suya-youtube', 'editor')
    monkeypatch.setattr(D, 'automatic', lambda *args: {k: [] for k in kata_keys()})
    rows = {k: dict(clips=['v1'], refs=v['refs'], observed=k + 'の完成画面を見本と比較した結果')
            for k, v in plan['checks'].items() if v['refs'] != ['自動']}
    D.verify('asset', 'work', dict(checks=rows, sequence=plan['sequence'], revision=plan['revision']))
    item['timeline']['sequence']['duration'] = 23
    assert '初稿' in stop(link)
    item['timeline']['sequence']['duration'] = 12
    assert not stop(link)
    item['timeline']['sequence']['duration'] = 13
    assert '初稿' in stop(link)
    item['timeline']['sequence']['duration'] = 12
    assert '未照合' in stop(link + ' [次](/production-workspace?room_id=asset&content_id=missing)')


def test_suya_spoken_emphasis_and_length():
    from app.services import suya_kata as K
    early = dict(timeline_start=819.17, timeline_end=823.1, ae_text=dict(values=['人への投資']))
    assert K.check(dict(tracks=[dict(clips=[early])])).get('accent-timing')
    assert 'duration' not in K.check(dict(duration=1500))   # 尺の目安では止めない（12/30）
    with pytest.raises(ValueError, match='スヤさんの動画だけ'):
        K.Kata({}, None)
    assets = {'card': {}, K.SE['pop'][0]: dict(metadata=dict(duration=1))}
    k = K.Kata(assets, None, 'suya-youtube')
    words = [dict(word='やっぱ', start=821.42), dict(word='人', start=821.70),
             dict(word='への', start=822.1), dict(word='投資', start=822.38)]
    card = k.emphasis(819.17, 823.1, 'card', '人への投資', 'tmpl', words,
                      prefix='いやー まあ そういう意味だと\nやっぱ', who='S')
    seq = k.sequence({}, 823.1)
    assert card['timeline_start'] == k.O[11][0]['timeline_start'] == k.O[7][0]['timeline_end'] == 821.7
    assert not K.check(seq)['accent-timing']
    card['timeline_start'] = 819.17
    assert '2.53' in str(K.check(seq)['accent-timing'])
    with pytest.raises(ValueError):
        k.emphasis(819.17, 823.1, 'card', '投資額', 'tmpl', words)
    with pytest.raises(ValueError):
        K.spoken_start(words + [dict(word='人', start=823)], '人')
    assert K.spoken_start([dict(word='あとは', start=3),dict(word='５００', start=4.55),
                           dict(word='ドル', start=4.9)], '500 ドル') == 4.55


def test_previous_feedback_must_reach_the_next_draft(draft_case, monkeypatch):
    D, previous = draft_case
    previous['created_at'] = '2026-12-27'
    current = dict(previous, id='next', title='素屋さん 新作', created_at='2026-12-29')
    monkeypatch.setattr(D.td, '_read_contents_raw', lambda _: [current, previous])
    monkeypatch.setattr(D, 'automatic', lambda *args: {k: [] for k in kata_keys()})
    D.start('asset', 'work', 'suya-youtube', 'old')
    notes = [msg('early', 'human', '結論が先に出てる', 1)]
    monkeypatch.setattr(V, 'fetch_messages', lambda room: notes if room == 'old' else [])
    brief = lambda: D.start('asset', 'next', 'suya-youtube', 'new')
    plan = brief()
    assert '結論が先に出てる' in plan['carry'].values()
    report = dict(sequence=plan['sequence'], revision=plan['revision'],
                  checks={k: dict(clips=['v1'], refs=v['refs'], observed=k+'の完成画面と発言の比較です')
                          for k, v in plan['checks'].items() if v['refs'] != ['自動']})
    with pytest.raises(ValueError, match='前作'):
        D.verify('asset', 'next', report)
    report['carry'] = {key: dict(keys=['unlisted'], reason='答えが先に出るのを防ぐ') for key in plan['carry']}
    with pytest.raises(ValueError, match='前作'):
        D.verify('asset', 'next', report)
    for row in report['carry'].values():
        row['keys'] = ['accent-timing']
    D.verify('asset', 'next', report)
    D.sources.store('asset','work','clip','late',None,dict(quote='次は再生ボタンを小さく'))
    assert '前作' in D.deliver_work('asset', 'next', '新作です')
    assert '次は再生ボタンを小さく' in brief()['carry'].values()
    assert '前作' in D.deliver_work('asset', 'next', '新作です')


def test_legacy_emphasis_requires_real_word_evidence(draft_case):
    D, item = draft_case
    item['timeline']['sequence']['tracks'][0]['clips'][0]['ae_text'] = dict(values=['年間契約'])
    plan = D.start('asset', 'work', 'suya-youtube', 'editor')
    rows = {k: dict(clips=['v1'], refs=v['refs'], observed=k+'の完成画面と発言を見比べた結果')
            for k, v in plan['checks'].items() if v['refs'] != ['自動']}
    rows.update({k: dict(skip='対象外のためこの点検を省略する') for k in plan['violations']})
    report = dict(sequence=plan['sequence'], revision=plan['revision'], checks=rows)
    with pytest.raises(ValueError, match='大文字'):
        D.verify('asset', 'work', report)
    words = [dict(word='まず', start=0), dict(word='年間', start=1.3), dict(word='契約', start=1.65)]
    report['spoken_cues'] = dict(v1=dict(display='年間契約', phrase='年間契約', words=words))
    with pytest.raises(ValueError, match='1.30秒早い'):
        D.verify('asset', 'work', report)
    assert 'spoken_cue' not in item['timeline']['sequence']['tracks'][0]['clips'][0]
    words.pop(0)
    words[0]['start'] = 0
    del rows['accent-timing']
    D.verify('asset', 'work', report)


def test_link_only_handoff_without_transcript_and_unchanged_retry(draft_case, gate, monkeypatch):
    D, _ = draft_case
    link = '[完成した動画](/production-workspace?room_id=asset&content_id=work)'
    assert '初稿' in _run(monkeypatch, '', room='', last=link)
    path = _transcript(gate, [_turn('完成版をください'),
        {'type': 'response_item', 'payload': {'type':'message', 'role':'assistant',
         'content':[{'type':'output_text','text':link}]}}])
    assert '初稿' in _run(monkeypatch, path, room='development', last='REPLY_UNCHANGED')
    assert '初稿' in D.delivery('development', link)
    assert 'content_id' in _run(monkeypatch, '', last='/production-workspace?room_id=asset')
    assert '初稿' in _run(monkeypatch, '', last='スヤさんの動画が完成しました。')


def test_waiting_notes_are_covered_once_and_new_notes_block_handoff(draft_case, monkeypatch):
    D, item = draft_case
    incoming = {'a': 'いつも通りの帯を使う'}
    carry = {'old/a/'+D.digest(incoming['a'])[:16]: dict(keys=['qr'], reason='前回の案内と同じ帯を使う')}
    assert not D.unanswered(incoming, {'carry': carry})
    assert D.unanswered({'a':'大きくして'}, {'carry':carry}) == ['a']
    monkeypatch.setattr(D, 'waiting', lambda *_: incoming)
    verified = dict(sequence=D.shape('asset', item)['hash'],revision=D.sheet('suya-youtube')['revision'])
    assert '未反映' in D.first_handoff('asset', item, dict(verified=verified), 'suya-youtube')
    verified['waiting'] = {'a':'いつもの無料動画講座の帯を使用'}
    assert not D.first_handoff('asset', item, dict(verified=verified), 'suya-youtube')
    incoming['b'] = 'サービス名は公式のロゴで'
    assert '未反映' in D.first_handoff('asset', item, dict(verified=verified), 'suya-youtube')


def test_daily_limit_is_lifted_for_next_edit_only(ledger):
    with V.editing() as data:
        data['jobs']['first'] = dict(id='first', day=V.now().astimezone(V.JST).date().isoformat(), status='case_only')
        data['records'].append(dict(room='e', id='second', job=None, feedback=[dict(id='late')]))
    calls = []
    run = lambda limit: V.maybe_start(today_max=limit, create=lambda job, room: calls.append(room))
    assert not run(1) and calls == []
    assert run(None) and calls == ['e']


def test_another_persons_style_needs_the_owners_words(draft_case, monkeypatch):
    """2026-12-30 こすもすさんのVSLが、スヤさんの曲と帯のまま届いた。"""
    D, item = draft_case
    from app.api import production_asset_routes as P
    item['title'] = 'VSL｜エンジェル投資家養成講座（バフェ犬さんインタビュー）'
    item['timeline']['sequence']['tracks'] += [
        dict(type='audio', clips=[dict(id='m', asset_id='song', role='bgm', timeline_start=45, timeline_end=60)]),
        dict(type='video', clips=[dict(id='b', label='話題の帯', timeline_start=45, timeline_end=60)])]
    monkeypatch.setattr(P, '_read_assets', lambda _: [dict(id='song', filename='BGM Dog and Pony Show（Silent Partner）')])
    monkeypatch.setattr(D, 'tails', lambda *a: [])
    song, band = 'suya-youtube/曲 Dog and Pony Show', 'suya-youtube/左上の話題の帯'
    # 案件を結ぶ前でも、リンクで渡す時に止まる
    assert 'ほかの人の型' in D.deliver_work('asset', 'work', '初稿です')
    plan = D.start('asset', 'work', 'kosmos-invest', 'editor')
    assert set(plan['borrowed']) == {song, band}
    rows = {k: dict(clips=['v1'], refs=v['refs'], observed=k + 'の完成画面と元の収録を見比べた結果') for k, v in plan['checks'].items()}
    report = dict(checks=rows, sequence=plan['sequence'], revision=plan['revision'])
    words = '曲も帯もスヤさんのと同じにして'
    with pytest.raises(ValueError, match='ほかの人の型'):
        D.verify('asset', 'work', report)
    report['borrow'] = {song: words, band: words}
    with pytest.raises(ValueError, match='ほかの人の型'):   # 本人が言っていない言葉では通らない
        D.verify('asset', 'work', report)
    monkeypatch.setattr(V, 'fetch_messages', lambda _: [msg('q', 'human', words, 1)])
    report['borrow'].pop(band)
    with pytest.raises(ValueError, match='話題の帯'):   # 言われた物だけ
        D.verify('asset', 'work', report)
    report['borrow'][band] = words
    D.verify('asset', 'work', report)
    assert 'ほかの人の型' not in D.deliver_work('asset', 'work', '初稿です')
    # 一度渡した後の直しでも、混ざったら止まる
    with D.sources.database() as db:
        D.save('asset', 'work', db, dict(case='kosmos-invest', editor='editor', title='x', delivered=True, reviews={}, baseline={}))
    assert 'ほかの人の型' in D.deliver_work('asset', 'work', '直しました')


def test_own_style_is_free_for_its_owner_and_common_parts_are_free_for_all():
    from app.services import video_own_style as O
    seq = dict(tracks=[dict(clips=[dict(asset_id='a', timeline_start=0), dict(label='話題の帯', timeline_start=0),
                                   dict(text='質問', label='こすもすさんの質問', style=dict(font='kozuka-heavy'), timeline_start=0)])])
    assets = dict(a=dict(filename='BGM 冒頭 Typography Loop'))
    assert not O.borrowed('suya-youtube', seq, assets)
    assert len(O.borrowed('kosmos-invest', seq, assets)) == 2
    seq['tracks'][0]['clips'] = seq['tracks'][0]['clips'][2:]
    assert not O.borrowed('kosmos-invest', seq, assets)
