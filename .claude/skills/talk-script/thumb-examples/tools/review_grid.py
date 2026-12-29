"""サムネの比較用紙を作る。元の画像やエディターには書き込まない。"""
import argparse
import json
import random
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps


def contact_sheet(rows, width, duration):
    height = round(width * 9 / 16)
    gap = 10
    page = Image.new("RGB", (3 * (width + gap) - gap, len(rows) * (height + gap) - gap), "#161616")
    font = ImageFont.truetype("/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc", 13)
    draw = ImageDraw.Draw(page)
    for i, row in enumerate(rows):
        for j, path in enumerate(row):
            x, y = j * (width + gap), i * (height + gap)
            with Image.open(path) as im:
                tile = ImageOps.pad(ImageOps.exif_transpose(im).convert("RGB"),
                                    (width, height), method=Image.Resampling.LANCZOS)
            page.paste(tile, (x, y))
            # 全画像で同じ幅を隠す。比較用の仮表示で、競合の実際の尺ではない。
            end = (x + width - 4, y + height - 4)
            left = end[0] - round(draw.textlength(duration, font=font)) - 8
            draw.rounded_rectangle((left, end[1] - 19, *end), 3, fill="#111111")
            draw.text((left + 4, end[1] - 10), duration, font=font, anchor="lm", fill="white")
    return page


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="未使用の出力先")
    parser.add_argument("--peers", nargs="+", type=Path, required=True, help="同じ題材の競合画像")
    parser.add_argument("--drafts", nargs="+", type=Path, required=True, help="比較する自分の案")
    parser.add_argument("--time", default="12:34", help="右下の表示を試す長さ")
    parser.add_argument("--seed", type=int, help="並び順を再現するときに指定")
    args = parser.parse_args()
    if len(args.peers) < 2 or not re.fullmatch(r"(?:\d+:)?\d{1,2}:[0-5]\d", args.time):
        parser.error("競合は2枚以上、時間は分:秒または時:分:秒で指定してください")
    paths = args.peers + args.drafts
    if len(set(p.resolve() for p in paths)) != len(paths):
        parser.error("同じファイルが重複しています")
    if args.output.exists():
        parser.error("前の比較を残すため新しい出力先を指定してください")
    rng = random.Random(args.seed)
    rng.shuffle(args.drafts)
    rng.shuffle(args.peers)
    rows, key = [], []
    for i, draft in enumerate(args.drafts):
        peers = [args.peers[k % len(args.peers)] for k in (2*i, 2*i+1)]
        row = peers.copy()
        col = rng.randrange(3)
        row.insert(col, draft)
        rows.append(row)
        key.append(dict(row=i+1, column=col+1, files=[str(p.resolve()) for p in row],
                        layout="", read168="", read360="", difference="", evidence="",
                        decision="", reason=""))
    pages = {w: contact_sheet(rows, w, args.time) for w in (168, 360)}
    args.output.mkdir(parents=True)
    for w, page in pages.items():
        page.save(args.output / f"{w}.png")
    (args.output / "review.json").write_text(json.dumps(key, ensure_ascii=False, indent=2) + "\n",
                                            encoding="utf-8")


if __name__ == "__main__":
    main()
