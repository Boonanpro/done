"""モノラルの音（中村さんの声の録音など）を書き出すと、左右それぞれ元の大きさで入る。

ffmpeg の標準の広げ方は左右を -3dB に下げ、エディターの再生（Web Audio は左右とも同じ大きさ）より
声だけ小さく、ステレオの BGM・効果音が相対的に大きく書き出されていた（2026-12-03）。"""
import json
import re
import subprocess
from pathlib import Path

import pytest

from app.api import production_asset_routes as r

AMP = 0.25


def _rms_per_channel(path: Path, start: float, dur: float) -> list[float]:
    out = subprocess.run(['ffmpeg', '-hide_banner', '-ss', str(start), '-t', str(dur), '-i', str(path), '-vn',
                          '-af', 'astats=measure_overall=none:measure_perchannel=RMS_level', '-f', 'null', '-'],
                         capture_output=True, text=True).stderr
    return [float(x) for x in re.findall(r'RMS level dB: (-?[\d.]+)', out)]


@pytest.fixture
def room(tmp_path, monkeypatch):
    monkeypatch.setattr(r, 'ASSET_ROOT', tmp_path)
    monkeypatch.setattr(r, '_append_job_event', lambda *a, **k: None)
    monkeypatch.setattr(r, '_native_export_canvas', lambda fmt: (64, 36))
    monkeypatch.setattr(r, '_add_generated_video_asset', lambda *a, **k: {'id': 'x'})
    monkeypatch.setattr(r, '_attach_output_asset', lambda *a, **k: None)
    monkeypatch.setattr(r, '_read_contents', lambda room_id: [])
    monkeypatch.setenv('DAN_EXPORT_DISABLE_NATIVE', '1')
    d = tmp_path / 'room'; d.mkdir()
    mono = d / 'voice.mp4'    # 映像つき・音はモノラル（iPhone 以外のカメラ・ピンマイクの録音の形）
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=gray:s=64x36:r=30:d=4',
                    '-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration=4,volume={AMP * 2}',
                    '-c:v', 'libx264', '-c:a', 'aac', '-b:a', '192k', '-ac', '1', '-shortest', str(mono)], check=True)
    stereo = d / 'bgm.m4a'
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                    f'sine=frequency=1000:sample_rate=48000:duration=4,volume={AMP * 2}',
                    '-ac', '2', '-c:a', 'aac', '-b:a', '192k', str(stereo)], check=True)
    assets = [{'id': 'v', 'kind': 'video', 'local_path': str(mono),
               'metadata': {'duration': 4, 'width': 64, 'height': 36, 'fps': 30, 'has_audio': True}},
              {'id': 'm', 'kind': 'audio', 'local_path': str(stereo), 'metadata': {'duration': 4, 'has_audio': True}}]
    (d / 'assets.json').write_text(json.dumps(assets))
    return d


def _job(room_dir, tmp_path, name, tracks):
    seq = {'format': '16:9', 'frame_rate': 30, 'tracks': tracks}
    out = tmp_path / name; out.mkdir()
    res = r._render_sequence_job('room', name, 'c', {'timeline': {'format': '16:9', 'sequence': seq}}, out)
    return Path(res['output_path'])


@pytest.mark.parametrize('single', [True, False])
def test_mono_voice_and_stereo_music_keep_their_levels(room, tmp_path, monkeypatch, single):
    if single:
        monkeypatch.setenv('DAN_EXPORT_SINGLE_PASS', '1')
    else:
        monkeypatch.setattr(r, '_EXPORT_CHUNK_MIN_CLIPS', 1)
        monkeypatch.setattr(r, '_EXPORT_WINDOW_SEC', 1.0)
    pic = [{'id': 'b', 'asset_id': 'v', 'timeline_start': 0, 'timeline_end': 3, 'source_start': 0, 'source_end': 3}]
    voice = [{'id': 'a', 'asset_id': 'v', 'timeline_start': 0, 'timeline_end': 1.5, 'source_start': 0, 'source_end': 1.5, 'volume': 1}]
    music = [{'id': 'm1', 'asset_id': 'm', 'timeline_start': 1.5, 'timeline_end': 3, 'source_start': 0, 'source_end': 1.5, 'volume': 1}]
    out = _job(room, tmp_path, 'single' if single else 'chunked',
               [{'id': 'pic', 'type': 'video', 'clips': pic},
                {'id': 'voice', 'type': 'audio', 'clips': voice},
                {'id': 'music', 'type': 'audio', 'clips': music}])
    want_v = _rms_per_channel(room / 'voice.mp4', 0.3, 0.9)[0]   # 元のモノラルの大きさ
    want_m = _rms_per_channel(room / 'bgm.m4a', 0.3, 0.9)        # 元のステレオの左右
    v = _rms_per_channel(out, 0.3, 0.9)
    m = _rms_per_channel(out, 1.8, 0.9)
    assert len(v) == len(m) == 2
    assert all(abs(x - want_v) < 0.3 for x in v), (v, want_v)    # 以前はモノラルの声だけ -3dB だった
    assert all(abs(x - y) < 0.3 for x, y in zip(m, want_m)), (m, want_m)


def test_video_own_mono_sound_without_audio_lane(room, tmp_path, monkeypatch):
    """音の段が無い時は映像のクリップ自身の音を鳴らす（別の書き出しの道）。そこも同じ大きさ。"""
    monkeypatch.setenv('DAN_EXPORT_SINGLE_PASS', '1')
    pic = [{'id': 'b', 'asset_id': 'v', 'timeline_start': 0, 'timeline_end': 2, 'source_start': 0, 'source_end': 2}]
    out = _job(room, tmp_path, 'own', [{'id': 'pic', 'type': 'video', 'clips': pic}])
    want = _rms_per_channel(room / 'voice.mp4', 0.3, 1.2)[0]
    lv = _rms_per_channel(out, 0.3, 1.2)
    assert len(lv) == 2 and all(abs(x - want) < 0.3 for x in lv), (lv, want)


def test_channel_count_probe(room):
    assert r._audio_channels(room / 'voice.mp4') == 1
    assert r._audio_channels(room / 'bgm.m4a') == 2
    assert r._to_stereo_filter(room / 'voice.mp4') == r.MONO_TO_STEREO
    assert r._to_stereo_filter(room / 'nothing.wav') == 'aformat=channel_layouts=stereo'
