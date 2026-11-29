"""Check the actual exported caption pixels against the same glyph fills without decorations."""
from __future__ import annotations

import argparse
import copy
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image


def main(folder: Path, base: str) -> None:
    black = {"color": "#000000", "blur": 3, "dx": 0, "dy": 0, "repeat": 4}
    yellow = "#ffe400"
    red = "#ef2020"
    cases = [
        ("shadow", yellow, {
            "text": "商品が売れる数が増えていけば\n売り上げが増えていく",
            "start": 0, "end": 3, "time": 1,
            "words": [{"text": "商品が売れる数が増えていけば\n", "start": 0, "end": 2},
                      {"text": "売り上げが増えていく", "start": 2, "end": 3}],
            "design": {"font": "kozuka-heavy", "fontSize": 1.4, "color": "#000000",
                       "animation": "typewriter", "outlineWidth": 0,
                       "shadow": {**black, "color": "#ffffff"},
                       "colorSpans": [{"s": 3, "e": 7, "color": yellow, "scale": 1.12, "shadow": black}]},
        }),
        ("stroke", red, {
            "text": "申込金額は未定", "time": 1,
            "design": {"font": "noto-sans", "fontSize": 2, "color": "#ffffff",
                       "outlineWidth": 4, "letterSpacing": -0.12,
                       "colorSpans": [{"s": 2, "e": 4, "color": red, "scale": 1.2}]},
        }),
    ]
    items = []
    for name, _, caption in cases:
        reference = copy.deepcopy(caption)
        for style in [reference["design"], *reference["design"]["colorSpans"]]:
            style["outlineWidth"] = 0
            style.pop("shadow", None)
        for variant, item in [("actual", caption), ("fill", reference)]:
            items.append({**item, "png": str(folder / f"{name}-{variant}.png")})
    spec = folder / "spec.json"
    spec.write_text(json.dumps({"outW": 1920, "outH": 1080, "web_base": base, "items": items}))
    renderer = Path(__file__).with_name("render_caption_pngs.py")
    subprocess.run([sys.executable, str(renderer), str(spec)], check=True)
    for name, color, _ in cases:
        def pixels(variant: str):
            with Image.open(folder / f"{name}-{variant}.png") as im:
                return np.asarray(im.convert("RGBA")).astype(int)
        actual, fill = pixels("actual"), pixels("fill")
        rgb = np.array(list(bytes.fromhex(color[1:])))
        ink = (np.max(abs(fill[:, :, :3] - rgb), axis=2) <= 1) & (fill[:, :, 3] >= 254)
        covered = ink & ((np.max(abs(actual[:, :, :3] - rgb), axis=2) > 4) | (actual[:, :, 3] < 250))
        # The preview must keep both the fill and the surrounding decoration.
        surround = (fill[:, :, 3] == 0) & (actual[:, :, 3] > 128)
        if ink.sum() < 500 or surround.sum() < 500:
            raise AssertionError(f"{name}: missing text or decoration")
        if covered.any():
            raise AssertionError(f"{name}: {covered.sum()} opaque fill pixels were covered")
        print(f"{name}: all {ink.sum()} opaque fill pixels are visible")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-base", default="http://127.0.0.1:3000")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="caption-paint-") as folder:
        main(Path(folder), args.web_base)
