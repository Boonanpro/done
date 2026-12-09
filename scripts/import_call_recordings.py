"""Import only files backed up to the owner's dedicated S25 call-recordings folder."""
from datetime import datetime, timedelta
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import lifelog

INBOX = Path.home() / '.dan/mnt/nas/dan-lifelog/S25通話'
EXTENSIONS = {'.m4a', '.aac', '.wav', '.ogg', '.mp3', '.mp4', '.3gp', '.amr', '.opus'}
STAMP = re.compile(r'(?<!\d)((?:20)?\d{6})[_ -](\d{6})(?!\d)')
FFMPEG = shutil.which('ffmpeg') or '/opt/homebrew/bin/ffmpeg'


def call_start(source):
    # Samsung includes the local start time in the filename. Accept the same
    # suffix for a manual LINE export. Backup/download time is not call time.
    matches = STAMP.findall(source.stem)
    if not matches:
        raise ValueError('call start missing from filename')
    day, clock = matches[-1]
    fmt = '%Y%m%d' if len(day) == 8 else '%y%m%d'
    return datetime.strptime(day + clock, fmt + '%H%M%S').replace(tzinfo=lifelog.JST)


def fingerprint(source):
    stat = source.stat()
    return stat.st_size, stat.st_mtime_ns


def import_file(source, audio, expected):
    start = call_start(source)
    audio.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=audio) as staging:
        stage = Path(staging)
        local = stage / ('input' + source.suffix)
        hasher = hashlib.sha256()
        with source.open('rb') as src, local.open('wb') as dst:
            for block in iter(lambda: src.read(1024 * 1024), b''):
                hasher.update(block)
                dst.write(block)
        if fingerprint(source) != expected or local.stat().st_size != expected[0]:
            raise OSError('recording still changing')
        digest = hasher.hexdigest()[:20]
        subprocess.run([
            FFMPEG, '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'file,pipe',
            '-format_whitelist', 'mov,mp4,m4a,3gp,3g2,mj2,aac,wav,ogg,mp3,amr', '-i', str(local),
            '-map', '0:a:0', '-vn', '-ac', '1', '-ar', '16000', '-c:a', 'libopus',
            '-f', 'segment', '-segment_time', '60', '-segment_list', 'segments.csv',
            '-reset_timestamps', '1', '%06d.ogg',
        ], cwd=stage, capture_output=True, check=True, timeout=3600)
        with (stage / 'segments.csv').open() as f:
            chunks = list(csv.reader(f))
        if not chunks:
            raise ValueError('empty recording')
        for name, offset, end in chunks:
            at = start + timedelta(seconds=round(float(offset), 1))
            target_dir = audio / at.strftime('%Y-%m-%d')
            target_dir.mkdir(exist_ok=True)
            target = target_dir / f'{at:%H%M%S}_{at.microsecond // 1000:03}_call_{digest}.ogg'
            try:
                os.link(stage / name, target)
            except FileExistsError:
                pass  # Retry after a partial import; same call time and content.


def scan(inbox, audio, state):
    if not inbox.is_dir():
        raise FileNotFoundError('call backup folder unavailable')
    state.mkdir(parents=True, exist_ok=True)
    counts = dict(imported=0, pending=0, undated=0, failed=0)
    with sqlite3.connect(state / 'call-import.sqlite3') as db:
        db.execute('CREATE TABLE IF NOT EXISTS imported (path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER)')
        for source in inbox.rglob('*'):
            if (source.suffix.lower() not in EXTENSIONS or source.is_symlink()
                    or any(p.startswith('.') for p in source.relative_to(inbox).parts)):
                continue
            try:
                sig = fingerprint(source)
                if db.execute('SELECT size,mtime FROM imported WHERE path=?', (str(source),)).fetchone() == sig:
                    continue
                if not sig[0] or sig[1] / 1e9 > time.time() - 120:
                    counts['pending'] += 1
                    continue
                try:
                    call_start(source)
                except ValueError:
                    counts['undated'] += 1
                    continue
                import_file(source, audio, sig)
                db.execute('INSERT OR REPLACE INTO imported VALUES (?,?,?)', (str(source), *sig))
                db.commit()
                counts['imported'] += 1
            except (ValueError, OSError, subprocess.SubprocessError):
                counts['failed'] += 1  # Keep originals and retry after the next backup.
    return counts


if __name__ == '__main__':
    result = scan(INBOX, lifelog.AUDIO_ROOT, lifelog.STATE_ROOT)
    if any(result.values()):
        print(json.dumps(result), flush=True)
