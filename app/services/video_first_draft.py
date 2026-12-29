"""Per-work evidence for the first edit. The case sheet is also the machine-readable checklist."""
import hashlib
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
    return dict(case=case, checks=checks, pages=pages, opened=opened,
                revision=digest([pages, opened]))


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


def start(room, work, case, editor):
    item = content(room, work)
    if infer(item['title']) not in (None, case):
        raise ValueError('作品と案件が違います')
    plan = sheet(case)
    now = shape(room, item)
    if not rows_for(plan['checks'], now['thumb']):
        raise ValueError('この案件にサムネの点検表がありません')
    with sources.database() as db:
        db.execute('BEGIN IMMEDIATE')
        data = state(room, work, db)
        if data and data['case'] != case:
            raise ValueError('登録済みの案件と違います')
        data.update(case=case, editor=editor, title=item['title'], revision=plan['revision'])
        data.setdefault('baseline', plan['checks'])
        data.setdefault('baseline_revision', plan['revision'])
        data.setdefault('reviews', {})
        save(room, work, db, data)
    plan['sequence'] = now['hash']
    plan['checks'] = rows_for(plan['checks'], now['thumb'])
    bad = automatic(case, now['seq'], now['docs'])
    plan['violations'] = {k: bad[k] for k, v in plan['checks'].items() if v['refs'] == [AUTO] and bad[k]}
    V.remember_editor_room(editor)
    plan['waiting'] = waiting(case, item.get('video_id') or work)
    if plan['waiting']:
        V.maybe_start(today_max=None)   # 次の動画が待っているので、1日の上限を待たずに手順書へ入れ始める
    return plan


def verify(room, work, report):
    item = content(room, work)
    now = shape(room, item)
    clips = now['ids']
    if not clips or report.get('sequence') != now['hash']:
        raise ValueError('現在のタイムラインと照合してください')
    with sources.database() as db:
        db.execute('BEGIN IMMEDIATE')
        data = state(room, work, db)
        if not data:
            raise ValueError('先に初稿の見本を開いてください')
        plan = sheet(data['case'])
        if plan['revision'] != data['revision'] or plan['revision'] != report.get('revision'):
            raise ValueError('型か点検表が変わりました。再度開いてください')
        late = waiting(data['case'], item.get('video_id') or work)
        notes = report.get('waiting') or {}
        missed = [k for k in late if len(str(notes.get(k, '')).strip()) < 8]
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
        bad = automatic(data['case'], now['seq'], now['docs'])
        broken = {k: bad[k][:8] for k in sorted(machine)
                  if bad[k] and len(rows.get(k, {}).get('skip', '').strip()) < 8}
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
    if data.get('delivered'):
        return ''
    args = f"--room {room} --work {item['id']}"
    verified = data.get('verified', {})
    if (not verified or verified['sequence'] != td.sequence_hash(td._content_sequence(item) or {})
            or verified['revision'] != sheet(case)['revision']):
        return f"「{item.get('title')}」の初稿の点検が未完了か、点検後に内容が変わりました。brief {args} --case {case} → check {args}"
    for thumb in thumbnails_of(room, item['id'], td._read_contents_raw(room)):
        reason = thumbnail_gate(room, thumb, case)
        if reason:
            return reason
    return ''


WORK_LINK = re.compile(r'production-workspace\?[^\s)\]"]+')


def edited_at(room, work):
    """ダンが最後にこのタイムラインへ保存した時刻（UNIX秒）。"""
    path = td.edit_feed_path(room, work)
    if not path.is_file():
        return 0
    lines = path.read_text(encoding='utf-8').splitlines()
    return json.loads(lines[-1]).get('t', 0) if lines else 0


def linked_works(final):
    from urllib.parse import parse_qs, urlsplit
    found = []
    for link in WORK_LINK.findall(final or ''):
        query = parse_qs(urlsplit(link.replace('&amp;', '&')).query)
        pair = (query.get('room_id', [''])[0], query.get('content_id', [''])[0])
        if all(pair) and pair not in found:
            found.append(pair)
    return found


def linked_delivery(final, since):
    """エディターの部屋の外で組んだ作品も、リンクで初めて渡す前に同じ点検を通す（2026-12-29 スヤさん6本目は、
    別の部屋で組んでリンクを渡したので、点検が1回も動かなかった）。since（この番の始まり）より後に
    ダンが保存した作品だけを見る。場所を聞かれてリンクを出すだけの返事は止めない。"""
    for room, work in linked_works(final):
        if edited_at(room, work) < since:
            continue
        item = content(room, work)
        with sources.database() as db:
            data = state(room, work, db)
        case = data.get('case') or infer(item.get('title') or '')
        if not case:
            continue
        reason = first_handoff(room, item, data, case)
        if reason:
            return reason
        if not data.get('delivered'):
            with sources.database() as db:
                db.execute('BEGIN IMMEDIATE')
                latest = state(room, work, db)
                latest['delivered'] = True
                save(room, work, db, latest)
    return ''


def delivery(editor, final, *, talking=False):
    """Only the first handoff needs a frame-by-frame checklist. Revisions still need feedback accounting."""
    from app.services import editor_rooms
    from app.services.thumbnail_doc import is_thumbnail
    scope = editor_rooms.feedback_scope(editor)
    if not scope:
        return ''
    room, work = scope
    item = content(room, work)
    if is_thumbnail(item):
        return thumbnail_gate(room, item)
    with sources.database() as db:
        data = state(room, work, db)
    case = data.get('case') or infer(item['title'])
    if not case:
        return '初稿の案件が未指定です。制作の部屋と作品を brief で結んでください。' if talking else ''
    args = f'--room {room} --work {work}'
    reason = first_handoff(room, item, data, case)
    if reason:
        return reason
    pending = V.pending(editor, before_first=True)
    if pending:
        return f'今回の指摘を照合する前に、未分類の発言{len(pending)}件を記録してください。pending --room {editor}'
    report = score(room, work)
    if report['pending']:
        return f"未照合の指摘が{len(report['pending'])}件。score {args} → review {args}"
    if report['count'] is not None and data.get('announced') != report['summary'] and report['summary'] not in final:
        return f"今回の動画の集計「{report['summary']}」が返事にありません。score {args}"
    if not data.get('delivered') or data.get('announced') != report['summary']:
        with sources.database() as db:
            db.execute('BEGIN IMMEDIATE')
            latest = state(room, work, db)
            if latest != data:
                return '初稿の点検中に記録が更新されました。再照合してください'
            latest.update(delivered=True, announced=report['summary'])
            save(room, work, db, latest)
    return ''
