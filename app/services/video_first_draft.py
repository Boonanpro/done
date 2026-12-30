"""Per-work evidence for the first edit. The case sheet is also the machine-readable checklist."""
import hashlib
import html
from urllib.parse import parse_qs, urlsplit
import json
import re
from pathlib import Path

from app.services import edit_feedback_sources as sources, timeline_draft as td, video_learning as V

CASES = {'suya-youtube': ('スヤ',), 'nakamura-line-gift': ('中村',),
         'pornanti-line-gift': ('ポルノアンチ',), 'new-attack-video': ('新アタック',),
         'kosmos-invest': ('こすもす', '投資チャンネル', 'バフェ犬', 'エンジェル投資家養成')}
WORKSPACE = Path.home() / 'dan-workspace'
UPLOADS = Path.home() / 'done' / 'uploads'
AUTO = '自動'      # 右欄がこの行は、編集の中身を機械が調べる（suya_kata.py）
THUMB = 'thumb-'   # サムネの行。動画の行とは別に、案ごとに照らす


def exclusions(root):
    return json.loads((Path(root) / 'excluded.json').read_text(encoding='utf-8'))


def rejected(pair, rules):
    for rule in rules:
        if pair['id'] in rule['pairs']:
            return True
        same = (pair.get('work') == rule['work'] or
                rule['title'] in pair.get('video', '') or
                (rule.get('prefix') and pair.get('id', '').startswith(rule['prefix'])))
        if same and (pair.get('aspect') == rule['aspect'] or rule['aspect'] == 'all' or
                     (rule['aspect'] == 'cut' and
                      re.search('カット|粗編集|間の詰め|発話の選択|切り方|話のつなぎ',
                                pair.get('kind', '') + pair.get('role', '')))):
            return True
    return False


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def content(room, work):
    if not all(re.fullmatch(r'[\w-]+', key) for key in (room, work)):
        raise ValueError('部屋と作品のIDが必要です')
    item = td._find_content(td._read_contents_raw(room), work)
    if not item:
        raise ValueError('作品を読み取れません')
    return item


def infer(title):
    title = (title or '').replace('素屋', 'スヤ')
    found = [k for k, names in CASES.items() if any(name in title for name in names)]
    return found[0] if len(found) == 1 else None


def sheet(case):
    from app.services import prompt_store, skill_versions
    if not re.fullmatch('[a-z0-9-]+', case):
        raise ValueError('案件IDを確認してください')
    root = skill_versions.skill_root() / 'talking-demo-editing'
    ex = root / 'examples'
    excluded = exclusions(ex)
    pairs = {p['id']: p for p in json.loads((ex / 'pairs.json').read_text(encoding='utf-8'))
             if not rejected(p, excluded)}
    def page(key):
        return prompt_store.text('skill/talking-demo-editing/references/' + key)
    text = page(case)
    pages = {case: text}
    for name in re.findall(r'\]\(([a-z0-9-]+)\.md\)', text):
        pages[name] = page(name)
    checks, opened = {}, {}
    # 表は案件の資料の中か、そこから結んだ「…-checklist」のページに置く
    tables = [text] + [body for name, body in pages.items() if name != case and name.endswith('-checklist')]
    lines = [line for body in tables for line in body.splitlines() if re.match(r'^\| *`', line)]
    for line in lines:
        match = re.fullmatch(r'\| *`([a-z0-9-]+)` *\|([^|]+)\|([^|]+)\| *', line)
        if not match:
            raise ValueError('点検表の行を読み取れません ' + line[:40])
        key, question, refs = match.groups()
        if key in checks or not question.strip() or not refs.strip():
            raise ValueError('点検表に重複または空欄 ' + key)
        checks[key] = dict(rule=question.strip(), refs=refs.split())
        for ref in refs.split():
            if ref in opened:
                continue
            if ref == AUTO:
                if refs.split() != [AUTO] or key not in automatic(case):
                    raise ValueError('機械で調べられない行です ' + key)
                continue
            if ref.startswith('!'):
                opened[ref] = next((x for x in excluded if x['id'] == ref[1:]), None)
                if not opened[ref]:
                    raise ValueError('失敗例が見つかりません ' + ref)
                continue
            if ref.startswith('#'):
                heading = '\n## ' + ref[1:].replace('_', ' ') + '\n'
                if heading not in text + '\n':
                    raise ValueError('見出しがありません ' + ref)
                opened[ref] = (text + '\n').split(heading, 1)[1].split('\n## ')[0]
                continue
            if ref.startswith('@'):
                pair = pairs.get(ref[1:])
                if not pair or not any(name in pair['case'] for name in CASES.get(case, ('',))):
                    raise ValueError('案件の実例がありません ' + ref)
                path = ex / 'img' / (pair['id'] + '.jpg')
            else:
                if Path(ref).is_absolute() or '..' in Path(ref).parts:
                    raise ValueError('型の場所を確認してください')
                path = (UPLOADS / ref[8:] if ref.startswith('uploads/') else
                        ex / ref if ref.startswith('img/') else WORKSPACE / ref)
            if not path.is_file() or not path.stat().st_size:
                raise ValueError('見本がありません ' + str(path))
            with path.open('rb') as stream:
                h = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024*1024), b''):
                    h.update(chunk)
                sha = h.hexdigest()
            opened[ref] = dict(path=str(path), sha=sha)
            if ref.startswith('@'):
                opened[ref]['example'] = pair
            elif path.suffix in ('.md', '.txt', '.json'):
                opened[ref]['text'] = path.read_text(encoding='utf-8')
    if not checks:
        raise ValueError('初稿の点検表がありません')
    revision = [pages, opened]
    if case == 'suya-youtube':
        revision.append(hashlib.sha256(Path(__file__).with_name('suya_kata.py').read_bytes()).hexdigest())
    return dict(case=case, checks=checks, pages=pages, opened=opened, revision=digest(revision))


def automatic(case, seq=None, docs=None):
    """機械で調べる行 {項目: 違反の並び}。ひな形のある案件だけ。"""
    if case != 'suya-youtube':
        return {}
    from app.services import suya_kata as K
    return {**K.check(seq or {}), **K.check_thumbnails(docs or [])}


def shape(room, item):
    """照らす物: 種類・照合の値・指せる部品のID・機械で調べる中身。"""
    from app.services import thumbnail_doc as T
    if not T.is_thumbnail(item):
        seq = td._content_sequence(item) or {}
        return dict(thumb=False, hash=td.sequence_hash(seq), seq=seq, docs=[],
                    ids={c['id'] for t in seq.get('tracks', []) for c in t.get('clips', [])})
    doc = item['timeline'].get('thumbnail') or {}
    video = item.get('video_id')
    rows = T.thumbnails_of(room, video, td._read_contents_raw(room)) if video else [item]
    return dict(thumb=True, hash=digest([doc.get('background'), doc.get('parts', [])]), seq={},
                docs=[(c['timeline'].get('thumbnail') or {}) for c in rows],
                ids={p['id'] for p in doc.get('parts', []) if p.get('id')})


def rows_for(checks, thumb):
    return {k: v for k, v in checks.items() if k.startswith(THUMB) == thumb}


def state(room, work, db):
    db.execute('CREATE TABLE IF NOT EXISTS first_draft (room TEXT, work TEXT, data TEXT, PRIMARY KEY(room,work))')
    row = db.execute('SELECT data FROM first_draft WHERE room=? AND work=?', (room, work)).fetchone()
    return json.loads(row[0]) if row else {}


def save(room, work, db, data):
    db.execute('INSERT OR REPLACE INTO first_draft VALUES (?,?,?)',
               (room, work, json.dumps(data, ensure_ascii=False)))


def previous_feedback(room, item, case):
    """Pull originals at brief, verification and handoff, independent of the learning queue."""
    from app.services.thumbnail_doc import is_thumbnail
    if case != 'suya-youtube' or is_thumbnail(item):
        return {}
    with sources.database() as db:
        state(room, item['id'], db)  # initialize the ledger if this is the first brief
        known = {work: json.loads(raw) for work, raw in db.execute(
            'SELECT work,data FROM first_draft WHERE room=? AND work<>?', (room, item['id']))}
    prior = []
    for row in td._read_contents_raw(room):
        data = known.get(row['id'])
        if not data or data.get('case') != case or is_thumbnail(row):
            continue
        if row.get('created_at') and item.get('created_at') and row['created_at'] >= item['created_at']:
            continue
        prior.append((row.get('created_at') or '', row['id'], data))
    prior.sort(reverse=True)
    # Start with the two most recent cuts (including the one still being reviewed).
    # Keep tracking late written notes on older works already seen by a brief.
    covered, tracking = {}, set()
    for _, _, data in prior:
        if data.get('delivered'):
            covered.update(data.get('verified', {}).get('carry', {}))
            tracking.update(data.get('watch_works', []))
    rows = {}
    for index, (_, work, data) in enumerate(prior):
        if index >= 2 and work not in tracking:
            continue
        notes = feedback(data, room, work)
        if index < 2:
            for msg in V.pending(data['editor'], before_first=True):
                notes[msg['id']] = msg['content']
        for mid, text in notes.items():
            key = f'{work}/{mid}/{digest(text)[:16]}'
            if key not in covered:
                rows[key] = text
    return rows


def check_previous(carry, report, checks):
    answers = report.get('carry', {})
    if not isinstance(answers, dict) or set(answers) != set(carry):
        raise ValueError('前作の指摘を一件ずつ照合してください。brief の carry を確認してください')
    for key, text in carry.items():
        row = answers[key]
        keys = row.get('keys')
        if (not isinstance(keys, list) or not set(keys) <= set(checks)
                or len(row.get('reason', '').strip()) < 8
                or (not keys and row.get('scope') not in ('one-off', 'other'))):
            raise ValueError('前作の指摘と点検表の項目、その回限りなら理由が必要です ' + text[:60])


def waiting(case, work):
    """同じ案件のほかの作品への指摘のうち、まだ手順書に入っていない物 {発言ID: 原文}。

    手順書に入れる裏の仕事は1日の本数に上限があり、残りは翌日に回る。その間に次の動画を組むと直近の指摘が
    丸ごと落ちる（2026-12-29 スヤさん6本目。5本目の終盤の指摘が入ったのは、6本目を組んだ約9時間後だった）。"""
    from app.services import editor_rooms
    ledger = V.load()
    done = {j['id'] for j in ledger['jobs'].values() if j['status'] not in ('queued', 'running', 'needs_attention')}
    rows, scopes = {}, {}
    for rec in ledger['records']:
        if not rec.get('feedback') or rec.get('job') in done:
            continue
        place = (rec['room'], rec.get('work'))
        if place not in scopes:
            scope = place if place[1] else editor_rooms.feedback_scope(rec['room'])
            item = td._find_content(td._read_contents_raw(scope[0]), scope[1]) if scope else None
            title = (item or {}).get('title') or ''
            if item and item.get('video_id'):
                title = (td._find_content(td._read_contents_raw(scope[0]), item['video_id']) or {}).get('title') or title
            scopes[place] = (infer(title), scope[1] if scope else None)
        if scopes[place][0] == case and scopes[place][1] != work:
            rows.update({f['id']: f['text'] for f in rec['feedback']})
    return rows


def unanswered(late, report):
    # A note already mapped to the checklist in carry needs no duplicate explanation.
    mapped = {key.split('/', 1)[1].rsplit('/', 1)[0]: key.rsplit('/', 1)[1]
              for key in report.get('carry', {})}
    notes = report.get('waiting', {})
    if not isinstance(notes, dict):
        raise ValueError('waiting は発言IDごとの照合結果にしてください')
    return [key for key, text in late.items() if mapped.get(key) != digest(text)[:16]
            and (not isinstance(notes.get(key), str) or len(notes[key].strip()) < 8)]


def tails(room, work, seq=None):
    """声のつなぎ目を元の録画と比べ、語尾が欠けた所を返す（speech_cuts）。同じ切れ目は二度聞かない。"""
    from app.services import speech_cuts as S
    if seq is None:
        seq = td._content_sequence(content(room, work)) or {}
    if not any(t.get('type') == 'audio' and any(c.get('asset_id') for c in t.get('clips', [])) for t in seq.get('tracks', [])):
        return []
    from app.api import production_asset_routes as P
    assets = {a['id']: a for a in P._read_assets(room)}
    try:
        return S.find(seq, assets, P._asset_source_path, cache=V.ROOT / 'speech_cuts.json')
    except Exception as exc:
        raise ValueError(f'声のつなぎ目を元の録画と比べられません（{type(exc).__name__}: {str(exc)[:120]}）') from exc


def check_tails(rows, report):
    """欠けた語尾は直す。わざとそこで切った所だけ、つなぎ目ごとに理由を残す。"""
    notes = report.get('tails', {})
    if not isinstance(notes, dict):
        raise ValueError('tails はクリップIDごとの理由にしてください')
    from app.services.speech_cuts import describe
    left = [r for r in rows if not isinstance(notes.get(r['clip']), str) or len(notes[r['clip']].strip()) < 8]
    if left:
        raise ValueError(f'語尾が切れています（{len(left)}か所）。source_end を直す時刻まで延ばしてください。後ろの言葉をわざと'
                         '外した所だけ、何を外したかを tails にクリップIDごとに書いてください\n' + '\n'.join(map(describe, left)))
    used = [notes[r['clip']].strip() for r in rows]
    if len(set(used)) != len(used):
        raise ValueError('tails の理由が同じ文です。つなぎ目ごとに外した言葉を書いてください')


def borrowed(room, work, case, notes=None, seq=None):
    """ほかの人の曲・見た目のうち、みきさんの指定が見つからない物 {項目: 説明}（video_own_style）。"""
    from app.services import video_own_style as O
    if seq is None:
        seq = td._content_sequence(content(room, work)) or {}
    if not any(t.get('clips') for t in seq.get('tracks', [])):
        return {}
    from app.api import production_asset_routes as P
    found = O.borrowed(case, seq, {a['id']: a for a in P._read_assets(room)})
    if not found or not notes:
        return found
    with sources.database() as db:
        data = state(room, work, db)
    texts = [m.get('content') or '' for m in V.fetch_messages(data['editor']) if m.get('sender_type') in V.OWNER]
    texts += feedback(data, room, work).values()
    return O.unapproved(found, notes, CASES, lambda words: any(words in text for text in texts))


def borrowed_reason(left):
    return ('ほかの人の型が入っています（' + '、'.join(f'{k.split("/")[0]} の{v}' for k, v in list(left.items())[:8]) +
            '）。この作品の人に合わせて作り直すか、みきさんがその人の物を使うと指定した時だけ、照合の報告の borrow に '
            '項目ごとの原文を書いてください。項目 ' + '、'.join(left))


def start(room, work, case, editor):
    item = content(room, work)
    if infer(item['title']) not in (None, case):
        raise ValueError('作品と案件が違います')
    plan = sheet(case)
    now = shape(room, item)
    plan['carry'] = previous_feedback(room, item, case)
    if not rows_for(plan['checks'], now['thumb']):
        raise ValueError('この案件にサムネの点検表がありません')
    with sources.database() as db:
        db.execute('BEGIN IMMEDIATE')
        data = state(room, work, db)
        if data and data['case'] != case:
            raise ValueError('登録済みの案件と違います')
        data.update(case=case, editor=editor, title=item['title'], revision=plan['revision'])
        data['carry_hash'] = digest(plan['carry'])
        data['watch_works'] = sorted({key.split('/')[0] for key in plan['carry']})
        data.setdefault('baseline', plan['checks'])
        data.setdefault('baseline_revision', plan['revision'])
        data.setdefault('reviews', {})
        save(room, work, db, data)
    plan['sequence'] = now['hash']
    plan['checks'] = rows_for(plan['checks'], now['thumb'])
    bad = automatic(case, now['seq'], now['docs'])
    plan['violations'] = {k: bad[k] for k, v in plan['checks'].items() if v['refs'] == [AUTO] and bad[k]}
    plan['borrowed'] = {} if now['thumb'] else borrowed(room, work, case, seq=now['seq'])
    V.remember_editor_room(editor)
    plan['waiting'] = waiting(case, item.get('video_id') or work)
    if plan['waiting']:
        V.maybe_start(today_max=None)   # 次の動画が待っているので、1日の上限を待たずに手順書へ入れ始める
    return plan


def verify(room, work, report):
    item = content(room, work)
    now = shape(room, item)
    with sources.database() as db:
        case = state(room, work, db).get('case')
    carry = previous_feedback(room, item, case)
    late = waiting(case, item.get('video_id') or work) if case else {}
    clips = now['ids']
    if not clips or report.get('sequence') != now['hash']:
        raise ValueError('現在のタイムラインと照合してください')
    if case and not now['thumb']:
        left = borrowed(room, work, case, report.get('borrow', {}), now['seq'])
        if left:
            raise ValueError(borrowed_reason(left))
        check_tails(tails(room, work, now['seq']), report)   # 聞き取りに1〜2分かかるので、記録を開く前に済ませる
    with sources.database() as db:
        db.execute('BEGIN IMMEDIATE')
        data = state(room, work, db)
        if not data:
            raise ValueError('先に初稿の見本を開いてください')
        plan = sheet(data['case'])
        if plan['revision'] != data['revision'] or plan['revision'] != report.get('revision'):
            raise ValueError('型か点検表が変わりました。再度開いてください')
        if data.get('carry_hash', digest({})) != digest(carry):
            raise ValueError('前作の指摘が変わりました。brief を開き直してください')
        check_previous(carry, report, plan['checks'])
        missed = unanswered(late, report)
        if missed:
            raise ValueError('まだ手順書に入っていない直近の指摘です。今回の動画のどこに当てはめたか、当てはまらない理由を '
                             'waiting に書いてください ' + json.dumps({k: late[k][:160] for k in missed[:8]}, ensure_ascii=False))
        rows = report.get('checks', {})
        if not isinstance(rows, dict):
            raise ValueError('点検表の形式が違います')
        wanted = rows_for(plan['checks'], now['thumb'])
        machine = {k for k, v in wanted.items() if v['refs'] == [AUTO]}
        if set(rows) - machine != set(wanted) - machine:
            raise ValueError('点検項目の過不足 ' + str((set(rows) - machine) ^ (set(wanted) - machine)))
        # Existing edits can supply their word evidence without rewriting the saved timeline.
        if data['case'] == 'suya-youtube' and not now['thumb'] and report.get('spoken_cues'):
            from copy import deepcopy
            seq = deepcopy(now['seq'])
            cues = report['spoken_cues']
            targets = {c['id']: c for t in seq['tracks'] for c in t['clips'] if c.get('ae_text')}
            if not isinstance(cues, dict) or not cues.keys() <= targets.keys():
                raise ValueError('大文字のクリップIDを確認してください')
            for ident, cue in cues.items():
                targets[ident].setdefault('spoken_cue', cue)
            now['seq'] = seq
        bad = automatic(data['case'], now['seq'], now['docs'])
        broken = {k: bad[k][:8] for k in sorted(machine)
                  if bad[k] and (k == 'accent-timing' or len(rows.get(k, {}).get('skip', '').strip()) < 8)}
        if 'accent-timing' in broken:
            raise ValueError('大文字と発話の時刻を照合してください ' + '、'.join(broken['accent-timing']))
        if broken:
            raise ValueError('ひな形と違う所があります。直すか、理由を skip に書いてください '
                             + json.dumps(broken, ensure_ascii=False))
        observations = set()
        for key, spec in wanted.items():
            if key in machine:
                continue
            row = rows[key]
            if row.get('skip'):
                if len(row['skip'].strip()) < 8 or row.get('clips'):
                    raise ValueError('該当する場面がない理由が必要です ' + key)
                continue
            if (set(row.get('refs', [])) != set(spec['refs']) or not row.get('clips')
                    or not set(row['clips']).issubset(clips)):
                raise ValueError('実例と今回のクリップを確認してください ' + key)
            note = row.get('observed', '').strip()
            if len(note) < 8 or note in observations or note == spec['rule']:
                raise ValueError('完成画面や発言を見比べた結果が必要です ' + key)
            observations.add(note)
        if not observations:
            raise ValueError('全項目が対象外です')
        data.update(verified=report, at=V.now().isoformat())
        if data['case'] == 'suya-youtube' and not now['thumb']:
            data.pop('delivered', None)  # Check incoming notes again at handoff.
        save(room, work, db, data)
    left = {k: v['skip'] for k, v in rows.items() if v.get('skip')}
    return dict(checked=len(observations), automatic=len(machine), skipped=len(left), reasons=left)


def feedback(data, room, work):
    """Include directions for inspection: corrections are sometimes tagged as directions."""
    rows = V.work_feedback(data['editor'], room, work)
    for source in sources.read(room, work):
        kind = source['source']
        if kind in ('chat', 'voice') and source['detail'].get('room') != data['editor']:
            kind = 'linked'
        if kind in ('clip', 'loom', 'linked') and source['detail'].get('quote'):
            rows[source['source'] + '/' + source['ref']] = source['detail']['quote']
    return rows


def score(room, work, reviews=None):
    """The editor links a correction to the earlier rule by meaning. Count once per issue and request."""
    with sources.database() as db:
        if reviews is not None:
            db.execute('BEGIN IMMEDIATE')
        data = state(room, work, db)
        if not data:
            raise ValueError('先に案件と作品を結んでください')
        rows = feedback(data, room, work)
        for mid, review in (reviews or {}).items():
            if mid not in rows:
                raise ValueError('この作品の指摘ではありません ' + mid)
            if not review.get('reason', '').strip() or not isinstance(review.get('repeat'), list):
                raise ValueError('照合の理由と再指摘の一覧が必要です')
            for hit in review['repeat']:
                rule = data['baseline'].get(hit.get('key'))
                if not rule or hit.get('prior') not in rule['refs'] or hit['prior'].startswith('!'):
                    raise ValueError('初稿前の同じ案件の根拠が必要です')
                if not hit.get('words', '').strip() or hit['words'] not in rows[mid]:
                    raise ValueError('指摘の原文を確認してください')
            data['reviews'][mid] = review
        for mid, review in data['reviews'].items():
            other = review.get('duplicate')
            if other and (other == mid or other not in data['reviews'] or review['repeat']
                          or data['reviews'][other].get('duplicate')):
                raise ValueError('重複元に照合済みの発言を一つ指定してください')
        if reviews is not None:
            save(room, work, db, data)
        issues = {}
        for mid, review in data['reviews'].items():
            if mid not in rows:
                continue
            for hit in review['repeat']:
                issues[(mid, hit['key'])] = dict(hit, source=mid)
        pending = {mid: text for mid, text in rows.items() if mid not in data['reviews']}
        n = len(issues)
        label = ('指摘の記録なし' if not rows else
                 f'再指摘は{n}件' + (f'以上（未照合{len(pending)}件）' if pending else ''))
        return dict(title=data['title'], summary=label, count=n if rows else None,
                    pending=pending, issues=list(issues.values()), baseline=data['baseline'])


def thumbnail_gate(room, item, case=None):
    """サムネの初稿も、点検表のサムネの行と照らしてから見せる。表の無い案件・一度見せた案は止めない。"""
    title = item.get('title') or ''
    if not case and item.get('video_id'):
        title = (td._find_content(td._read_contents_raw(room), item['video_id']) or {}).get('title') or title
    with sources.database() as db:
        data = state(room, item['id'], db)
        case = data.get('case') or case or infer(title)
        if not case or data.get('delivered'):
            return ''
        plan = sheet(case)
        if not rows_for(plan['checks'], True):
            return ''
        done = data.get('verified', {})
        if done.get('sequence') == shape(room, item)['hash'] and done.get('revision') == plan['revision']:
            data['delivered'] = True
            save(room, item['id'], db, data)
            return ''
    args = f"--room {room} --work {item['id']}"
    return f"サムネ「{item.get('title')}」の点検が未完了か、点検後に内容が変わりました。brief {args} --case {case} → check {args}"


def first_handoff(room, item, data, case):
    """初稿（動画とサムネの各案）の照合が今の中身で済んでいなければ、その理由。"""
    from app.services.thumbnail_doc import thumbnails_of
    work = item['id']
    args = f"--room {room} --work {work}"
    verified = data.get('verified', {})
    changed = verified and verified['sequence'] != td.sequence_hash(td._content_sequence(item) or {})
    if data.get('delivered') and not (case == 'suya-youtube' and changed):
        return ''
    if not verified or changed or verified['revision'] != sheet(case)['revision']:
        return f"「{item.get('title')}」の初稿の点検が未完了か、点検後に内容が変わりました。brief {args} --case {case} → check {args}"
    if set(verified.get('carry', {})) != set(previous_feedback(room, item, case)):
        return f'前作に新しい指摘があります。brief {args} --case {case} → check {args}'
    if unanswered(waiting(case, work), verified):
        return f'手順書に未反映の指摘があります。brief {args} --case {case} → check {args}'
    for thumb in thumbnails_of(room, item['id'], td._read_contents_raw(room)):
        reason = thumbnail_gate(room, thumb, case)
        if reason:
            return reason
    return ''


def edited_at(room, work):
    """ダンが最後にこのタイムラインへ保存した時刻（UNIX秒）。"""
    path = td.edit_feed_path(room, work)
    if not path.is_file():
        return 0
    lines = path.read_text(encoding='utf-8').splitlines()
    return float(json.loads(lines[-1]).get('t', 0)) if lines else 0


WORK_LINK = re.compile(
    r"""(?<![\w./:-])(?:https?://dan\.paina\.info)?/production-workspace/?\?[^\s<>\])"'、。】）]+""", re.I)


def linked_works(text):
    """Only handoffs in the outgoing answer. Ignore URLs in tool results and user messages."""
    links = {}
    for match in WORK_LINK.finditer(html.unescape(text or '').replace('\\&', '&')):
        query = parse_qs(urlsplit(match.group()).query)
        room, work = query.get('room_id'), query.get('content_id')
        if not room or not work:
            raise ValueError("エディターのリンクに room_id と content_id が必要です")
        if len(room) != 1 or len(work) != 1 or not all(re.fullmatch(r'[\w-]+', v) for v in room + work):
            raise ValueError('リンクの素材の部屋と作品を一つずつ指定してください')
        links[room[0], work[0]] = None
    return list(links)


def linked_delivery(final, since):
    """エディターの部屋の外で組んだ作品も、リンクで初めて渡す前に同じ点検を通す（2026-12-29 スヤさん6本目は、
    別の部屋で組んでリンクを渡したので、点検が1回も動かなかった）。since（この番の始まり）より後に
    ダンが保存した作品だけを見る。場所を聞かれてリンクを出すだけの返事は止めない。"""
    for room, work in linked_works(final):
        stamp = edited_at(room, work) if since else 0
        if stamp and stamp < since:
            continue
        with sources.database() as db:
            data = state(room, work, db)
        if data.get('delivered') and (since or not data.get('verified')):
            continue  # An existing link, or a work delivered before per-sequence checks.
        reason = deliver_work(room, work, final)
        if reason:
            return reason
    return ''


def delivery(editor, final, *, talking=False, local=True, require_work=False, since=0):
    """An editor URL identifies the work even outside its editing conversation."""
    from app.services import editor_rooms
    links = linked_works(final)
    if links:
        reason = linked_delivery(final, since)
        if reason:
            return reason
    if not local and (links or not require_work):
        return ''
    scope = editor_rooms.feedback_scope(editor) if editor else None
    if scope and scope not in links:
        return deliver_work(*scope, final, talking=talking)
    if not scope and not links and require_work:
        return '作品を特定できません。初稿を渡す時は作品ごとのエディターリンクを付けてください'
    return ''


def deliver_work(room, work, final, *, talking=False):
    """Resolve by work identity. An unrelated sending room never supplies its feedback."""
    from app.services.thumbnail_doc import is_thumbnail
    item = content(room, work)
    if is_thumbnail(item):
        return thumbnail_gate(room, item)
    with sources.database() as db:
        data = state(room, work, db)
    case = data.get('case') or infer(item['title'])
    verified = data.get('verified', {})
    left = borrowed(room, work, case, verified.get('borrow'))
    if not case:
        return ('初稿の案件が未指定です。制作の部屋と作品を brief で結んでください。' +
                (borrowed_reason(left) if left else '')) if talking or left else ''
    if left:
        return borrowed_reason(left)
    args = f'--room {room} --work {work}'
    reason = first_handoff(room, item, data, case)
    if reason:
        return reason
    editor = data['editor']
    pending = V.pending(editor, before_first=True)
    if pending:
        return f'今回の指摘を照合する前に、未分類の発言{len(pending)}件を記録してください。pending --room {editor}'
    report = score(room, work)
    if report['pending']:
        return f"未照合の指摘が{len(report['pending'])}件。score {args} → review {args}"
    if report['count'] is not None and data.get('announced') != report['summary'] and report['summary'] not in final:
        return f"今回の動画の集計「{report['summary']}」が返事にありません。score {args}"
    if not data.get('delivered') or data.get('announced') != report['summary']:
        if not data.get('delivered') and shape(room, content(room, work))['hash'] != verified['sequence']:
            return '初稿の照合中に作品が変わりました。もう一度照合してください'
        with sources.database() as db:
            db.execute('BEGIN IMMEDIATE')
            latest = state(room, work, db)
            if latest != data:
                return '初稿の点検中に記録が更新されました。再照合してください'
            latest.update(delivered=True, announced=report['summary'])
            save(room, work, db, latest)
    return ''
