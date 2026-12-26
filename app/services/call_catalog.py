"""What the owner can ask a call to put on the screen, across every room (2026-12-26).

The owner: one phone, not one per room; 「エディターを出して」「これ出して」 must bring the thing up at once. Until now a call
found the videos of the room it was placed from and the registered artifacts by name; a video of another room, its
thumbnails, a script and the pictures Dan put in a chat were not on any list, so the words became a job of minutes.

rows(user) lists them all; shortlist(words) keeps the ones the words and the talk can mean, few enough for Jev to choose
among in the question it is already asked (voice_router.questions 'target'). The names the owner uses (「スヤさんの5本目」)
are often not in the title: aliases() has a small model read them off Dan's memory index, kept in a file.
Nothing here opens or changes anything.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from pathlib import Path

logger = logging.getLogger(__name__)
FRESH_S = 10         # older than this, the rows are given at once and read again behind (a job may have made something new)
KEEP_S = 600
_reading: dict = {}
SHORT = 28            # what Jev chooses among
SHORT_BYTES = 7000    # of the 24,000 a question to Jev may have
PICTURE_DAYS = 10
NAMES = Path.home() / '.dan/workspace/data/call-names.json'
MEMORY = Path.home() / '.dan/workspace/memory/MEMORY.md'
NAME_MODEL = 'deepseek-flash'
_kept: dict = {}
_naming: dict = {}
KINDS = {'video': '動画（エディターのタイムライン）', 'thumbs': 'サムネの案', 'script': '台本（台本室）',
         'artifact': '成果物の画面', 'pictures': 'チャットに貼った絵・動画'}


def _norm(text):
    text = unicodedata.normalize('NFKC', str(text or '')).lower()
    text = re.sub(r'[一二三四五六七八九](?=本目)', lambda m: str('〇一二三四五六七八九'.index(m[0])), text)
    return re.sub(r'[\s、。,.!?「」『』【】（）()|｜・:：]', '', text)


def _grams(text):
    text = _norm(text)
    return {text[i:i + 2] for i in range(len(text) - 1)}


def _read(user_id):
    """Every row, newest first. A source that fails leaves its kind out; the others still open."""
    from datetime import datetime, timedelta, timezone
    from app.services import timeline_draft as td
    from app.services.supabase_client import get_supabase_client
    sb = get_supabase_client().client
    projects = sb.table('projects').select('room_id,title,metadata,updated_at').eq('user_id', user_id).limit(2000).execute().data or []
    rooms = {p['room_id']: re.sub(r'^ダン開発室: ', '', str(p.get('title') or '')) for p in projects if p.get('room_id')}
    out = []
    for room in rooms:
        try: contents = td._read_contents_raw(room)
        except (OSError, ValueError): continue
        thumbs = {}
        for c in contents:
            if c.get('format') == 'thumbnail' and not c.get('archived') and c.get('video_id'):
                thumbs.setdefault(c['video_id'], []).append(c)
        for c in contents:
            title, at = str(c.get('title') or '').strip(), str(c.get('updated_at') or '')
            if c.get('archived') or c.get('format') == 'thumbnail' or not title: continue
            clips = any(t.get('clips') for t in ((td._content_sequence(c) or {}).get('tracks') or []))
            if clips:
                out.append({'id': 'video:' + c['id'], 'kind': 'video', 'title': title, 'room': room, 'content': c['id'], 'at': at})
            mine = sorted(thumbs.get(c['id'], []), key=lambda t: (t.get('pattern_order', 99), str(t.get('created_at') or '')))   # as the editor lists them
            if mine:
                out.append({'id': 'thumbs:' + c['id'], 'kind': 'thumbs', 'title': title, 'room': room, 'content': c['id'],
                            'at': max([at] + [str(t.get('updated_at') or '') for t in mine]),
                            'pictures': [{'id': t['id'], 'label': str(t.get('title') or 'サムネ'), 'updated': str(t.get('updated_at') or '')} for t in mine[:12]]})
    for p in projects:
        script = (p.get('metadata') or {}).get('script') if isinstance(p.get('metadata'), dict) else None
        if isinstance(script, dict) and script.get('doc_id'):
            out.append({'id': 'script:' + script['doc_id'], 'kind': 'script', 'title': re.sub(r'^台本: ', '', str(p.get('title') or '')),
                        'room': p['room_id'], 'path': '/script-listen?doc=' + script['doc_id'], 'at': str(p.get('updated_at') or '')})
    try:
        made = (sb.table(_artifact_table()).select('label,slug,preview_url,created_at').eq('created_by', user_id)
                .order('created_at', desc=True).limit(150).execute().data or [])
    except Exception as exc:  # noqa: BLE001
        logger.info('call catalog without artifacts: %s', type(exc).__name__); made = []
    seen = set()
    for a in made:
        name = str(a.get('label') or a.get('slug') or '').strip()[:60]
        if name and name not in seen:
            seen.add(name)
            out.append({'id': 'artifact:' + str(a.get('slug')), 'kind': 'artifact', 'title': name, 'room': '',
                        'path': a.get('preview_url') or '/artifacts/' + str(a.get('slug')), 'at': str(a.get('created_at') or '')})
    since = (datetime.now(timezone.utc) - timedelta(days=PICTURE_DAYS)).isoformat()
    try:
        said = (sb.table('chat_messages').select('id,room_id,content,created_at').eq('sender_type', 'ai').ilike('content', '%[添付%')
                .gte('created_at', since).order('created_at', desc=True).limit(80).execute().data or [])
    except Exception as exc:  # noqa: BLE001
        logger.info('call catalog without pictures: %s', type(exc).__name__); said = []
    seen = set()
    for m in said:
        if m['room_id'] not in rooms: continue
        pictures = pictures_of(m['content'])
        key = tuple(p['path'] for p in pictures)
        if not pictures or key in seen: continue
        seen.add(key)
        words = re.sub(r'\[添付[^\]]*\]|```.*?```|[*#`]', ' ', m['content'], flags=re.S)
        out.append({'id': 'pictures:' + str(m['id']), 'kind': 'pictures', 'title': ' '.join(words.split())[:70], 'room': m['room_id'],
                    'about': subject(words, pictures), 'pictures': pictures[:12], 'at': m['created_at']})
    for row in out: row['room_title'] = rooms.get(row['room'], '')
    out.sort(key=lambda r: r['at'], reverse=True)
    return out


def _artifact_table():
    from app.services.chat_artifact_service import ChatArtifactService
    return ChatArtifactService().table


def pictures_of(content):
    """The pictures and videos of a chat message, each with the words just before it as its name."""
    out, last = [], 0
    for m in re.finditer(r'\[添付(画像|動画)[:：]\s*([^\]]*)\]', content):
        path = re.search(r'/api/v1/files/[A-Za-z0-9_-][A-Za-z0-9._-]{0,190}', m[2])
        if path:
            before = [line.strip(' *#-') for line in content[last:m.start()].splitlines() if line.strip(' *#-')]
            out.append({'path': path[0], 'video': m[1] == '動画', 'label': (before[-1] if before else '')[:40]})
        last = m.end()
    return out


def subject(words, pictures):
    """What a message's pictures are of: its headings and the names beside the pictures, not its opening words."""
    lines = [l.strip() for l in words.splitlines()]
    said = [l for l in lines if 4 <= len(l) <= 40 and re.search(r'サムネ|動画|画面|図|写真|前|後|案', l)][:2]
    return ' / '.join(dict.fromkeys(said + [p['label'][:24] for p in pictures[:3] if p['label']]))[:90]


def saved_names():
    try: return json.loads(NAMES.read_text(encoding='utf-8')).get('names') or {}
    except (OSError, ValueError): return {}


def known(user_id):
    kept = _kept.get(user_id)
    return kept[1] if kept else []


async def rows(user_id):
    if not user_id: return []
    kept = _kept.get(user_id)
    age = time.monotonic() - kept[0] if kept else KEEP_S
    if age < FRESH_S: return kept[1]
    task = _reading.get(user_id)
    if task is None or task.done():
        task = _reading[user_id] = asyncio.ensure_future(_refresh(user_id))
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
    return kept[1] if age < KEEP_S else await asyncio.shield(task)


async def _refresh(user_id):
    found = await asyncio.to_thread(_read, user_id)
    names = saved_names()
    for row in found:
        row['names'] = names.get('video:' + row['content'] if row.get('content') else row['id']) or []
    _kept[user_id] = (time.monotonic(), found)
    return found


async def warm(user_id):
    """At a call's start: the rows are read, and names missing for something new are asked for behind the call."""
    found = await rows(user_id)
    if os.environ.get('DAN_CALL_NAMES', '1') != '0':
        try: await name_rows(user_id, found)
        except Exception as exc:  # noqa: BLE001
            logger.info('call names not made: %s', type(exc).__name__)
    try: await asyncio.to_thread(draw_covers, found)
    except Exception as exc:  # noqa: BLE001
        logger.info('thumbnails not drawn ahead: %s', type(exc).__name__)
    return found


def draw_covers(found, works=6):
    """The newest works' thumbnails, one at a time: one changed since its last picture takes about a second to draw, and
    six of them were 7 seconds of empty frames when he asked to see them."""
    from app.services import thumbnail_doc
    for row in [r for r in found if r['kind'] == 'thumbs'][:works]:
        for picture in row['pictures']:
            try: thumbnail_doc.cover(row['room'], picture['id'])
            except Exception as exc:  # noqa: BLE001
                logger.info('thumbnail not drawn ahead: %s', type(exc).__name__)


async def name_rows(user_id, found):
    """What the owner calls each work, read off the memory index by a small model. Only when the works or the index changed."""
    works = [r for r in found if r['kind'] in ('video', 'script')][:60]
    lines = [l for l in MEMORY.read_text(encoding='utf-8').splitlines() if l.startswith('- [') and re.search(r'本目|動画|台本|サムネ|YouTube|特典|ローンチ', l)][:160]
    mark = hashlib.sha256(json.dumps([[r['id'], r['title']] for r in works] + lines, ensure_ascii=False).encode()).hexdigest()
    try: kept = json.loads(NAMES.read_text(encoding='utf-8'))
    except (OSError, ValueError): kept = {}
    if not works or kept.get('mark') == mark or _naming.get('mark') == mark: return
    _naming['mark'] = mark
    from app.services import prompt_store
    from app.services.voice_lookup import _client
    asked = '\n'.join(f"{i}. [{r['kind']}] {r['title']}（部屋: {r['room_title'][:30]}、更新 {r['at'][:10]}）" for i, r in enumerate(works))
    answer = await asyncio.wait_for(_client(NAME_MODEL).chat.completions.create(
        model=NAME_MODEL, reasoning_effort='low', max_tokens=16000, response_format={'type': 'json_object'},
        messages=[{'role': 'system', 'content': prompt_store.text('call/show-names')},
                  {'role': 'user', 'content': '作品:\n' + asked + '\n\n記録:\n' + '\n'.join(l[:220] for l in lines)}]), 150)
    said = json.loads(answer.choices[0].message.content or '{}').get('names') or {}
    names = {}
    for i, values in said.items():
        if str(i).isdigit() and int(i) < len(works) and isinstance(values, list):
            names[works[int(i)]['id']] = [str(v)[:40] for v in values if str(v).strip()][:4]
    if not names: return
    NAMES.parent.mkdir(parents=True, exist_ok=True)
    tmp = NAMES.with_suffix('.tmp')
    tmp.write_text(json.dumps({'mark': mark, 'at': time.time(), 'names': names}, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, NAMES)
    _kept.pop(user_id, None)


def label(row):
    names = '・'.join(row.get('names') or [])
    count = f"{len(row['pictures'])}枚" if row.get('pictures') else ''
    more = '、'.join(filter(None, [row.get('about'), f'呼び名: {names}' if names else '', count, f"部屋: {row['room_title'][:24]}" if row.get('room_title') else '',
                                  row['at'][5:10].replace('-', '/')]))
    return f"{KINDS[row['kind']]}「{row['title'][:80]}」（{more}）"


def shortlist(found, words, context='', shown=''):
    """{key: row}: what the words can mean, and the newest of each kind for 「これ」「さっきの」. Keys are short: Jev reads
    each twice."""
    said, before = _grams(words), _grams(context[-700:])
    scored = []
    newest: dict = {}
    for i, row in enumerate(found):
        own = _grams(row['title'] + ' '.join(row.get('names') or []) + row.get('room_title', '') + row.get('about', ''))
        rank = newest[row['kind']] = newest.get(row['kind'], 0) + 1
        score = (3 * len(said & own) + 1.5 * len(before & own)) / (6 + len(own)) ** .5 + (1.5 if rank <= 3 else .4 if rank <= 8 else 0)
        if row['id'] == shown: score += 5
        scored.append((-score, i, row))
    out, size = {}, 0
    for _, _, row in sorted(scored, key=lambda s: s[:2])[:SHORT]:
        size += len(label(row).encode()) + 12
        if size > SHORT_BYTES: break
        out[f"{row['kind']}{len(out) + 1}"] = row
    return out


def options(short):
    return {key: label(row) for key, row in short.items()}
