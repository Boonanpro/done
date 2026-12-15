"""場面の実例集に「直す前／直した後」の組を足す。

使い方: /Users/mikihonda/dan-venv/bin/python add_pairs.py <組の定義.json> [--no-image]
組の定義は並び。1組の形:
  {"work": "作品ID", "aspect": "caption", "basis": "採用した発言ID・版と場面",
   "id": "nk-yt-05-wholebody",          # 案件の頭文字-動画-番号-短い名前（同じ id は上書き）
   "kind": "考え方・範囲を絵にする",       # 場面の働き（INDEX.md の見出し。あれば同じ言葉を使う）
   "case": "中村さん", "video": "YouTube「今までありがとう。」",
   "role": "その場面で話していること（一言）",
   "before": "/絶対パス/直す前.jpg", "before_crop": [x, y, w, h], "before_label": "Loom 6:30",
   "after": "/絶対パス/直した後.jpg", "after_crop": null, "after_label": null,   # 直した版が無ければ after を省き aim に目標を書く
   "words": "みきさんの言葉（そのまま）", "summary": false,   # 言葉が要約なら summary: true
   "lesson": "直した後が良い理由（この動画の中身を消しても通る言い方で）",
   "loom": "https://www.loom.com/share/..."}
良い例だけ（直す前が無い）なら "good_only": true（2枚）か "single": true（1枚）。
直した後のコマは、エディターの作品なら render_frame で描いた絵、書き出した動画なら ffmpeg で取ったコマを使う。
"""
import json, sys, textwrap
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
EX = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(EX.parents[3]))
from app.services.video_first_draft import exclusions, rejected  # noqa: E402
F, F3 = '/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc', '/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc'
W, H = 640, 360
GREEN, RED = (20, 110, 60), (150, 30, 30)


def load(p, crop=None):
    im = Image.open(p).convert('RGB')
    if crop:
        x, y, w, h = crop
        im = im.crop((x, y, x + w, y + h))
    im.thumbnail((W, H))
    bg = Image.new('RGB', (W, H), (24, 24, 24))
    bg.paste(im, ((W - im.width) // 2, (H - im.height) // 2))
    return bg


def wrap(s, n):
    out = []
    for para in s.split('\n'):
        out += textwrap.wrap(para, n) or ['']
    return out


def make(e):
    single, good = e.get('single'), e.get('good_only')
    b = load(e['before'], e.get('before_crop'))
    a = load(e['after'], e.get('after_crop')) if e.get('after') else None
    n = 22 if single else 44
    words = wrap(('みきさんの決まり（要約）: ' + e['words']) if e.get('summary') else ('みきさん「' + e['words'] + '」'), n)
    lesson = wrap('→' + e['lesson'], n)
    im = Image.new('RGB', (W if single else W * 2 + 12, 48 + H + 30 * (len(words) + len(lesson)) + 30), (250, 248, 243))
    d = ImageDraw.Draw(im)
    f, f3 = ImageFont.truetype(F, 22), ImageFont.truetype(F3, 21)
    d.text((10, 12), e['before_label'] if single or good else f"直す前（{e.get('before_label', '')}）", font=f,
           fill=GREEN if single or good else RED)
    im.paste(b, (0, 48))
    if not single:
        d.text((W + 22, 12), e.get('after_label') or ('直した後' if a else 'めざす水準（まだ直した版なし）'), font=f, fill=GREEN)
        if a:
            im.paste(a, (W + 12, 48))
        else:
            d.rectangle((W + 12, 48, W * 2 + 12, 48 + H), fill=(235, 232, 225))
            for i, line in enumerate(wrap(e.get('aim', ''), 26)):
                d.text((W + 32, 70 + i * 30), line, font=f3, fill=(60, 60, 60))
    y = 48 + H + 12
    for line in words:
        d.text((12, y), line, font=f, fill=(30, 30, 30)); y += 30
    for line in lesson:
        d.text((12, y), line, font=f3, fill=GREEN); y += 30
    (EX / 'img').mkdir(exist_ok=True)
    im.save(EX / 'img' / f"{e['id']}.jpg", quality=82)


HEAD = '''# 場面の実例集（直す前と直した後）

みきさんが場面ごとに直した所を、直す前・直した後（またはめざす水準）・みきさんの言葉の組で集めた物。
各組の絵は `img/<id>.jpg`。左が直す前、右が直した後。下にみきさんの言葉と、直した後が良い理由。
組の元の情報（案件・動画・Loom の場所）は `pairs.json`。足すのは `tools/add_pairs.py`（使い方はその頭）。

## 使い方

1. 動画の発言を場面に分け、それぞれの場面の「働き」（下の見出し）を決める。
2. その働きの組の絵を開く。同じ案件の組を先に、無ければ他の案件の同じ働きの組を見る。
3. 組の右の絵を「この分かりやすさの水準」として、この動画の中身（その人の実物の写真・資料・数字）で作る。絵や配置をそのまま写さない。色・書体・音は、その案件の決まり（references/）に従う。
4. 作った場面の完成画面を組の左右と並べ、左（直す前）と同じ不都合が残っていないかを見る。
5. 本人が採用した範囲だけを足す。[失敗と分かった範囲](excluded.json) は手本に使わない。買ったSNSの回は画面の直しだけを参考にし、カットは除く。
'''


def write_index(pairs):
    rules = exclusions(EX)
    pairs = [p for p in pairs if not rejected(p, rules)]
    kinds = {}
    for e in pairs:
        kinds.setdefault(e['kind'], []).append(e)
    lines = [HEAD]
    for k, es in kinds.items():
        lines += [f'## {k}', '']
        for e in es:
            lines.append(f"- **{e['id']}**（{e['case']}・{e['video']}）{e['role']}。{e['lesson']}  ")
            lines.append(f"  {'みきさんの決まり（要約）' if e.get('summary') else 'みきさん'}「{e['words']}」 → `img/{e['id']}.jpg`")
        lines.append('')
    (EX / 'INDEX.md').write_text('\n'.join(lines), encoding='utf-8')


def main():
    new = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    path = EX / 'pairs.json'
    pairs = json.loads(path.read_text(encoding='utf-8')) if path.exists() else []
    rules = exclusions(EX)
    for e in new:
        if rejected(e, rules):
            raise SystemExit(f"{e['id']}: 本人がこの範囲を失敗としたため実例に使えません")
        if not all(str(e.get(k) or '').strip() for k in ('work', 'aspect', 'basis')):
            raise SystemExit('作品ID work・適用範囲 aspect・採用根拠 basis が必要です')
    for e in new:
        for key in ('id', 'kind', 'case', 'video', 'role', 'before', 'before_label', 'words', 'lesson'):
            if not str(e.get(key) or '').strip():
                raise SystemExit(f"{e.get('id')}: {key} が空")
        if '--no-image' not in sys.argv:
            make(e)
        keep = {k: v for k, v in e.items() if k not in ('before', 'after', 'before_crop', 'after_crop')}
        pairs = [p for p in pairs if p['id'] != e['id']] + [keep]
        print('足した:', e['id'])
    path.write_text(json.dumps(pairs, ensure_ascii=False, indent=1), encoding='utf-8')
    write_index(pairs)
    print(len(pairs), '組')


if __name__ == '__main__':
    main()
