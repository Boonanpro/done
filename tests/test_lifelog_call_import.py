"""A backed-up call belongs to its call time in the day's recording, only once."""
import subprocess
import time
import os
from pathlib import Path
import pytest


@pytest.mark.parametrize(('filename', 'expected'), [
    ('通話録音 テスト_261208_232400.m4a', ['2026-12-08/232400', '2026-12-08/232500']),
    ('LINE_20261208_235930.m4a', ['2026-12-08/235930', '2026-12-09/000030']),
])
def test_recording_on_timeline(tmp_path, filename, expected):
    src, audio = tmp_path / 'inbox', tmp_path / 'audio'
    src.mkdir()
    call = src / filename
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=460:duration=62',
                    '-c:a', 'aac', str(call)], check=True)
    past = time.time() - 300
    os.utime(call, (past, past))
    from scripts.import_call_recordings import scan
    for _ in range(2):
        scan(src, audio, tmp_path / 'state')
    clips = sorted(audio.glob('*/*.ogg'))
    assert [p.relative_to(audio).as_posix()[:17] for p in clips] == expected
    import numpy as np
    decoded = [np.frombuffer(subprocess.check_output(
        ['ffmpeg', '-v', 'error', '-i', str(p), '-ac', '1', '-ar', '16000', '-f', 'f32le', '-']), dtype='<f4') for p in clips]
    assert sum(map(len, decoded)) / 16000 == pytest.approx(62, abs=0.1)
    assert all(np.sqrt(np.mean(s*s)) > 0.05 for s in decoded)
    assert call.is_file()
