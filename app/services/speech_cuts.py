"""話し声の切り終わり: どこで切るかを決める関数と、切った後の全部のつなぎ目を元の録画と比べる点検。

2026-12-29 スヤさん6本目の本人の指摘「ノンストレスすぎて」の「て」が無い。公開版の279か所のうち少なくとも10か所で
語尾が切れていた。言葉の途中の小さな途切れを文の終わりと間違えて一律0.09秒足して切り、点検では字幕の文字だけを
読んで合格にしていた。字幕は元の文字起こしから作るので、声が欠けても文字は揃って見える。

切る時: speech_end() に「最後に残す言葉の終わり」と「次の言葉の始まり」を渡す。
点検: find() が、切れ目の後の元の録画に声が続いている所を拾い、切った声と続きまでの声を聞き取って比べる。
"""
from __future__ import annotations

import base64
import difflib
import hashlib
import json
import os
import re
import subprocess
import unicodedata
from functools import lru_cache
from pathlib import Path

import numpy as np

RATE = 16000
STEP = 160            # 10ミリ秒
ABOVE = 9             # 部屋の音よりこれだけ大きければ声（dB）
QUIET = 12            # 声が消えたとみなす長さ（10ミリ秒の数）。「すぎ・て」の間の途切れは約0.1秒
REACH = 1.0           # 切れ目の後ろを見る長さ（秒）
TAIL = .09            # 語尾の後ろに残す間（秒）
NEXT = .03            # 次の言葉がすぐ続く時、その手前に空ける秒数
LOUD = 6              # 消えるまでの間に、境目よりこれだけ大きい音（dB）が
LOUD_FOR = 8          # これだけ残っていれば、音の途中（10ミリ秒の数）
STRETCH = .10         # 切れ目の後も同じ音がこれだけ続けば、伸びている途中（秒）
WORKER = Path(__file__).resolve().parents[2] / 'scripts' / 'voice_whisper_worker.py'
WORKER_PYTHON = os.environ.get('DAN_VOICE_WHISPER_PYTHON', '/Users/mikihonda/whisper-mlx-venv/bin/python')


def load(path) -> np.ndarray:
    """録画や録音の声を 16kHz・1ch で読む。"""
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-vn', '-ac', '1', '-ar', str(RATE), '-f', 's16le', '-'],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768


def level(x, start, seconds) -> np.ndarray:
    a = max(0, int(start * RATE))
    part = x[a:a + int(seconds * RATE)]
    part = part[:len(part) // STEP * STEP].reshape(-1, STEP)
    if len(part) < 3:
        return np.full(len(part), -100.)
    loud = np.pad(10 * np.log10((part ** 2).mean(1) + 1e-10), 1, 'edge')   # 端を0で埋めると、静かな所が声に見える
    return np.convolve(loud, np.ones(3) / 3, 'valid')


def threshold(x, at) -> float:
    """その場面の部屋の音の大きさから決める、声かどうかの境目。"""
    near = level(x, at - 6, 12)
    return float(np.percentile(near, 5)) + ABOVE if len(near) else -100.


def fades(x, at, reach=REACH, quiet=QUIET):
    """at から後ろで声が消える時刻。reach 秒のうちに消えなければ None。"""
    on = level(x, at, reach + quiet / 100) > threshold(x, at)
    for j in range(max(1, len(on) - quiet + 1)):
        if not on[j:j + quiet].any():
            return at + j / 100
    return None


def speech_end(x, word_end, next_start=None) -> float:
    """残す最後の言葉の切り終わり。word_end は文字起こしの最後の言葉の終わり、next_start は使わない次の言葉の始まり。

    声が消えた所に TAIL を足す。消える前に次の言葉が来る時は、その間で一番静かな所。
    途中の途切れでは切らない。文字起こしの終わりが遅く、もう静かな時だけ、最後の音まで戻る。"""
    limit = next_start if next_start is not None and next_start > word_end else None
    end = fades(x, word_end)
    if end == word_end:
        on = np.flatnonzero(level(x, word_end - .5, .5) > threshold(x, word_end))
        end = word_end - .5 + (on[-1] + 1) / 100 if len(on) else word_end
    if end is not None and (limit is None or end <= limit + .05):
        end += TAIL
        return round(min(end, max(end - TAIL, limit - NEXT)) if limit else end, 3)
    if limit is None:
        limit = word_end + .3
    # 文字起こしの時刻は数十ミリ秒ずれるので、次の言葉の少し先まで谷を探す
    dip = level(x, word_end, limit - word_end + .06)
    return round(word_end + (int(dip.argmin()) / 100 if len(dip) else 0), 3)


def voiced(x, at) -> bool:
    part = x[max(0, int((at - .02) * RATE)):int((at + .02) * RATE)]
    if len(part) < 400:
        return False
    part = part - part.mean()
    r = np.correlate(part, part, 'full')[len(part) - 1:]
    return bool((r[40:230] / (r[0] + 1e-9)).max() > .5)


def stretch(x, at) -> float:
    """切れ目の後も、声の震えが途切れず続く長さ（秒）。"""
    on = level(x, at, .6) > threshold(x, at)
    n = 0
    while n < len(on) and on[n] and voiced(x, at + n / 100 + .005):
        n += 1
    return n / 100


def is_voice(asset, clips) -> bool:
    """話し声の素材か。曲と効果音は除く。撮影した映像の音か、別に録った長い音声から何度も切り出した物。"""
    if asset.get('kind') == 'video':
        return True
    seconds = float((asset.get('metadata') or {}).get('duration') or asset.get('duration') or 0)
    return seconds > 30 and len({round(c.get('source_start') or 0, 1) for c in clips}) >= 8


def joins(seq, assets) -> list[dict]:
    """声の段の切れ目。元の録画でそのまま続く所は数えない。"""
    lanes = [[c for c in t.get('clips', []) if c.get('asset_id')] for t in seq.get('tracks', []) if t.get('type') == 'audio']
    used: dict[str, list] = {}
    for lane in lanes:
        for c in lane:
            used.setdefault(c['asset_id'], []).append(c)
    voice = {k for k, v in used.items() if k in assets and is_voice(assets[k], v)}
    out = []
    for lane in lanes:
        lane = sorted((c for c in lane if c['asset_id'] in voice and (c.get('volume') is None or c['volume'] > 0)),
                      key=lambda c: c['timeline_start'])
        for i, c in enumerate(lane):
            n = lane[i + 1] if i + 1 < len(lane) else None
            if (n and n['asset_id'] == c['asset_id'] and abs(n['source_start'] - c['source_end']) < .03
                    and n['timeline_start'] - c['timeline_end'] < .05):
                continue
            out.append(dict(clip=c['id'], asset=c['asset_id'], at=c['timeline_end'], end=c['source_end'], start=c['source_start']))
    return out


def norm(text) -> str:
    return re.sub(r'[\W_]', '', unicodedata.normalize('NFKC', text or '')).lower()


def lost(now, full) -> tuple[str, str]:
    """続きまで聞いた文字を、切った所までと、その後ろに分ける。"""
    now, full = norm(now), norm(full)
    blocks = [b for b in difflib.SequenceMatcher(None, now, full, False).get_matching_blocks() if b.size]
    if not blocks:
        return '', full
    last = blocks[-1]
    # 切れた声には、機械が続きを作って足すことがある（「ありだと思」→「ありだと思います」）。合わない末尾は数えない
    cut = last.b + last.size
    return full[:cut], full[cut:]


@lru_cache(maxsize=1)
def _tokens():
    from janome.tokenizer import Tokenizer
    return Tokenizer()


def inside_phrase(before, after) -> bool:
    """before と after の境目が文節の途中か（「すぎ｜て」「良｜いみたいな」）。"""
    from app.services.timeline_captions import _bunsetsu
    if not before or not after:
        return False
    if after.startswith('すぎ'):      # 「ノンストレス｜すぎて」。名詞に付く「すぎる」は独立した言葉として分けられる
        return True
    at, pos = len(before), 0
    for row in _bunsetsu(before + after):
        if pos == at:
            return False
        pos += len(row[0])
        if pos > at:
            return True
    return False


class Listener:
    """この Mac の聞き取り（通話の小声と同じ部品）。"""

    def __init__(self):
        self.p = subprocess.Popen([WORKER_PYTHON, str(WORKER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, env={k: v for k, v in os.environ.items() if k != 'PYTHONPATH'})
        self._read()

    def _read(self):
        for line in self.p.stdout:
            if line.startswith('{'):
                return json.loads(line)
        raise RuntimeError('声の聞き取りが止まりました')

    def __call__(self, x) -> str:
        x = np.concatenate([x, np.zeros(RATE // 2, np.float32)])
        self.p.stdin.write(json.dumps({'id': 0, 'pcm': base64.b64encode(x.astype(np.float32).tobytes()).decode(),
                                       'options': {'temperature': 0.0}}) + '\n')
        self.p.stdin.flush()
        got = self._read()
        if got.get('error'):
            raise RuntimeError(got['error'])
        return ''.join(s['text'] for s in got['segments'])

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=20)


def examine(x, end, start, hear) -> dict | None:
    """1つの切れ目。語尾が欠けていれば、欠けた言葉と直す時刻。"""
    gone = fades(x, end)
    if gone is not None and gone - end < .05:
        return None
    if gone is None:             # はっきり消えなければ、次の話へ移る短い間（0.08秒）までを一続きとして比べる
        gone = fades(x, end, quiet=8)
    stop = gone + .06 if gone is not None else end + REACH
    piece = lambda a, b: x[max(0, int(a * RATE)):int(b * RATE)]
    head = max(start, end - 4) if end - start > 1.5 else end - 3
    before, after = lost(hear(piece(head, end)), hear(piece(head, stop)))
    held = stretch(x, end)
    tail = level(x, end, (gone if gone is not None else end + .3) - end) - threshold(x, end)
    ringing = len(tail) >= LOUD_FOR and np.sort(tail)[-LOUD_FOR:].min() >= LOUD
    row = dict(before=before[-14:], after=after[:14], fix=None if gone is None else round(gone + TAIL, 2))
    if after and (gone is not None or inside_phrase(before, after)):
        return dict(row, kind='言葉')
    # 聞き取りは欠けた語尾を補って書くことがある（「良く」→「良くて」）。文字が同じでも、音が残っていれば拾う
    if held >= STRETCH or (gone is not None and ringing):
        return dict(row, kind='音の途中')
    return None


def describe(row) -> str:
    at = f"{int(row['at'] // 60)}:{row['at'] % 60:05.2f}"
    where = f"source_end {row['end']:.2f} → {row['fix']:.2f}" if row['fix'] else '声が続いているので、次の言葉の手前まで（speech_end）'
    return f"{row['clip']} {at} {row['kind']}「{row['before']}｜{row['after']}」 {where}"


def find(seq, assets, path_of, hear=None, cache=None) -> list[dict]:
    """語尾が欠けている切れ目を全部返す。path_of(asset) は元の録画の場所。cache は聞き終えた切れ目の控え。"""
    rows, sound, own = [], {}, None
    try:
        known = json.loads(Path(cache).read_text(encoding='utf-8')) if cache else {}
    except (OSError, ValueError):
        known = {}
    rules = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:8]   # 測り方が変わったら聞き直す
    known = {k: v for k, v in known.items() if k.startswith(rules)}
    before = len(known)
    try:
        for j in joins(seq, assets):
            path = Path(path_of(assets[j['asset']]))
            stamp = path.stat()
            key = f"{rules}/{path.name}/{stamp.st_size}/{int(stamp.st_mtime)}/{j['start']:.2f}/{j['end']:.3f}"
            if key not in known:
                if path not in sound:
                    sound[path] = load(path)
                if hear is None:
                    hear = own = Listener()
                known[key] = examine(sound[path], j['end'], j['start'], hear)
            if known[key]:
                rows.append(dict(j, **known[key]))
    finally:
        if own:
            own.close()
        if cache and len(known) > before:
            cache = Path(cache)
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(f'.{os.getpid()}.tmp')
            tmp.write_text(json.dumps(known, ensure_ascii=False), encoding='utf-8')
            tmp.replace(cache)
    return rows
