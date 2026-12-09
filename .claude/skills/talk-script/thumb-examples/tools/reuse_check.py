"""サムネの組み立てで、前の動画・別の案件の素材を使い回していないかを書き出す。

使い方: /Users/mikihonda/dan-venv/bin/python reuse_check.py <作業フォルダ> [--against <前のサムネのフォルダ> ...]

書き出す物は2種類:
  1. 外から持ってきた絵: 作業フォルダの中の組み立ての台本（.py .jsx .js .json .html .md）が名前を書いている絵のうち、
     作業フォルダの外にある物。
  2. 中身が同じ絵: 作業フォルダの中の絵（出来上がりの out/ は除く）のうち、前のサムネのフォルダの絵と
     中身が同じか、縮めたり切ったりしても見た目がほぼ同じ物（64ビットの差分ハッシュで6ビット以内）。
     前のサムネのフォルダは ../past_dirs.txt（add_pairs.py が組を足すたびに増える）と --against で渡した物。

出た物を使い続けるなら、設計ページにその理由を書き、本人に見せる時に「前の素材を使った所」と一言添える。
何も出なければ「使い回し無し」と出る。
"""
import re
import sys
from pathlib import Path

from PIL import Image

IMG = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.tif', '.tiff', '.heic'}
SCRIPT = {'.py', '.jsx', '.js', '.json', '.html', '.md', '.txt', '.sh'}
EX = Path(__file__).resolve().parent.parent
PATH_RE = re.compile(r"""['"`(]([^'"`()\n]+?\.(?:png|jpe?g|webp|gif|tiff?|heic))['"`)]""", re.I)
STR_RE = re.compile(r"""['"]([^'"\n]{2,300})['"]""")
MAX_FILES = 4000


def dhash(p):
    try:
        im = Image.open(p).convert('L').resize((9, 8), Image.LANCZOS)
    except Exception:
        return None
    px = list(im.tobytes())
    v = 0
    for r in range(8):
        for c in range(8):
            v = (v << 1) | (px[r * 9 + c] > px[r * 9 + c + 1])
    return v


def images(root, skip_out=False):
    n = 0
    for p in root.rglob('*'):
        if p.suffix.lower() not in IMG or not p.is_file():
            continue
        if skip_out and 'out' in p.relative_to(root).parts[:-1]:
            continue
        n += 1
        if n > MAX_FILES:
            break
        yield p


def inside(p, root):
    try:
        p.resolve().relative_to(root)
        return True
    except ValueError:
        return False


def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    work = Path(sys.argv[1]).resolve()
    against = [Path(a).resolve() for a in sys.argv[sys.argv.index('--against') + 1:]] if '--against' in sys.argv else []
    pd = EX / 'past_dirs.txt'
    if pd.exists():
        against += [Path(x.strip()) for x in pd.read_text(encoding='utf-8').split('\n') if x.strip()]
    against = [a for a in dict.fromkeys(against) if a.exists() and not inside(a, work) and not inside(work, a)]

    found = []
    # 1. 台本が名前を書いている、外の絵
    for s in work.rglob('*'):
        if s.suffix.lower() not in SCRIPT or not s.is_file() or s.stat().st_size > 2_000_000:
            continue
        text = s.read_text(encoding='utf-8', errors='ignore')
        # 台本の中のフォルダの文字（T = '/…/thumbnail/' のように置いて、後で足して使う形も拾う）
        dirs = [s.parent]
        for m in STR_RE.finditer(text):
            q = Path(m.group(1).strip()).expanduser()
            if q.is_absolute() and q.is_dir():
                dirs.append(q)
        for m in PATH_RE.finditer(text):
            raw = m.group(1).strip().lstrip('/') if not Path(m.group(1).strip()).expanduser().is_absolute() else m.group(1).strip()
            cands = [Path(raw).expanduser()] if Path(raw).expanduser().is_absolute() else [d / raw for d in dirs]
            for p in cands:
                if p.exists():
                    if not inside(p, work):
                        found.append(('外から持ってきた絵', str(p.resolve()), f'{s.relative_to(work)} が読んでいる'))
                    break

    # 2. 前のサムネのフォルダと中身が同じ絵
    past = []
    for a in against:
        for p in images(a):
            h = dhash(p)
            if h is not None:
                past.append((h, p))
    for p in images(work, skip_out=True):
        h = dhash(p)
        if h is None:
            continue
        for ph, pp in past:
            if bin(h ^ ph).count('1') <= 6:
                found.append(('前の素材と同じ絵', str(p.relative_to(work)), f'{pp} とほぼ同じ'))
                break

    seen = set()
    for kind, what, why in found:
        if (kind, what) in seen:
            continue
        seen.add((kind, what))
        print(f'{kind}: {what}  （{why}）')
    if not seen:
        print('使い回し無し（照らした前のフォルダ', len(against), 'か所）')
    else:
        print(f'\n{len(seen)} 件。使うなら設計ページに理由を書き、本人に「前の素材を使った所」と添える。理由が無ければ作り直す。')


if __name__ == '__main__':
    main()
