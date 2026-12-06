"""エディターのタイムラインに直接書いた指示（クリップへのコメント・ペン・枠・素材の枠。古いピンも読む）を、送った時からダンに動かせる。

2026-11-14 本人「チャットで言うほどでもない細かい部分をタイムラインに直接書き込みたい。いちいちチャットに送らなくても、
送信されたタイミングから実行が順次始まっていく。別々に始まるけど、エディターの中のダンは全体の履歴や今何をやって
いるかを把握している」。

指示1つ = 作品の部屋（エディターの右の「ダンと制作」、app/services/editor_rooms.py）の並行作業1つ
（app/services/parallel_job_runner.py）。並行作業は部屋の会話を引き継いで始まり、終わると部屋のダンが起こされて
本人に1通だけ返事を書いていた。2026-11-17 本人「コメントした修正をやった後、サイドバーのチャットでも報告が来るのはいらない。
どういう指示で直したかは履歴・記憶として重ねて把握しておいてほしいが、チャットで言う必要はない」→ quiet で始める。結果は
指示の欄（instructions/status）に出て、部屋のダンには次の番の冒頭（chat_routes._quiet_job_reports）と room_work_text で届く。
同じ指示を書き直して送った時は、前の回の指示と結果を作業に渡す（足りなかった分を直す）。指示の画面上の印（ピンの点・ペンの線・枠）は、その時刻の完成画面に描いた絵にして渡す。

効果音の一覧（sfx_library / use_sfx）も同じ所に置く: 本人「よく使う効果音を一覧にして、自分で手動で貼れるように」。
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

KIND_LABEL = {
    'marker': 'ピン（画面の1点）',
    'freehand': 'ペンで描いた線',
    'rect': '枠で囲んだ範囲',
    'note': '素材の枠（タイムラインの区間）',
    'clip': '選んだクリップへのコメント',
}


def _fmt(t: float) -> str:
    t = max(0.0, float(t or 0))
    m = int(t // 60)
    return f"{m}:{t - m * 60:04.1f}"


def _content(room_id: str, content_id: str) -> dict[str, Any] | None:
    from app.api import production_asset_routes as par
    return next((c for c in par._read_contents(room_id) if str(c.get('id')) == str(content_id)), None)


def _shape_text(ann: dict[str, Any]) -> str:
    kind = str(ann.get('kind') or '')
    data = ann.get('data') if isinstance(ann.get('data'), dict) else {}
    pct = lambda v: f"{float(v or 0) * 100:.0f}%"  # noqa: E731
    if kind == 'marker' and isinstance(data.get('point'), dict):
        p = data['point']
        return f"画面の左から{pct(p.get('x'))}・上から{pct(p.get('y'))}の点"
    if kind == 'rect':
        return (f"画面の左{pct(data.get('x'))}・上{pct(data.get('y'))}から、幅{pct(data.get('width'))}・"
                f"高さ{pct(data.get('height'))}の枠")
    if kind == 'freehand' and isinstance(data.get('points'), list) and data['points']:
        xs = [float(p.get('x', 0)) for p in data['points'] if isinstance(p, dict)]
        ys = [float(p.get('y', 0)) for p in data['points'] if isinstance(p, dict)]
        if xs and ys:
            return (f"画面の左{pct(min(xs))}〜{pct(max(xs))}・上{pct(min(ys))}〜{pct(max(ys))}にペンで描いた線"
                    "（形は添付の絵の赤い線）")
    return ''


def _draw_marks(src: Path, dest: Path, ann: dict[str, Any]) -> bool:
    """完成画面の絵に、本人が置いた印（点・線・枠）を赤で描く。"""
    from PIL import Image, ImageDraw
    img = Image.open(src).convert('RGB')
    w, h = img.size
    d = ImageDraw.Draw(img)
    lw = max(3, round(min(w, h) / 160))
    data = ann.get('data') if isinstance(ann.get('data'), dict) else {}
    kind = str(ann.get('kind') or '')
    red = (255, 40, 40)
    if kind == 'marker' and isinstance(data.get('point'), dict):
        x, y = float(data['point'].get('x', 0)) * w, float(data['point'].get('y', 0)) * h
        r = max(10, round(min(w, h) / 40))
        d.ellipse([x - r, y - r, x + r, y + r], outline=red, width=lw)
        d.ellipse([x - 3, y - 3, x + 3, y + 3], fill=red)
    elif kind == 'rect':
        x, y = float(data.get('x', 0)) * w, float(data.get('y', 0)) * h
        d.rectangle([x, y, x + float(data.get('width', 0)) * w, y + float(data.get('height', 0)) * h], outline=red, width=lw)
    elif kind == 'freehand' and isinstance(data.get('points'), list):
        pts = [(float(p.get('x', 0)) * w, float(p.get('y', 0)) * h) for p in data['points'] if isinstance(p, dict)]
        if len(pts) > 1:
            d.line(pts, fill=red, width=lw, joint='curve')
    elif kind != 'clip':   # クリップへのコメントは、その時刻の完成画面をそのまま渡す
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest)
    return True


def frame_path(room_id: str, ann: dict[str, Any]) -> Path | None:
    """印を描いた絵を置く場所（ピン・ペン・枠と、クリップへのコメントの時刻の絵）。"""
    if str(ann.get('kind') or '') not in ('marker', 'rect', 'freehand', 'clip'):
        return None
    from app.api import production_asset_routes as par
    safe = ''.join(ch for ch in str(ann.get('id') or uuid.uuid4().hex[:8]) if ch.isalnum() or ch in '-_')[:60]
    return par._room_dir(room_id) / 'instructions' / f"{safe}.png"


def frame_with_marks(room_id: str, content_id: str, ann: dict[str, Any]) -> str | None:
    """その時刻の完成画面（カット・テロップ・重ねた絵を反映）に印を描いた PNG の場所。描けなければ None。"""
    dest = frame_path(room_id, ann)
    if dest is None:
        return None
    content = _content(room_id, content_id)
    seq = ((content or {}).get('timeline') or {}).get('sequence')
    if not isinstance(seq, dict):
        return None
    from app.api import production_asset_routes as par
    from app.services import sequence_window
    out_dir = par._room_dir(room_id) / 'instructions'
    t = float(ann.get('start') or 0)
    data = ann.get('data') if isinstance(ann.get('data'), dict) else {}
    if str(ann.get('kind') or '') == 'clip' and data.get('at') is not None:
        t = float(data.get('at') or t)
    try:
        res = sequence_window.render_frames(room_id, seq, [t], out_dir)
        if not res.get('ok'):
            logger.info('instruction frame not drawn: %s', res.get('error'))
            return None
        raw = Path(res['paths'][0])
        ok = _draw_marks(raw, dest, ann)
        raw.unlink(missing_ok=True)
        return str(dest) if ok else None
    except Exception:  # noqa: BLE001 — 絵が無くても指示は送る
        logger.exception('instruction frame failed')
        return None


def clip_lines(room_id: str, content: dict[str, Any] | None, ann: dict[str, Any]) -> list[str]:
    """選んだクリップと、同じ段で前後につながるクリップを区別して渡す。"""
    data = ann.get('data') if isinstance(ann.get('data'), dict) else {}
    ids = [str(i) for i in (data.get('clip_ids') or []) if i]
    if not ids:
        return []
    seq = ((content or {}).get('timeline') or {}).get('sequence') or {}
    selected = set(ids)
    neighbors: dict[str, None] = {}
    found = {}
    for tr in seq.get('tracks') or []:
        lanes = {}
        for c in tr.get('clips') or []:
            if not c.get('id'):
                continue
            cid = str(c['id'])
            found[cid] = (tr, c)
            lane = c.get('visual_lane')
            lanes.setdefault(c.get('layer', 0) if lane is None else lane, []).append(c)
        for lane_clips in lanes.values():
            lane_clips.sort(key=lambda c: float(c.get('timeline_start') or 0))
            for left, right in zip(lane_clips, lane_clips[1:]):
                l_id, r_id = str(left['id']), str(right['id'])
                if (l_id in selected) != (r_id in selected):
                    neighbors[r_id if l_id in selected else l_id] = None
    names: dict[str, str] = {}
    try:
        from app.api import production_asset_routes as par
        names = {str(a.get('id')): str(a.get('filename') or a.get('label') or '') for a in par._read_assets(room_id)}
    except Exception:  # noqa: BLE001
        pass
    def describe(cid: str) -> str:
        if cid not in found:
            return f"  - {cid}（今のタイムラインに見当たらない。消されたか、ほかの作業が作り直した）"
        tr, c = found[cid]
        bits = [f"id={cid}", f"段={tr.get('type') or c.get('track') or '?'}"
                + (f"（{c.get('visual_lane') if c.get('visual_lane') is not None else c.get('layer')}）" if (c.get('visual_lane') is not None or c.get('layer') is not None) else '')]
        bits.append(f"{_fmt(float(c.get('timeline_start') or 0))}〜{_fmt(float(c.get('timeline_end') or 0))}")
        if c.get('text'):
            bits.append(f"文字「{str(c.get('text'))[:80]}」")
        if c.get('label'):
            bits.append(f"名前「{str(c.get('label'))[:60]}」")
        if c.get('asset_id'):
            nm = names.get(str(c.get('asset_id')), '')
            bits.append(f"素材 {c.get('asset_id')}{f'（{nm}）' if nm else ''} の {float(c.get('source_start') or 0):.2f}〜{float(c.get('source_end') or 0):.2f}秒")
        return '  - ' + ' / '.join(bits)

    out = [describe(cid) for cid in ids]
    if neighbors:
        out.append('- 同じ段で選択の前後にあるクリップ（つながりを確認するための情報）:')
        out.extend(describe(cid) for cid in neighbors)
    return out


def neighbor_lines(content: dict[str, Any] | None, start: float, end: float, skip: set[str] | None = None,
                   margin: float = 3.0, limit: int = 14) -> list[str]:
    """指示の場所の前後（margin 秒）にかかるクリップ。直した所が前後とつながっているかを作業が見られるように渡す
    （2026-11-25 本人「クリップだけ変えても意味ないんよ。次のクリップとつながってないやん」）。"""
    seq = ((content or {}).get('timeline') or {}).get('sequence') or {}
    skip = skip or set()
    rows: list[tuple[float, str]] = []
    for tr in seq.get('tracks') or []:
        for c in tr.get('clips') or []:
            cid = str(c.get('id') or '')
            if not cid or cid in skip:
                continue
            cs, ce = float(c.get('timeline_start') or 0), float(c.get('timeline_end') or 0)
            if ce < start - margin or cs > end + margin:
                continue
            lane = c.get('visual_lane') if c.get('visual_lane') is not None else c.get('layer')
            bits = [f"id={cid}", f"段={tr.get('type') or c.get('track') or '?'}" + (f"（{lane}）" if lane is not None else ''),
                    f"{_fmt(cs)}〜{_fmt(ce)}"]
            if c.get('text'):
                bits.append(f"文字「{str(c.get('text'))[:50]}」")
            elif c.get('label'):
                bits.append(f"名前「{str(c.get('label'))[:40]}」")
            rows.append((cs, '  - ' + ' / '.join(bits)))
    rows.sort(key=lambda r: r[0])
    return [r[1] for r in rows[:limit]]


def earlier_clip_comments(content: dict[str, Any] | None, ann: dict[str, Any], user_id: str) -> list[str]:
    """同じクリップに前に送ったコメントとその結果（足りなかった分を直すため）。"""
    data = ann.get('data') if isinstance(ann.get('data'), dict) else {}
    ids = {str(i) for i in (data.get('clip_ids') or [])}
    anns = ((content or {}).get('timeline') or {}).get('annotations') or []
    out = []
    for a in anns:
        if not isinstance(a, dict) or a.get('kind') != 'clip' or a.get('id') == ann.get('id'):
            continue
        ad = a.get('data') if isinstance(a.get('data'), dict) else {}
        if not ids & {str(i) for i in (ad.get('clip_ids') or [])}:
            continue
        prev = _previous(user_id, a) if ad.get('job_id') else None
        res = (prev or {}).get('result') or '（結果の記録なし）'
        out.append(f"  - 「{str(a.get('note') or '').strip()[:200]}」→ {str(res)[:400]}")
    return out[-5:]


def build_task(ann: dict[str, Any], content_title: str, image: str | None, previous: dict[str, Any] | None = None,
               clips: list[str] | None = None, earlier: list[str] | None = None,
               around: list[str] | None = None) -> str:
    kind = str(ann.get('kind') or '')
    data = ann.get('data') if isinstance(ann.get('data'), dict) else {}
    start = float(ann.get('start') or 0)
    end = float(ann.get('end') if ann.get('end') is not None else start)
    note = str(ann.get('note') or '').strip()
    lines = [
        f"本人がエディターのタイムラインに直接書き込んだ指示（チャットには書いていない）。作品「{content_title}」のタイムラインで、"
        "この指示のとおりに直す。",
        f"- 種類: {KIND_LABEL.get(kind, kind or '指示')}",
        f"- 場所: {_fmt(start)}〜{_fmt(end)}（タイムラインの {start:.2f}〜{end:.2f} 秒）",
    ]
    shape = _shape_text(ann)
    if shape:
        lines.append(f"- 画面の場所: {shape}")
    if kind == 'clip':
        from app.services import prompt_store
        lines.append(prompt_store.text('work/editor-clip-comment'))
        lines.append("- 本人がタイムラインで選んでコメントしたクリップ:")
        lines += clips or ['  - （クリップの記録なし）']
        if earlier:
            lines.append("- 同じクリップに前に送ったコメントと、その時の結果（今回はその続き。前の直しを消さずに足りない所を直す）:")
            lines += earlier
    if kind == 'note' and data.get('mode') == 'find':
        lines.append(f"- 本人の頼み: この区間（{end - start:.1f}秒）に置く映像を、言葉に合う実物の素材から探して取り込み、"
                     "この区間にぴったり置く（Envato などの素材集・本人の素材フォルダ。AIで作らない）。")
    if around:
        lines.append("- この場所の前後3秒にかかるクリップ（上下の段も含む。直した後、ここと切れ目なくつながっているかを見る）:")
        lines += around
    lines.append(f"- 指示の言葉: 「{note}」" if note else "- 指示の言葉: （無し。印と場所から読み取る）")
    if image:
        if kind == 'clip':
            at = float(data.get('at') if data.get('at') is not None else start)
            lines.append(f"- コメントした時の完成画面の絵（{_fmt(at)}）: {image}（Read で開ける。裏で描いているので、まだ無ければ少し待つ。"
                         "描けなかった時は render_frame でその時刻を見る）")
        else:
            lines.append(f"- 印を描いた完成画面の絵: {image}（Read で開ける。赤い印が本人の印。裏で描いているので、"
                         "まだ無ければ少し待つ。描けなかった時は render_frame でその時刻を見て、上の画面の場所を当てる）")
    lines += [
        "",
        "同じ作品では、本人が送ったほかの指示もそれぞれ並行で動いている（parallel_work の list で見られる）。"
        "同じクリップを触る作業があれば、相手の結果を壊さないように直す。",
        "前後と全体: 本人が指した所だけを直して終えない（2026-11-25 本人「クリップだけ変えても意味ないんよ。次のクリップとつながってないやん」"
        "「全体や周辺の編集も合わせて調整する必要がある」）。直した所の前後のクリップ（同じ段の次と前・上下の段で重なる物・"
        "同じ場面の続きの文字や絵）が、時刻・長さ・位置・大きさ・文字の見た目・話の流れでつながるように合わせて直す。"
        "同じ直しが要る所がほかにもあれば、そこも直す。変えないのは、指示とつながりの無い場面と、本人が手で直した形"
        "（位置・大きさは戻さず、時刻だけ合わせる）。",
        "直したら render_frame・probe_audio で実物を確かめる。直した所の中と、前後の切れ目の直前・直後のコマも見る。"
        "最後の返事は、本人に見せる言葉で1〜2文（何をどこに入れたか。前後も合わせて直した時はそれも）。"
        "返事はエディターのこの指示の欄にだけ出て、チャットには出ない（本人がそう望んだ）。",
    ]
    if previous:
        lines[1:1] = [
            "- この指示は、前に同じ場所へ送った指示の書き直し。前の回の直しでは本人が満足していない。前の回の結果を土台に、"
            "足りない所を直す（前の回を消してやり直すのではない）。",
            f"- 前の回の指示: 「{previous.get('note') or '（読めなかった）'}」",
            f"- 前の回の結果: {previous.get('result') or '（記録なし）'}",
        ]
    return '\n'.join(lines)


def _title(ann: dict[str, Any]) -> str:
    note = str(ann.get('note') or '').strip().replace('\n', ' ')
    head = {'marker': 'ピン', 'freehand': 'ペン', 'rect': '枠', 'note': '素材の枠', 'clip': 'コメント'}.get(str(ann.get('kind') or ''), '指示')
    return f"{head} {_fmt(float(ann.get('start') or 0))} {note}"[:40]


_NOTE_RE = re.compile(r"- 指示の言葉: 「(.*?)」\n", re.S)


def _previous(user_id: str, ann: dict[str, Any]) -> dict[str, Any] | None:
    """書き直して送った指示なら、前の回の指示の言葉と結果（画面は送る時に前の job_id を data に持ったまま送ってくる）。"""
    data = ann.get('data') if isinstance(ann.get('data'), dict) else {}
    jid = str(data.get('job_id') or '')
    if not jid:
        return None
    from app.services import command_job_state as state
    s = state.read(jid)
    if not s or s.get('user_id') != user_id:
        return None
    m = _NOTE_RE.search(str(s.get('task') or ''))
    return {'note': m.group(1).strip() if m else '',
            'result': str(s.get('result') or s.get('error') or '').strip()[:1500]}


async def send(user_id: str, asset_room_id: str, content_id: str, ann: dict[str, Any]) -> dict[str, Any]:
    """指示を1つ、作品の部屋の並行作業として始める。{job_id, room_id, state, image}。"""
    import asyncio
    from app.services import editor_rooms, parallel_job_runner
    content = _content(asset_room_id, content_id)
    if not content:
        raise ValueError('作品が見つかりません')
    room = await editor_rooms.ensure_room(user_id, asset_room_id, content_id)
    from app.services import thumbnail_doc
    if thumbnail_doc.is_thumbnail(content):
        return await _send_thumbnail(user_id, asset_room_id, content_id, content, room, ann)
    # 長い作品では完成画面を1枚描くのに十数秒かかる。本人を待たせないよう、作業は先に始め、絵は裏で描く
    # （作業の側が Claude を立ち上げて読みに来るまでに、ほとんどの場合できている）
    dest = frame_path(asset_room_id, ann)
    if dest is not None:
        dest.unlink(missing_ok=True)
        asyncio.get_running_loop().run_in_executor(None, frame_with_marks, asset_room_id, content_id, dict(ann))
    clips = clip_lines(asset_room_id, content, ann) if ann.get('kind') == 'clip' else None
    earlier = earlier_clip_comments(content, ann, user_id) if ann.get('kind') == 'clip' else None
    # 選んだクリップへのコメントは clip_lines が同じ段の前後を渡す。ペン・枠などは前後の一覧が無かったので、ここで渡す
    around = None
    if ann.get('kind') != 'clip':
        try:
            _a0 = float(ann.get('start') or 0)
            _a1 = float(ann.get('end') if ann.get('end') is not None else _a0)
            around = neighbor_lines(content, _a0, _a1)
        except Exception:  # noqa: BLE001
            around = None
    task = build_task(ann, str(content.get('title') or content_id), str(dest) if dest else None, _previous(user_id, ann),
                      clips=clips, earlier=earlier, around=around)
    job = await parallel_job_runner.start(room['room_id'], user_id, task, title=_title(ann), quiet=True)
    from app.services import edit_feedback_sources
    try:
        edit_feedback_sources.clip(asset_room_id, content_id, ann, job['id'])
    except Exception:
        logger.exception('Could not archive submitted clip comment for %s', content_id)
    return {'job_id': job['id'], 'room_id': room['room_id'], 'state': job.get('state'), 'image': str(dest) if dest else None}


# ── サムネへの書き込み指示（app/services/thumbnail_doc.py）──────────────────────────────────
# 本人がサムネの上にペンで丸・矢印・落書きを描き、一言添えて送る。ダンは「動かす・大きさ・色・文字」の話なら部品の
# 数値を直し、「絵を変える」話ならその範囲だけを描き直す。結果は指示の欄にだけ出す（チャットには出さない）。

def thumb_marks_path(room_id: str, ann: dict[str, Any]) -> Path:
    from app.api import production_asset_routes as par
    safe = ''.join(ch for ch in str(ann.get('id') or uuid.uuid4().hex[:8]) if ch.isalnum() or ch in '-_')[:60]
    return par._room_dir(room_id) / 'instructions' / f"{safe}.png"


def _thumb_marks_image(room_id: str, content_id: str, ann: dict[str, Any], dest: Path) -> None:
    from app.services import thumbnail_doc
    data = ann.get('data') if isinstance(ann.get('data'), dict) else {}
    try:
        tmp = dest.with_suffix('.tmp.png')
        thumbnail_doc.render(room_id, content_id, tmp, marks=data.get('marks') or [], out_w=1920)
        tmp.replace(dest)
    except Exception:  # noqa: BLE001 — 絵が無くても指示は送る
        logger.exception('thumbnail marks image failed')


def build_thumb_task(ann: dict[str, Any], content: dict[str, Any], asset_room_id: str, image: str,
                     previous: dict[str, Any] | None = None) -> str:
    data = ann.get('data') if isinstance(ann.get('data'), dict) else {}
    note = str(ann.get('note') or '').strip()
    box = data.get('box') or []
    cid = str(content.get('id'))
    parts = data.get('parts_under') or []
    from app.services.thumbnail_doc import cli
    tool = cli()
    target = str(data.get('target') or '').strip()
    lines = [
        f"本人がエディターでサムネ「{content.get('title') or cid}」に付けたコメント（直しの指示。チャットには書いていない）。"
        + ("部品を選んでコメントした。" if target else "ペンで書き込んでコメントした。"),
        f"- コメントの言葉: 「{note}」" if note else "- コメントの言葉: （無し。書き込みの形から読み取る）",
        f"- 書き込みを描いたサムネの絵: {image}（Read で開ける。赤い線は本人のペンの書き込み、水色の枠はコメントを付けた部品。"
        "サムネの枠の外にある物は絵に入らないことがある。裏で描いているので、無ければ数秒待つ）",
    ]
    if target:
        lines.append(f"- コメントを付けた部品（「これ」「この文字」「この絵」はこの部品）: {target}")
    if len(box) == 4:
        lines.append(f"- 書き込みの範囲（サムネの画素、幅{content.get('timeline', {}).get('thumbnail', {}).get('width', 1920)}基準）: "
                     f"x={box[0]:.0f} y={box[1]:.0f} 幅={box[2]:.0f} 高さ={box[3]:.0f}")
    if parts:
        lines.append(f"- 書き込みの下にある部品（手前から）: {', '.join(str(p) for p in parts)}")
    if data.get('selected') and not target:
        lines.append(f"- 本人がその時に選んでいた部品: {data.get('selected')}")
    lines += [
        "",
        f"このサムネは部品（背景・人物・文字・矢印など）で持っている。直すのは {tool}（mcp__timeline は使わない）:",
        f"- 部品の一覧: {tool} show {asset_room_id} {cid}",
        f"- 数値を直す（位置・大きさ・色・文字・縁・書体・順番・隠す）: {tool} set {asset_room_id} {cid} <部品id> x=… size=… fill=#ffe400 text=…",
        f"- 絵の中身を変える頼み（顔の表情・物を足す・消す）は、その絵の部品の範囲だけを描き直す: "
        f"{tool} repaint {asset_room_id} {cid} <絵の部品id> --box x,y,w,h --prompt \"…\"（範囲の外は変わらない）",
        f"- 直した結果を見る: {tool} render {asset_room_id} {cid}（PNG の場所が出る。Read で開いて確かめる）",
        f"- 上の道具を使わずに自分で絵を作り直す時は、始める前に {tool} busy {asset_room_id} {cid} <部品id> \"何をしているか\" で"
        "本人の画面のその部品に「ダン」の印を出し、保存（thumbnail_doc.save, actor='dan'）の後に "
        f"{tool} busy {asset_room_id} {cid} \"\" done で消す。保存したら {tool} show {asset_room_id} {cid} で自分の直しが残っているか確かめてから返事する。",
        "本人のエディターは保存した瞬間に読み直すので、数値の直しはすぐ本人の目の前で変わる。動かす・大きさ・色・文字の話は、"
        "描き直しを使わずに数値で直す（速く、ほかの所が変わらない）。指示の範囲の外は触らない。",
        "最後の返事は、本人に見せる言葉で1〜2文（何をどう直したか）。返事はエディターのこの指示の欄にだけ出て、チャットには出ない。",
    ]
    if previous:
        lines[1:1] = [
            "- この指示は、前に送った指示の書き直し。前の回の直しでは本人が満足していない。前の回の結果を土台に、足りない所を直す。",
            f"- 前の回の指示: 「{previous.get('note') or '（読めなかった）'}」",
            f"- 前の回の結果: {previous.get('result') or '（記録なし）'}",
        ]
    return '\n'.join(lines)


async def _send_thumbnail(user_id: str, asset_room_id: str, content_id: str, content: dict[str, Any],
                          room: dict[str, Any], ann: dict[str, Any]) -> dict[str, Any]:
    import asyncio
    from app.services import parallel_job_runner
    dest = thumb_marks_path(asset_room_id, ann)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.unlink(missing_ok=True)
    asyncio.get_running_loop().run_in_executor(None, _thumb_marks_image, asset_room_id, content_id, dict(ann), dest)
    task = build_thumb_task(ann, content, asset_room_id, str(dest), _previous_thumb(user_id, ann))
    note = str(ann.get('note') or '').strip().replace('\n', ' ')
    job = await parallel_job_runner.start(room['room_id'], user_id, task, title=f"サムネ {note}"[:40], quiet=True)
    return {'job_id': job['id'], 'room_id': room['room_id'], 'state': job.get('state'), 'image': str(dest)}


def _previous_thumb(user_id: str, ann: dict[str, Any]) -> dict[str, Any] | None:
    return _previous(user_id, ann)


def states(user_id: str, job_ids: list[str]) -> list[dict[str, Any]]:
    """送った指示の進み具合（エディターのピンの色と一言に使う）。"""
    from app.services import command_job_state as state
    from app.services.parallel_job_runner import public
    out = []
    for jid in job_ids[:100]:
        s = state.read(jid)
        if not s or s.get('user_id') != user_id:
            continue
        p = public(s)
        out.append({'job_id': jid, 'state': p['state'], 'label': p['state_label'], 'active': p['active'],
                    'progress': p['last_progress'], 'result': p['result_excerpt']})
    return out


# ── 効果音の一覧 ──────────────────────────────────────────────────────────────────
# ダンが入れた効果音は、作品の部屋ごとに「SE 〜」という名前の音の素材として登録されている。全部の部屋から集めて
# 名前でまとめ、作品で使われた回数の多い順に並べる。

SFX_PREFIX = 'SE '


def _is_sfx(asset: dict[str, Any]) -> bool:
    return asset.get('kind') == 'audio' and str(asset.get('filename') or '').startswith(SFX_PREFIX)


def sfx_library(room_id: str) -> list[dict[str, Any]]:
    from app.api import production_asset_routes as par
    root = par.ASSET_ROOT
    by_name: dict[str, dict[str, Any]] = {}
    here = {str(a.get('filename')): a for a in par._read_assets(room_id) if _is_sfx(a)}
    for d in sorted(p for p in root.iterdir() if p.is_dir()) if root.exists() else []:
        idx = d / 'assets.json'
        if not idx.exists():
            continue
        try:
            rows = json.loads(idx.read_text(encoding='utf-8'))
        except Exception:  # noqa: BLE001
            continue
        sfx = {str(a['id']): a for a in rows if isinstance(a, dict) and _is_sfx(a) and a.get('id')}
        if not sfx:
            continue
        uses: dict[str, int] = {}
        try:
            for c in json.loads((d / 'contents.json').read_text(encoding='utf-8')):
                seq = ((c.get('timeline') or {}).get('sequence') or {}) if isinstance(c, dict) else {}
                for t in seq.get('tracks') or []:
                    for cl in t.get('clips') or []:
                        aid = str(cl.get('asset_id') or '')
                        if aid in sfx:
                            uses[aid] = uses.get(aid, 0) + 1
        except Exception:  # noqa: BLE001
            pass
        for aid, a in sfx.items():
            name = str(a.get('filename'))
            path = Path(par.local_file(str(a.get('local_path') or '')))
            if not path.exists():
                continue
            row = by_name.setdefault(name, {
                'key': f"{d.name}:{aid}", 'name': name[len(SFX_PREFIX):], 'filename': name, 'uses': 0,
                'duration': float((a.get('metadata') or {}).get('duration') or 0),
                'source_room_id': d.name, 'source_asset_id': aid,
            })
            row['uses'] += uses.get(aid, 0)
            if d.name == room_id:   # この作品の部屋に同じ音があれば、そちらを使う
                row.update(key=f"{d.name}:{aid}", source_room_id=d.name, source_asset_id=aid)
    for name, row in by_name.items():
        row['in_room_asset_id'] = str(here[name]['id']) if name in here else None
        row['preview_url'] = (f"/api/v1/production-assets/media?room_id={row['source_room_id']}"
                              f"&asset_id={row['source_asset_id']}&variant=original")
    return sorted(by_name.values(), key=lambda r: (-r['uses'], r['name']))


def use_sfx(room_id: str, source_room_id: str, source_asset_id: str) -> dict[str, Any]:
    """一覧の効果音を、この作品の部屋の素材にする（同じ名前があればそれを返す）。返すのは素材の行。"""
    from app.api import production_asset_routes as par
    src = next((a for a in par._read_assets(source_room_id) if str(a.get('id')) == str(source_asset_id)), None)
    if not src or not _is_sfx(src):
        raise ValueError('効果音が見つかりません')
    rows = par._read_assets(room_id)
    hit = next((a for a in rows if _is_sfx(a) and a.get('filename') == src.get('filename')), None)
    if hit:
        return hit
    if source_room_id == room_id:
        return src
    src_path = Path(par.local_file(str(src.get('local_path') or '')))
    new_id = uuid.uuid4().hex[:12]
    dest = par._room_dir(room_id) / f"sfx_{new_id}{src_path.suffix}"
    shutil.copy2(src_path, dest)
    now = time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime())
    row = {
        'id': new_id, 'room_id': room_id, 'kind': 'audio', 'source_type': 'sfx_library',
        'original_uri': src.get('original_uri') or str(src_path), 'local_path': str(dest),
        'filename': src.get('filename'), 'metadata': dict(src.get('metadata') or {}),
        'status': 'ready', 'created_at': now, 'updated_at': now, 'generated_by': 'owner:sfx_library',
    }
    rows = par._read_assets(room_id)
    rows.append(row)
    par._write_assets(room_id, rows)
    return row


def room_work_text(room_id: str, hours: float | None = None, limit: int = 30) -> str:
    """作品の部屋で、本人がタイムラインから送った指示の作業（並行作業）の一覧。部屋のダンと各作業の前置きに入れる。
    本人「エディターの中のダンは全体の履歴や今何をやっているかを把握している」。部屋は作品ごとなので、既定では
    時間で切らず、この作品で受けた指示と結果の新しい limit 件を履歴として渡す（11/17 結果をチャットに出さなくなったので、
    これと次の番の冒頭が、部屋のダンが指示の履歴を知る道）。"""
    from datetime import datetime, timedelta, timezone
    from app.services import command_job_state as state
    if not room_id or not state.ROOT.exists():
        return ''
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat() if hours else ''
    rows = []
    for p in state.ROOT.glob('*.json'):
        s = state.read(p.stem)
        if not s or s.get('room_id') != room_id or s.get('engine') not in ('parallel', 'make'):
            continue
        active = s.get('state') not in state.TERMINAL
        if not active and (s.get('updated_at') or '') < since:
            continue
        rows.append(s)
    if not rows:
        return ''
    rows.sort(key=lambda s: s.get('created_at') or '')
    label = {'completed': '済み', 'failed': '止まった', 'cancelled': '取り消し'}
    lines = ['## この作品で本人がタイムラインから送った指示と、その作業（古い順。結果は指示の欄に出し、チャットには出していない）',
             'それぞれ別のダンが部屋の会話を引き継いで動かしている。同じクリップを直す時は相手の結果を壊さない。'
             '「今何してる？」には、この一覧と parallel_work の list で答える。']
    for s in rows[-limit:]:
        st = '動いている' if s.get('state') not in state.TERMINAL else label.get(s.get('state'), s.get('state'))
        res = str(s.get('result') or s.get('error') or '').strip().replace('\n', ' ')[:240]
        lines.append(f"- [{st}] {s.get('title') or ''}（id {str(s['id'])[:8]}）" + (f" → {res}" if res and st != '動いている' else ''))
    return '\n'.join(lines)
