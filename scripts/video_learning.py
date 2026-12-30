"""本人の動画への指摘を記録し、編集の手順書（talking-demo-editing）を育てる（app/services/video_learning.py）。

  python scripts/video_learning.py pending  [--room <部屋>]          前の動画の後の、扱いがまだの本人の発言
  python scripts/video_learning.py record   [--room <部屋>] --feedback <id> … [--other <id> …] [--rest-other]
                                            --applied "<全編のどこに同じ決まりを当てはめたか>" [--video "<版>"]
  python scripts/video_learning.py record   … --direction <id …>     作る前の指示・参考（参考動画・サムネの見本）
  python scripts/video_learning.py sweep    --room <部屋>             エディターの部屋の本人の言葉を裏で仕分けて記録
  python scripts/video_learning.py evidence --job <id> --output <JSON>    学習の仕事が読む証拠
  python scripts/video_learning.py complete --job <id> --report <JSON>    学習の仕事の報告書を確かめて終える
  python scripts/video_learning.py tails    --room <素材の部屋> --work <作品>   語尾が切れたつなぎ目と直す時刻
  python scripts/video_learning.py status

--room を省くと、この部屋（video_learning.room_from_env）。
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import video_learning as V  # noqa: E402


def _room(value):
    room = value or V.room_from_env()
    if not room:
        raise SystemExit('--room が要る（この番の部屋が分からない）')
    return room


def main(argv=None):
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest='action', required=True)
    s = sub.add_parser('pending'); s.add_argument('--room')
    s = sub.add_parser('record'); s.add_argument('--room')
    s.add_argument('--feedback', nargs='*', default=[]); s.add_argument('--other', nargs='*', default=[])
    s.add_argument('--direction', nargs='*', default=[])
    s.add_argument('--rest-other', action='store_true'); s.add_argument('--applied', default=''); s.add_argument('--video', default='')
    s = sub.add_parser('sweep'); s.add_argument('--room', required=True)
    s = sub.add_parser('evidence'); s.add_argument('--job', required=True); s.add_argument('--output', required=True)
    s = sub.add_parser('complete'); s.add_argument('--job', required=True); s.add_argument('--report', required=True)
    sub.add_parser('status')
    s = sub.add_parser('tails', help='声のつなぎ目を元の録画と比べ、語尾が切れた所と直す時刻を出す')
    s.add_argument('--room', required=True, help='素材の部屋'); s.add_argument('--work', required=True, help='作品ID')
    for name in ('brief', 'check', 'score', 'review'):
        s = sub.add_parser(name)
        s.add_argument('--room', required=True, help='素材の部屋')
        s.add_argument('--work', required=True, help='作品ID')
        if name == 'brief':
            s.add_argument('--case', required=True)
            s.add_argument('--editor', help='制作の部屋')
            s.add_argument('--output', help='展開した資料の保存先')
        if name in ('check', 'review'):
            s.add_argument('--report', required=True)
    a = p.parse_args(argv)
    if a.action == 'tails':
        from app.services import speech_cuts, video_first_draft as D
        try:
            rows = D.tails(a.room, a.work)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print('\n'.join([*map(speech_cuts.describe, rows), f'[video_learning] tails={len(rows)}']))
        return
    if a.action in ('brief', 'check', 'score', 'review'):
        from app.services import video_first_draft as D
        try:
            if a.action == 'brief':
                from app.services.editor_rooms import feedback_scope
                editor = _room(a.editor)
                scope = feedback_scope(editor)
                # サムネは、動画の制作の部屋からも照らせる
                owner = (a.room, D.content(a.room, a.work).get('video_id') or a.work)
                if scope not in ((a.room, a.work), owner):
                    raise ValueError('制作の部屋と作品が一致しません')
                out = D.start(a.room, a.work, a.case, editor)
                if a.output:
                    with open(a.output, 'x', encoding='utf-8') as stream:
                        os.fchmod(stream.fileno(), 0o600)
                        json.dump(out, stream, ensure_ascii=False, indent=2)
                    out = {k: out[k] for k in ('case', 'revision', 'sequence', 'checks', 'violations', 'borrowed', 'carry', 'waiting')}
            elif a.action == 'score':
                out = D.score(a.room, a.work)
            else:
                report = json.loads(Path(a.report).read_text(encoding='utf-8'))
                fn = D.verify if a.action == 'check' else D.score
                out = fn(a.room, a.work, report)
            print(json.dumps(out, ensure_ascii=False, indent=1))
        except (KeyError, OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
    elif a.action == 'pending':
        rows = V.pending(_room(a.room), before_first=True)
        for m in rows:
            text = ' '.join((m.get('content') or '').split())
            print(f"{m['id']}  {m.get('created_at', '')[:16]}  {text[:160]}")
        print(f'[video_learning] pending={len(rows)}')
    elif a.action == 'record':
        out = V.record(_room(a.room), a.feedback, a.other, a.applied, a.video, a.rest_other, direction=a.direction)
        print(json.dumps(out, ensure_ascii=False))
        if out['still_open']:
            print('[video_learning] まだ扱いの決まっていない発言があります: ' + ' '.join(out['still_open']))
    elif a.action == 'sweep':
        from datetime import datetime
        try:
            out = V.sweep(a.room)
        except Exception as exc:  # noqa: BLE001 — 次のターンの終わりにまた試す
            out = {'error': f'{type(exc).__name__}: {exc}'}
        print(datetime.now().isoformat(timespec='seconds'), a.room[:8], json.dumps(out, ensure_ascii=False), flush=True)
    elif a.action == 'evidence':
        out = Path(a.output)
        out.write_text(json.dumps(V.evidence(a.job), ensure_ascii=False, indent=1), encoding='utf-8')
        out.chmod(0o600)
        print(out)
    elif a.action == 'complete':
        print(json.dumps(V.complete(a.job, json.loads(Path(a.report).read_text(encoding='utf-8'))), ensure_ascii=False))
    else:
        print(json.dumps(V.status(), ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
