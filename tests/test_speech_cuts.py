"""語尾の切り方と点検。2026-12-29 スヤさん6本目「ノンストレスすぎて」の「て」が落ちた。"""
import json
import os
from pathlib import Path

import numpy as np
import pytest

from app.services import speech_cuts as S, video_first_draft as D

BAD = Path.home() / 'dan-workspace/suya-interview-kata/語尾_失敗例_1229'


def sound(*parts, seconds=14):
    """小さい部屋の音の上に、(始まり, 終わり) の声を置く。"""
    rng = np.random.default_rng(1)
    x = rng.normal(0, .0005, int(seconds * S.RATE)).astype(np.float32)
    for a, b in parts:
        t = np.arange(int(a * S.RATE), int(b * S.RATE))
        x[t] += (.2 * np.sin(2 * np.pi * 150 * t / S.RATE)).astype(np.float32)
    return x


def test_a_short_dip_is_not_the_end():
    x = sound((5, 6), (6.07, 6.3))           # 「すぎ」「て」の間が一瞬静か
    assert S.speech_end(x, 6.0) == pytest.approx(6.3 + S.TAIL, abs=.03)


def test_the_next_word_is_kept_out():
    x = sound((5, 6.3), (6.35, 8))           # 声が消えないうちに次の言葉が来る
    assert 6.27 <= S.speech_end(x, 6.2, 6.35) <= 6.36


def test_a_late_transcript_does_not_leave_dead_air():
    assert S.speech_end(sound((5, 6)), 6.3) == pytest.approx(6 + S.TAIL, abs=.03)


def test_lost_words_and_phrases():
    assert S.lost('いいと', 'いいと思うかな') == ('いいと', '思うかな')
    assert S.lost('ありだと思います', 'ありだと思うね')[1] == 'うね'     # 機械が足した続きは切った声に数えない
    assert S.inside_phrase('ノンストレス', 'すぎてというか')
    assert S.inside_phrase('クロードのオーパスが良', 'いみたいな')
    assert not S.inside_phrase('同じようなものが', '出てくる')


def seq(*clips):
    return {'tracks': [{'type': 'audio', 'clips': [
        dict(id=i, asset_id=a, timeline_start=t, timeline_end=t + e - s, source_start=s, source_end=e) for i, a, t, s, e in clips]}]}


ASSETS = {'cam': {'id': 'cam', 'kind': 'video'}, 'song': {'id': 'song', 'kind': 'audio', 'metadata': {'duration': 200}}}


def test_only_real_cuts_in_speech_are_compared():
    rows = S.joins(seq(('a', 'cam', 0, 0, 2), ('b', 'cam', 2, 2, 4), ('c', 'cam', 4, 6, 8), ('m', 'song', 9, 0, 5)), ASSETS)
    assert [r['clip'] for r in rows] == ['b', 'c']


def test_a_cut_tail_is_found_and_the_answer_is_kept(monkeypatch, tmp_path):
    x = sound((5, 6), (6.05, 6.3))
    heard = []
    monkeypatch.setattr(S, 'load', lambda path: x)
    hear = lambda part: heard.append(1) or ('良く' if len(part) < 4.1 * S.RATE else '良くて')
    path = tmp_path / 'cam.mp4'; path.write_bytes(b'0')
    find = lambda s: S.find(s, ASSETS, lambda a: path, hear, tmp_path / 'c.json')
    row, = find(seq(('a', 'cam', 0, 0, 6.03)))
    assert row['clip'] == 'a' and row['fix'] == pytest.approx(6.3 + S.TAIL, abs=.03)
    n = len(heard)
    assert find(seq(('a', 'cam', 0, 0, 6.03))) == [row] and len(heard) == n
    assert find(seq(('a', 'cam', 0, 0, row['fix']))) == []


def test_every_remaining_tail_needs_its_own_reason():
    rows = [dict(clip=i, at=1, end=1, fix=1.3, kind='言葉', before='良く', after='て') for i in 'ab']
    with pytest.raises(ValueError, match='2か所'):
        D.check_tails(rows, {})
    with pytest.raises(ValueError, match='同じ文'):
        D.check_tails(rows, {'tails': {i: '相づちなので外した所です' for i in 'ab'}})
    D.check_tails(rows, {'tails': {'a': '直後の「はい」は聞き手の相づち', 'b': '直後の「えーと」は言いよどみ'}})


@pytest.mark.skipif(not (BAD / '一覧.json').is_file() or not os.path.exists(S.WORKER_PYTHON), reason='失敗例か聞き取りの環境が無い')
def test_the_ten_real_failures_are_found():
    hear = S.Listener()
    try:
        for row in json.loads((BAD / '一覧.json').read_text(encoding='utf-8')):
            got = S.examine(S.load(BAD / row['file']), row['end'], row['start'], hear)
            assert bool(got) == row['bad'], (row, got)
    finally:
        hear.close()
