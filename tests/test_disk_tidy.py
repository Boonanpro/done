"""scripts/disk_tidy.py の決め方を、作り物の作業場所で確かめる（本物のファイルには触らない）。"""
import importlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

OLD = time.time() - 10 * 86400


def _file(p: Path, size=6_000_000, mtime=OLD, text=None):
    p.parent.mkdir(parents=True, exist_ok=True)
    if text is not None:
        p.write_text(text, encoding='utf-8')
    else:
        with open(p, 'wb') as f:
            f.write(os.urandom(1024) * (size // 1024))
    os.utime(p, (mtime, mtime))
    return p


@pytest.fixture
def dt(tmp_path, monkeypatch):
    ws, live, data = tmp_path / 'ws', tmp_path / 'live', tmp_path / 'data'
    (live / 'uploads/production-assets/room').mkdir(parents=True)
    ws.mkdir()
    monkeypatch.setenv('DAN_WORKSPACE', str(ws))
    monkeypatch.setenv('DAN_LIVE_TREE', str(live))
    monkeypatch.setenv('DISK_TIDY_DATA', str(data))
    import disk_tidy
    m = importlib.reload(disk_tidy)
    monkeypatch.setattr(m, 'open_paths', lambda: set())
    return m, ws, live, data


def _plan(m):
    plan = m.Plan()
    m.plan_media(plan, set(), m.protected_paths(), m.load_clients(), m.ledger_archived())
    return {Path(i['path']).name: i for i in plan.items}, plan


def test_old_versions_go_latest_and_used_stay(dt):
    m, ws, live, _ = dt
    out = ws / 'fukurou-clients/nakamura/edit/out'
    for v in (1, 2, 3):
        _file(out / f'full_v{v}.mp4')
    _file(out / 'full_v1_freeze.mp4')                 # 書き出しの途中
    _file(out / 'full_v2_x108.mp4')                   # v2 の派生（v3 がある）
    used = _file(out / 'full_v0.mp4')                 # エディターの作品が使っている
    (live / 'uploads/production-assets/room/assets.json').write_text(json.dumps([{'path': str(used)}]))
    _file(ws / 'fukurou-clients/nakamura/edit/make_v3.py', text="src='full_v1.mp4'", mtime=time.time() - 5 * 86400)   # 後から作った記録が v1 を使う
    items, _ = _plan(m)
    assert 'full_v3.mp4' not in items                 # いちばん新しい版は残る
    assert 'full_v0.mp4' not in items                 # 作品が使う物は残る
    assert items['full_v2.mp4']['kind'] == 'versions'
    assert items['full_v2_x108.mp4']['kind'] == 'versions'
    assert items['full_v1_freeze.mp4']['kind'] == 'scratch'
    assert 'full_v1.mp4' not in items                 # 後の版の記録が使っているので残る（記録の時刻が新しい）


def test_recent_versions_and_scratch_stay(dt):
    m, ws, _, _ = dt
    d = ws / 'pornanti_x/edit'
    _file(d / 'cut_v1.mp4', mtime=time.time() - 3 * 86400)    # 7日たっていない
    _file(d / 'cut_v2.mp4')
    _file(d / '_tmp_audio.wav', mtime=time.time() - 3600)      # 2日たっていない
    _file(d / '_mix.wav')
    items, _ = _plan(m)
    assert 'cut_v1.mp4' not in items and '_tmp_audio.wav' not in items
    assert items['_mix.wav']['kind'] == 'scratch'


def test_version_dirs_only_media_and_not_code(dt):
    m, ws, _, _ = dt
    _file(ws / 'proj/edit/v5/out_v5.mp4')
    _file(ws / 'proj/edit/v6/out_v6.mp4')
    _file(ws / 'proj/fixtures/v1/data.json', text='{}')
    _file(ws / 'proj/fixtures/v2/data.json', text='{}')
    for d in ('edit/v5', 'edit/v6', 'fixtures/v1', 'fixtures/v2'):
        os.utime(ws / 'proj' / d, (OLD, OLD))
    items, _ = _plan(m)
    assert items['v5']['kind'] == 'versions'
    assert 'v1' not in items                          # コードの v1/v2 は触らない
    # 新しい版の記録が ../v5/ を使っていれば残す
    _file(ws / 'proj/edit/v6/render.py', text="V='../v5/out_v5.mp4'", mtime=time.time())
    items, _ = _plan(m)
    assert 'v5' not in items


def test_repository_copies_are_skipped(dt):
    m, ws, _, _ = dt
    _file(ws / 'copy/done/AGENTS.md', text='x')
    _file(ws / 'copy/done/scripts/out_v1.mp4')
    _file(ws / 'copy/done/scripts/out_v2.mp4')
    items, _ = _plan(m)
    assert 'out_v1.mp4' not in items


def test_originals_and_deliveries_are_copied_never_deleted_first(dt, tmp_path, monkeypatch):
    m, ws, _, data = dt
    cam = _file(ws / 'fukurou-clients/xenomagic/shoot-20261107/C0291.MP4')
    phone = _file(ws / 'fukurou-clients/nakamura/take1-20261104/IMG_1282.MOV')
    sent = _file(ws / 'fukurou-clients/nakamura/send/LINE特典動画_編集版.mp4')
    other = _file(ws / 'someone/raw/C0001.MP4')       # お客さんの対応が無い
    items, plan = _plan(m)
    assert items['C0291.MP4']['dest'] == '案件/スヤさん/2026-11-07_撮影/カメラ/C0291.MP4'
    assert items['IMG_1282.MOV']['dest'] == '案件/中村さん/2026-11-04_撮影/スマホ/IMG_1282.MOV'
    assert items['LINE特典動画_編集版.mp4']['dest'].startswith('案件/中村さん/') and '_納品/' in items['LINE特典動画_編集版.mp4']['dest']
    assert 'C0001.MP4' not in items
    assert all(i['kind'] == 'archive' for i in plan.items)
    nas = tmp_path / 'nas'
    (nas / '案件').mkdir(parents=True)
    monkeypatch.setattr(m, 'nas_root', lambda: nas)
    res = m.execute(plan)
    assert res['failed'] == 0 and res['freed'] == 0           # 写すだけで、Mac の物は消さない
    assert cam.exists() and phone.exists() and sent.exists() and other.exists()
    assert (nas / '案件/スヤさん/2026-11-07_撮影/カメラ/C0291.MP4').stat().st_size == cam.stat().st_size
    assert not list(nas.rglob('*.partial'))
    # 写して14日たつまでは Mac の物を消す候補にしない
    items, _ = _plan(m)
    assert 'C0291.MP4' not in items
    # 14日たった（記録の時刻と更新時刻を戻す）→ Mac の物を消す。NASの写しは残る
    lines = [json.loads(l) for l in open(data / 'ledger.jsonl', encoding='utf-8')]
    for r in lines:
        r['t'] -= 15 * 86400
    (data / 'ledger.jsonl').write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in lines) + '\n', encoding='utf-8')
    old = time.time() - 20 * 86400
    os.utime(cam, (old, old))
    items, plan = _plan(m)
    assert items['C0291.MP4']['kind'] == 'archived-local'
    m.execute(plan)
    assert not cam.exists()
    assert (nas / '案件/スヤさん/2026-11-07_撮影/カメラ/C0291.MP4').exists()


def test_archive_refuses_when_copy_differs(dt, tmp_path, monkeypatch):
    m, ws, _, _ = dt
    src = _file(ws / 'fukurou-clients/xenomagic/shoot-20261107/C0300.MP4')
    nas = tmp_path / 'nas'
    (nas / '案件').mkdir(parents=True)
    real = m.sha256
    calls = {'n': 0}

    def flaky(p):
        calls['n'] += 1
        return 'bad' if str(p).endswith('.partial') else real(p)
    monkeypatch.setattr(m, 'sha256', flaky)
    with pytest.raises(RuntimeError):
        m.archive_one(src, nas, '案件/スヤさん/2026-11-07_撮影/カメラ/C0300.MP4')
    assert src.exists() and not list(nas.rglob('C0300*'))


def test_low_space_wakes_once(dt, monkeypatch):
    m, _, _, data = dt
    woke = []
    monkeypatch.setitem(sys.modules, 'app.services.followups', type(sys)('f'))
    sys.modules['app.services.followups'].schedule_followup = lambda room, note, d, u=None: woke.append(note) or {'message': 'ok'}
    monkeypatch.setitem(sys.modules, 'app.services.owner', type(sys)('o'))
    sys.modules['app.services.owner'].resolve_owner_user_id = lambda: 'u'
    data.mkdir(parents=True, exist_ok=True)
    m.wake_dan('空きが少ない')
    m.wake_dan('空きが少ない')
    assert len(woke) == 1


def test_browser_caches_only_idle_profiles_and_keep_logins(dt, tmp_path, monkeypatch):
    m, ws, live, data = dt
    root = tmp_path / 'ai'
    monkeypatch.setattr(m, 'BROWSER_ROOT', root)
    monkeypatch.setattr(m, 'BROWSER_CACHE_MIN', 1)
    idle, busy, locked = (root / f'browser_data--{n}' for n in ('idle', 'busy', 'locked'))
    for prof in (idle, busy, locked):
        _file(prof / 'Default/Cache/Cache_Data/f', size=4096)
        _file(prof / 'Default/Cookies', size=2048)
    os.symlink('host-1', locked / 'SingletonLock')
    plan = m.Plan()
    m.plan_browser_caches(plan, ps=f'Chrome --user-data-dir={busy} --foo')
    assert [it['path'] for it in plan.items] == [str(idle / 'Default/Cache')]
    m.execute(plan)
    assert not (idle / 'Default/Cache').exists()
    assert (idle / 'Default/Cookies').exists()
    assert (busy / 'Default/Cache').exists() and (locked / 'Default/Cache').exists()


def test_chrome_parts_cache_goes_below_the_big_cache_minimum(dt, tmp_path, monkeypatch):
    """1つは小さくても数百個で9.5GBになる Chrome の部品の控えは、閉じたブラウザの分だけ消す。"""
    m, ws, live, data = dt
    root = tmp_path / 'ai'
    monkeypatch.setattr(m, 'BROWSER_ROOT', root)
    monkeypatch.setattr(m, 'BROWSER_PARTS_MIN', 1)
    idle, busy = (root / f'browser_data--{n}' for n in ('idle', 'busy'))
    for prof in (idle, busy):
        _file(prof / 'component_crx_cache/abc', size=4096)
        _file(prof / 'Default/Cookies', size=2048)
    plan = m.Plan()
    m.plan_browser_caches(plan, ps=f'Chrome --user-data-dir={busy} --foo')
    assert [it['path'] for it in plan.items] == [str(idle / 'component_crx_cache')]
    m.execute(plan)
    assert not (idle / 'component_crx_cache').exists() and (idle / 'Default/Cookies').exists()
    assert (busy / 'component_crx_cache').exists()


def test_generated_build_files_do_not_pin_worktrees(dt):
    """自動で作り直されるファイル（成果物の CSS の読み先など）だけが残っている作業場所は、片付けの邪魔をしない。"""
    for rel in ('frontend/src/app/artifact-sources.css', 'frontend/.next/cache/x', 'frontend/next-env.d.ts'):
        assert dt[0].IGNORED_OK.match(rel), rel
    assert not dt[0].IGNORED_OK.match('frontend/src/app/page.tsx')
    assert not dt[0].IGNORED_OK.match('notes.md')


def test_rebuildable_leftovers_do_not_pin_worktrees(dt):
    """直し終わった作業場所が、作り直せる物（アプリの組み立て・記録ファイル・写した vendor）だけで残り続けない。"""
    for rel in ('mobile/android/', 'mobile/android/app/debug.keystore', 'app/static/vendor/', 'logs/',
                'cli_runner_debug.log', 'codex_hook_bridge.log', 'dan_latency.log.1'):
        assert dt[0].IGNORED_OK.match(rel), rel
    for rel in ('.cache-npm/', '.test-avd/', '.cache-npm/_cacache/x'):
        assert dt[0].IGNORED_OK.match(rel), rel
    for rel in ('notes.md', 'catalog.py', 'mobile/app.json', 'cleared-check.png', 'app/static/vendor.js'):
        assert not dt[0].IGNORED_OK.match(rel), rel


def test_editor_media_copies_in_idle_dan_browsers(dt, tmp_path, monkeypatch):
    """閉じたダンのブラウザに残ったエディターの素材の写しは消す。ほかのサイトの保存物・開いているブラウザは触らない。"""
    m, ws, live, data = dt
    root = tmp_path / 'ai'
    monkeypatch.setattr(m, 'BROWSER_ROOT', root)
    monkeypatch.setattr(m, 'BROWSER_CACHE_MIN', 1)
    dan, other, busy = (root / f'browser_data--{n}' for n in ('dan', 'other', 'busy'))
    for prof, origin in ((dan, 'https_dan.paina.info_0'), (other, 'https_web.example.com_0'), (busy, 'https_dan.paina.info_0')):
        _file(prof / 'Default/File System/000/t/00/x', size=4096)
        _file(prof / 'Default/File System/Origins/000003.log', text=f'\x00ORIGIN:{origin}\x01000')
        _file(prof / 'Default/Cookies', size=2048)
    plan = m.Plan()
    m.plan_browser_caches(plan, ps=f'Chrome --user-data-dir={busy} --foo')
    assert [it['path'] for it in plan.items] == [str(dan / 'Default/File System')]
    m.execute(plan)
    assert not (dan / 'Default/File System').exists() and (dan / 'Default/Cookies').exists()
    assert (other / 'Default/File System').exists() and (busy / 'Default/File System').exists()


def test_stalled_export_parts_go_running_ones_stay(dt):
    m, ws, live, data = dt
    jobs = live / 'uploads/production-assets/room/jobs'
    old = _file(jobs / 'a_export/a_export_parts/v000.mp4')
    fresh = _file(jobs / 'b_export/b_export_parts/v000.mp4', mtime=time.time())
    final = _file(jobs / 'c_export/c_export_sequence.mp4')
    os.utime(old.parent, (OLD, OLD))
    plan = m.Plan()
    m.plan_export_parts(plan, set())
    assert [it['path'] for it in plan.items] == [str(old.parent)]
    plan = m.Plan()
    m.plan_export_parts(plan, {str(old)})
    assert plan.items == []
    assert final.exists() and fresh.exists()


def _git(where, *args):
    import subprocess
    subprocess.run(['git', '-C', str(where), *args], check=True, capture_output=True)


def _repo_with_worktree(m, live, ws, name, old_days):
    _git(live, 'init', '-q', '-b', 'main')
    _git(live, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'base')
    _git(live, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
    wt = ws / name
    _git(live, 'worktree', 'add', '-q', '-b', f'dan/{name}', str(wt))
    return wt


def _age(p: Path, days):
    t = time.time() - days * 86400
    for r, ds, fs in os.walk(p):
        for n in ds + fs:
            os.utime(os.path.join(r, n), (t, t), follow_symlinks=False)
    os.utime(p, (t, t))


def test_stale_worktree_keeps_leftovers_in_branch_then_goes(dt, monkeypatch):
    """10日手が止まった作業場所は、書きかけと main に無い直しを分岐に残してから消す。新しい物は残す。"""
    m, ws, live, data = dt
    data.mkdir(parents=True, exist_ok=True)
    wt = _repo_with_worktree(m, live, ws, 'old-try', 12)
    _git(wt, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'unmerged')
    (wt / 'notes.md').write_text('書きかけ')
    old = time.time() - 12 * 86400
    monkeypatch.setattr(m, 'now', lambda: time.time())
    monkeypatch.setattr(m, 'newest_mtime', lambda p, depth=3: old)
    real_git = m.git
    def fake_git(where, *args, check=False):
        if args[:2] == ('log', '-1'):
            class R: stdout = str(int(old)); returncode = 0; stderr = ''
            return R()
        return real_git(where, *args, check=check)
    monkeypatch.setattr(m, 'git', fake_git)
    plan = m.Plan(); m.plan_worktrees(plan, set())
    items = {Path(i['path']).name: i for i in plan.items}
    assert 'old-try' in items and items['old-try']['save_branch'] == 'dan/old-try'
    monkeypatch.setattr(m, 'git', real_git)
    res = m.execute(plan)
    assert res['failed'] == 0 and not wt.exists()
    import subprocess
    show = subprocess.run(['git', '-C', str(live), 'show', 'dan/old-try:notes.md'], capture_output=True, text=True)
    assert show.stdout == '書きかけ'


def test_recent_unmerged_worktree_stays(dt, monkeypatch):
    m, ws, live, _ = dt
    wt = _repo_with_worktree(m, live, ws, 'new-try', 0)
    _git(wt, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'unmerged')
    (wt / 'notes.md').write_text('書きかけ')
    plan = m.Plan(); m.plan_worktrees(plan, set())
    assert not plan.items and wt.exists()


def test_stale_singleton_lock_does_not_pin_browser_caches(dt, tmp_path, monkeypatch):
    """落ちたブラウザの古い SingletonLock では「開いている」と見なさず控えを消す。生きている印・別の機械の印は残す。"""
    import socket, subprocess, sys as _sys
    m, ws, live, data = dt
    root = tmp_path / 'ai'
    monkeypatch.setattr(m, 'BROWSER_ROOT', root)
    monkeypatch.setattr(m, 'BROWSER_CACHE_MIN', 1)
    pr = subprocess.Popen([_sys.executable, '-c', 'pass']); pr.wait()
    host = socket.gethostname()
    stale, live_, other = (root / f'browser_data--{n}' for n in ('stale', 'live', 'other'))
    for prof in (stale, live_, other):
        _file(prof / 'Default/Cache/Cache_Data/f', size=4096)
    os.symlink(f'{host}-{pr.pid}', stale / 'SingletonLock')
    os.symlink(f'{host}-{os.getpid()}', live_ / 'SingletonLock')
    os.symlink(f'elsewhere-{pr.pid}', other / 'SingletonLock')
    plan = m.Plan()
    m.plan_browser_caches(plan, ps='')
    assert [it['path'] for it in plan.items] == [str(stale / 'Default/Cache')]


def test_big_logs_are_trimmed_to_their_tail(dt, tmp_path, monkeypatch):
    """書き続ける記録が大きくなったら、最後の部分だけ残してその場で縮める。小さい記録と他の場所の物は触らない。"""
    m = dt[0]
    monkeypatch.setattr(m, 'LOG_TRIM_OVER', 1000)
    monkeypatch.setattr(m, 'LOG_KEEP_BYTES', 100)
    home = tmp_path / 'home'
    big = home / '.dan/generations/gateway.log'
    big.parent.mkdir(parents=True)
    big.write_bytes(b'a' * 5000 + b'END' * 10)
    small = home / 'done/small.log'
    small.parent.mkdir(parents=True)
    small.write_bytes(b'x' * 500)
    other = home / 'done/uploads/huge.log'
    other.parent.mkdir(parents=True)
    other.write_bytes(b'y' * 5000)
    plan = m.Plan()
    m.plan_logs(plan, home)
    assert [Path(i['path']) for i in plan.items] == [big]
    res = m.execute(plan)
    assert res['done'] == 1 and res['failed'] == 0
    data = big.read_bytes()
    assert len(data) == 100 and data.endswith(b'END' * 10)
    assert small.stat().st_size == 500 and other.stat().st_size == 5000
