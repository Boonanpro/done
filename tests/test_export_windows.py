"""The Mac export (FFmpeg path): long timelines are drawn in windows and joined, frame-exact."""
import json
import subprocess
import numpy as np
import pytest
from pathlib import Path
from app.api import production_asset_routes as r

FPS = 30


def _frames(path: Path) -> np.ndarray:
    out = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-vf', 'scale=64:36,format=gray',
                          '-fps_mode', 'passthrough', '-f', 'rawvideo', '-'], capture_output=True, check=True).stdout
    return np.frombuffer(out, np.uint8).reshape(-1, 36, 64).astype(int)


@pytest.fixture
def room(tmp_path, monkeypatch):
    monkeypatch.setattr(r, 'ASSET_ROOT', tmp_path)
    monkeypatch.setattr(r, '_append_job_event', lambda *a, **k: None)
    d = tmp_path / 'room'; d.mkdir()
    src = d / 'src.mp4'   # a counter: every source frame has its own brightness
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'nullsrc=s=64x36:r={FPS}:d=4',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=4',
                    '-vf', 'geq=lum=40+N*1.5:cb=128:cr=128,format=yuv420p', '-color_range', 'tv', '-c:v', 'libx264', '-qp', '0', '-g', '1', '-c:a', 'aac', '-shortest', str(src)], check=True)
    png = d / 'red.png'
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=white:s=32x18', '-frames:v', '1', str(png)], check=True)
    assets = [{'id': 'v', 'kind': 'video', 'local_path': str(src), 'metadata': {'duration': 4, 'width': 64, 'height': 36, 'fps': 30, 'has_audio': True}},
              {'id': 'p', 'kind': 'image', 'local_path': str(png), 'metadata': {'width': 32, 'height': 18}}]
    (d / 'assets.json').write_text(json.dumps(assets))
    # Base cut into pieces whose ends are NOT on the frame grid, incl. a one-frame piece; an image
    # overlay and an audio lane on top. 0.0667 / 0.1 / 1.4333 mimic real editor timings.
    cuts = [0, 0.0667, 0.1, 1.4333, 1.4667, 2.5, 3.0]
    base = [{'id': f'b{i}', 'asset_id': 'v', 'timeline_start': a, 'timeline_end': b, 'source_start': a, 'source_end': b}
            for i, (a, b) in enumerate(zip(cuts, cuts[1:]))]
    aud = [{'id': f'a{i}', 'asset_id': 'v', 'timeline_start': c['timeline_start'], 'timeline_end': c['timeline_end'],
            'source_start': c['source_start'], 'source_end': c['source_end'], 'volume': 1} for i, c in enumerate(base)]
    over = [{'id': 'o', 'asset_id': 'p', 'kind': 'image', 'timeline_start': 1.1333, 'timeline_end': 1.3,
             'position': {'x': 0, 'y': 0, 'width': 0.5, 'height': 0.5}}]
    seq = {'format': '16:9', 'frame_rate': FPS, 'tracks': [
        {'id': 'pic', 'type': 'video', 'clips': base}, {'id': 'ov', 'type': 'video', 'clips': over},
        {'id': 'aud', 'type': 'audio', 'clips': aud}]}
    return {'timeline': {'format': '16:9', 'sequence': seq}}


def test_windowed_export_matches_single_pass_frame_for_frame(room, tmp_path, monkeypatch):
    monkeypatch.setattr(r, '_native_export_canvas', lambda fmt: (64, 36))
    monkeypatch.setattr(r, '_add_generated_video_asset', lambda *a, **k: {'id': 'x'})
    monkeypatch.setattr(r, '_attach_output_asset', lambda *a, **k: None)
    monkeypatch.setattr(r, '_read_contents', lambda room_id: [])
    seq = room['timeline']['sequence']
    monkeypatch.setattr(r, '_EXPORT_CHUNK_MIN_CLIPS', 1)
    monkeypatch.setattr(r, '_EXPORT_WINDOW_SEC', 1.0)
    windows = r._export_windows(seq, room)
    assert windows == [(0.0, 43 / FPS), (43 / FPS, 2.5), (2.5, 3.0)]   # never inside the overlay (1.13-1.3)
    (tmp_path / 'w').mkdir(); (tmp_path / 's').mkdir()
    chunked = r._render_sequence_job('room', 'w', 'c', room, tmp_path / 'w')
    monkeypatch.setenv('DAN_EXPORT_SINGLE_PASS', '1')
    single = r._render_sequence_job('room', 's', 'c', room, tmp_path / 's')
    a, b = _frames(Path(chunked['output_path'])), _frames(Path(single['output_path']))
    assert len(a) == len(b) == 90                           # 3 s at 30 fps, the one-frame piece included
    assert np.abs(a - b).max() <= 2
    # frame k shows source frame k (the base is a straight run of the source), overlay on 34..38
    src = _frames(tmp_path / 'room' / 'src.mp4')[:90]
    lower = np.abs(a[:, 20:, :] - src[:, 20:, :]).mean((1, 2))
    assert lower.max() < 2, np.nonzero(lower >= 2)
    lit = [k for k in range(90) if a[k, :9, :16].mean() > 200]
    assert lit == list(range(34, 39))
    snd = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a', '-show_entries', 'stream=codec_name',
                          '-of', 'csv=p=0', chunked['output_path']], capture_output=True, text=True).stdout.strip()
    assert snd == 'aac'


def _png_gray(path) -> np.ndarray:
    out = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-vf', 'scale=64:36,format=gray',
                          '-f', 'rawvideo', '-'], capture_output=True, check=True).stdout
    return np.frombuffer(out, np.uint8).reshape(36, 64).astype(int)


def _with_pip(room):
    """A video picture-in-picture that starts before the frames looked at (source 2 s ahead)."""
    seq = room['timeline']['sequence']
    pip = {'id': 'pip', 'asset_id': 'v', 'composition': 'pip', 'timeline_start': 0.2, 'timeline_end': 2.9,
           'source_start': 0.9, 'source_end': 3.6, 'position': {'x': 0.5, 'y': 0.5, 'width': 0.5, 'height': 0.5}}
    seq['tracks'].insert(1, {'id': 'pip', 'type': 'video', 'clips': [pip]})
    return room


def test_frame_and_range_render_match_the_whole_export(room, tmp_path, monkeypatch):
    """render_frame on the Mac and watch_render's range export draw only their frames, and each
    frame is the whole export's frame (sources, overlays and a PiP cut mid-clip re-based)."""
    from app.services import sequence_window as sw
    monkeypatch.setenv('DAN_EXPORT_DISABLE_NATIVE', '1')
    monkeypatch.setattr(r, '_native_export_canvas', lambda fmt: (64, 36))
    registered = []
    monkeypatch.setattr(r, '_add_generated_video_asset', lambda *a, **k: registered.append(a) or {'id': 'x'})
    monkeypatch.setattr(r, '_attach_output_asset', lambda *a, **k: None)
    monkeypatch.setattr(r, '_read_contents', lambda room_id: [])
    room = _with_pip(room)
    seq = room['timeline']['sequence']
    (tmp_path / 's').mkdir()
    monkeypatch.setenv('DAN_EXPORT_SINGLE_PASS', '1')
    whole = _frames(Path(r._render_sequence_job('room', 's', 'c', room, tmp_path / 's')['output_path']))
    times = [0.05, 0.6, 1.15, 1.2, 1.45, 2.0, 2.95]
    res = sw.render_frames('room', seq, times, tmp_path / 'frames')
    assert res['ok'], res
    for t, png in zip(times, res['paths']):
        k = sw.frame_of(t, FPS)
        diffs = [np.abs(_png_gray(png) - whole[j]).mean() for j in (k - 1, k, k + 1) if 0 <= j < len(whole)]
        assert np.abs(_png_gray(png) - whole[k]).mean() < 1.5, (t, diffs)
    assert not list((tmp_path / 'frames').glob('*.txt'))   # no scratch left next to the frames
    (tmp_path / 'g').mkdir()
    registered.clear()
    ranged = dict(room, export_ranges=[[0.5, 1.5], [2.0, 2.5]], no_register=True)
    out = r._render_sequence_job('room', 'g', 'c', ranged, tmp_path / 'g')
    got = _frames(Path(out['output_path']))
    assert len(got) == 30 + 15 and not registered
    want = np.concatenate([whole[15:45], whole[60:75]])
    assert np.abs(got - want).mean((1, 2)).max() < 2


def test_cut_caption_keeps_its_animation_phase():
    """A caption cut by a window keeps its own span; its first drawing sits on the export's grid."""
    from app.services import sequence_window as sw
    seq = {'frame_rate': 30, 'tracks': [{'type': 'caption', 'clips': [
        {'id': 'c', 'text': 'x', 'timeline_start': 1.0, 'timeline_end': 4.0, 'style': {'animation': 'pop'}}]}]}
    cut = sw.trim_sequence(seq, {}, 60, 61, 30.0)['tracks'][0]['clips'][0]
    assert cut['_caption_span'] == [1.0, 4.0]
    assert cut['timeline_start'] == 0 and abs(cut['timeline_end'] - 1 / 30) < 1e-9
    # export: drawing i (shown from 1.0 + i/20 - half a frame) at frame 60 (2.0 s) is i = 20
    assert abs(cut['_caption_sample'][0] - 2.0) < 1e-9 and abs(cut['_caption_at']) < 1e-9
    untouched = sw.trim_sequence(seq, {}, 0, 150, 30.0)['tracks'][0]['clips'][0]
    assert '_caption_span' not in untouched and untouched['timeline_start'] == 1.0


def test_windowed_export_with_crossing_overlay_and_subframe_gap(room, tmp_path, monkeypatch):
    monkeypatch.setattr(r, '_native_export_canvas', lambda fmt: (64, 36))
    monkeypatch.setattr(r, '_EXPORT_CHUNK_MIN_CLIPS', 1)
    monkeypatch.setattr(r, '_EXPORT_WINDOW_SEC', 1)
    room = _with_pip(room)
    room['no_register'] = True
    seq = room['timeline']['sequence']
    seq['tracks'][0]['clips'][3]['timeline_start'] += 0.002
    assert len(r._export_windows(seq, room)) > 1
    outputs = []
    for path in (tmp_path / 'windowed', tmp_path / 'single'):
        path.mkdir()
        output = r._render_sequence_job('room', path.name, 'c', room, path)
        outputs.append(_frames(Path(output['output_path'])))
        monkeypatch.setenv('DAN_EXPORT_SINGLE_PASS', '1')
    assert outputs[0].shape == outputs[1].shape == (90, 36, 64)
    assert np.abs(outputs[0] - outputs[1]).mean((1, 2)).max() < 2


def test_whole_caption_in_later_window_uses_original_word_clock():
    from app.services.sequence_window import trim_sequence
    clip = {'text': '前半後半', 'timeline_start': 62, 'timeline_end': 65,
            'words': [{'text': '前半', 'start': 62}, {'text': '後半', 'start': 63.5}]}
    seq = {'tracks': [{'type': 'caption', 'clips': [clip]}]}
    local = trim_sequence(seq, {}, 60 * FPS, 70 * FPS, FPS)['tracks'][0]['clips'][0]
    assert local['_caption_span'] == [62, 65]
    assert local['_caption_sample'] == [62, 65]
    assert local['_caption_at'] == 2
    assert local['words'] == clip['words']


def test_export_gap_overlap_and_empty_window(room, tmp_path, monkeypatch):
    """No closing up the gap, promoting the overlay to base, or counting overlapping frames twice."""
    monkeypatch.setattr(r, '_native_export_canvas', lambda fmt: (64, 36))
    monkeypatch.setattr(r, '_EXPORT_CHUNK_MIN_CLIPS', 1)
    monkeypatch.setattr(r, '_EXPORT_WINDOW_SEC', 0.4)
    room['no_register'] = True
    seq = room['timeline']['sequence']
    def clip(a, b, src):
        return dict(asset_id='v', id=str(a), timeline_start=a/FPS, timeline_end=b/FPS,
                    source_start=src/FPS, source_end=(src+b-a)/FPS)
    seq['tracks'][0]['clips'] = [clip(0, 12, 0), clip(13, 22, 13), clip(55, 90, 55), clip(65, 71, 5)]
    assert len(r._export_windows(seq, room)) >= 4
    result = r._render_sequence_job('room', 'holes', 'c', room, tmp_path)
    actual = _frames(Path(result['output_path']))
    expected = _frames(tmp_path / 'room' / 'src.mp4')[:90].copy()
    expected[12] = expected[11]
    expected[22:55] = 0
    expected[65:71] = expected[5:11]
    assert len(actual) == 90
    assert np.abs(actual[:, 21:] - expected[:, 21:]).mean((1, 2)).max() < 2
    assert np.flatnonzero(actual[:, :9, :16].mean((1, 2)) > 200).tolist() == list(range(34, 39))


def test_darwin_session_unavailable_uses_x264(room, tmp_path, monkeypatch):
    monkeypatch.setattr(r, '_native_export_canvas', lambda fmt: (320, 180))
    from app.services import metal_export
    def unavailable(*args):
        raise RuntimeError("Metal device unavailable")
    monkeypatch.setattr(metal_export, 'render', unavailable)
    monkeypatch.setattr(r, '_use_videotoolbox', lambda *args: True)
    monkeypatch.setattr(r, '_EXPORT_CHUNK_MIN_CLIPS', 1)
    monkeypatch.setattr(r, '_EXPORT_WINDOW_SEC', 1)
    run = r._run_picture_export
    software = set()
    def fail_one_session(cmd, out, flags, timeout):
        if 'h264_videotoolbox' in cmd:
            if out.stem == 'v001':
                raise subprocess.CalledProcessError(1, cmd, stderr='cannot open encoder')
            return
        assert 'libx264' in cmd
        software.add(out.stem)
        run(cmd, out, flags, timeout)
    monkeypatch.setattr(r, '_run_picture_export', fail_one_session)
    result = r._render_sequence_job('room', 'fallback', 'c', dict(room, no_register=True), tmp_path)
    assert software == {'v000', 'v001', 'v002'}
    assert len(_frames(Path(result['output_path']))) == 90


def test_dense_export_and_fractional_fps():
    fps = 29.97
    seq = {'format': '16:9', 'frame_rate': fps, 'tracks': [
        {'type': 'video', 'clips': [
            {'asset_id': 'a', 'timeline_start': 0, 'timeline_end': 65.3},
            {'asset_id': 'b', 'timeline_start': 65.35, 'timeline_end': 137.91}]},
        {'type': 'video', 'clips': [
            {'region': {'x': 0}, 'timeline_start': i / 5, 'timeline_end': i / 5 + 0.5}
            for i in range(100)]}]}
    windows = r._export_windows(seq, {})
    assert len(windows) > 10
    assert windows[0][0] == 0
    assert all(b == c for (_, b), (c, _) in zip(windows, windows[1:]))
    assert all(0 < b-a <= 18 and abs(b*fps - round(b*fps)) < 1e-7 for a,b in windows)
    assert sum(round((b-a)*fps) for a,b in windows) == round(137.91*fps)


def test_cut_cannot_split_a_two_frame_hold(room, tmp_path, monkeypatch):
    """Keep the masked picture, including its overlay, through a two-frame edit gap."""
    monkeypatch.setattr(r, '_native_export_canvas', lambda fmt: (64, 36))
    monkeypatch.setattr(r, '_EXPORT_WINDOW_SEC', 1)
    seq = room['timeline']['sequence']
    base = seq['tracks'][0]['clips']
    base[:] = [dict(base[0], timeline_end=29/30, source_end=29/30),
               dict(base[-1], timeline_start=31/30, source_start=31/30)]
    seq['tracks'][1]['clips'][0].update(timeline_start=0, timeline_end=29/30)
    windows = r._export_windows(seq, room)
    assert windows[0][1] == 31/30
    original = json.dumps(seq)
    output = r._render_sequence_job('room', 'tiny', 'c', dict(room, no_register=True), tmp_path)
    assert json.dumps(seq) == original
    got = _frames(Path(output['output_path']))
    assert len(got) == 90
    assert np.flatnonzero(got[:, :9, :16].mean((1, 2)) > 200).tolist() == list(range(31))
    assert np.abs(got[31:, 21:] - _frames(tmp_path / 'room/src.mp4')[31:90, 21:]).mean((1, 2)).max() < 2


def test_keep_motion_and_retiming_whole_if_they_fit(monkeypatch):
    monkeypatch.setattr(r, '_EXPORT_CHUNK_MIN_CLIPS', 1)
    seq = {'format': '16:9', 'frame_rate': 30, 'tracks': [
        {'type': 'video', 'clips': [
            {'asset_id': 'v', 'timeline_start': i, 'timeline_end': i+12}
            for i in range(0, 48, 12)]},
        {'type': 'video', 'clips': [
            {'asset_id': 'v2', 'timeline_start': 9, 'timeline_end': 16, 'speed': .4},
            {'asset_id': 'v3', 'timeline_start': 19, 'timeline_end': 31,
             'transform_keys': [{'t': 0}, {'t': 5}]}]}]}
    windows = r._export_windows(seq, {})
    assert windows[0][0] == 0 and windows[-1][1] == 48
    assert all(0 < end-start <= 18 for start, end in windows)
    for left, right in [(9, 16), (19, 31)]:
        assert any(start <= left and right <= end for start, end in windows)


def test_caption_half_frame_does_not_depend_on_window_origin(room, tmp_path, monkeypatch):
    from PIL import Image
    def render_caps(clips, width, height, folder, fps):
        seq = folder / "caption"
        seq.mkdir()
        for index in range(6):
            Image.new("RGBA", (width, height), "white" if index < 2 else "red").save(seq / f"{index:05d}.png")
        return [dict(kind="anim", seq_dir=seq, fps=20, start=c["timeline_start"],
                     end=c["timeline_end"]) for c in clips]
    monkeypatch.setattr(r, "_render_caption_overlays", render_caps)
    for start in (4, 5, 6):
        clip = dict(text="A", timeline_start=(start + .5) / FPS, timeline_end=(start + 9) / FPS)
        seq = dict(room["timeline"]["sequence"], duration=1, tracks=[
            dict(type="video", clips=[dict(asset_id="v", timeline_start=0, timeline_end=1,
                                           source_start=0, source_end=1)]),
            dict(type="caption", clips=[clip])])
        folder = tmp_path / str(start)
        folder.mkdir()
        out = folder / "out.mp4"
        r._render_sequence_pass("room", "caption", dict(timeline=dict(sequence=seq)), folder,
                                out, video_only=True, segment=True, hardware=False)
        assert np.flatnonzero(_frames(out).mean((1, 2)) > 200).tolist() == list(range(start, start + 3))


def test_caption_page_recovers_during_dashboard_restart(monkeypatch):
    from scripts import render_caption_pngs as png
    from unittest.mock import Mock
    error = pytest.importorskip("playwright.sync_api").Error
    monkeypatch.setattr(png.time, "sleep", lambda seconds: None)
    page = Mock()
    page.goto.side_effect = [error("net::ERR_CONNECTION_REFUSED"), Mock(status=503), Mock(status=200)]
    png.open_caption_page(page, "http://127.0.0.1:3000")
    assert page.goto.call_count == 3
    page.goto.side_effect = error("net::ERR_CONNECTION_REFUSED")
    with pytest.raises(error):
        png.open_caption_page(page, "http://127.0.0.1:3000")
    assert page.goto.call_count == 8


def test_window_boundary_does_not_restart_fractional_source_clock(room, tmp_path, monkeypatch):
    monkeypatch.setattr(r, "_native_export_canvas", lambda fmt: (64, 36))
    monkeypatch.setattr(r, "_EXPORT_CHUNK_MIN_CLIPS", 1)
    monkeypatch.setattr(r, "_EXPORT_WINDOW_SEC", 7.6)
    src = tmp_path / "room" / "src.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "nullsrc=s=64x36:r=60000/1001:d=60,geq=lum='20+mod(N*73,200)':cb=128:cr=128",
                    "-c:v", "libx264", "-g", "30", str(src)], check=True)
    assets = tmp_path / "room" / "assets.json"
    data = json.loads(assets.read_text())
    data[0]["metadata"].update(duration=60, has_audio=False, fps=60000/1001)
    assets.write_text(json.dumps(data))
    seq = dict(format="16:9", frame_rate=FPS, tracks=[dict(type="video", clips=[
        dict(asset_id="v", timeline_start=0, timeline_end=11, source_start=47+19/30, source_end=58+19/30)])])
    ins = dict(no_register=True, timeline=dict(sequence=seq))
    result = r._render_sequence_job("room", "parts", "c", ins, tmp_path)
    monkeypatch.setenv("DAN_EXPORT_SINGLE_PASS", "1")
    single = r._render_sequence_job("room", "single", "c", ins, tmp_path)
    a, b = (_frames(Path(o["output_path"])).mean((1, 2)) for o in (result, single))
    assert np.max(np.abs(a - b)) < 3
