"""Change just the pronunciation in one script's ポルノアンチ voice.

python scripts/script_reading.py DOC_ID '20歳=はたち' '一日で=いちにちで'
Specify surrounding words to disambiguate. Longest match wins. '20歳=' removes one hint.
The document, display and other voices do not change. Reopen the player to load new clips.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import script_listen as S


def update(doc_id, pairs):
    if not re.fullmatch(r'[A-Za-z0-9_-]{20,100}', doc_id):
        raise ValueError('台本のIDを指定してください。')
    units = S.outline(S.view(doc_id)[0])
    cast = S.cast_of(doc_id, units, 'pornanti')
    voices = {c['name']: c['voice'] for c in cast}
    lines = [u['speak'] for u in units if u['kind'] == 'say' and voices.get(u.get('who'), 'pornanti') == 'pornanti']
    folder = S.STATE / 'readings'
    folder.mkdir(exist_ok=True, parents=True)
    path = folder / (doc_id + '.json')
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        hints = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        for pair in pairs:
            key, sep, value = pair.partition('=')
            if not sep or not key.strip(): raise ValueError('表記=読み の形で指定してください。')
            if not value:
                hints.pop(key, None)
            elif not value.strip() or not any(key in t for t in lines):
                raise ValueError(f'読みか対象の文がありません。{key}')
            else:
                hints[key] = value
        original = [u.copy() for u in units]
        old = list(S._speech_units(doc_id, original, cast, 'pornanti'))
        new = list(S._speech_units(doc_id, units, cast, 'pornanti', hints))
        for before, after in zip(old, new):
            if before['key'] != after['key']:
                key = S.synthesize(after['speak'], 'pornanti', after['gap'], urgent=False)
                print(key, after['speak'])
        if hints != S._readings(doc_id):
            with tempfile.NamedTemporaryFile(mode='w', dir=folder, encoding='utf-8', delete=False) as f:
                json.dump(hints, f, ensure_ascii=False, indent=2)
            os.replace(f.name, path)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('doc_id')
    parser.add_argument('pairs', nargs='+')
    args = parser.parse_args()
    update(S.doc_id_from(args.doc_id), args.pairs)
