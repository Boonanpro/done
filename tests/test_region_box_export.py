"""書き出しの枠（frame）と塗り（solid）が画面と同じ形で描かれる（以前はぼかしになっていた）。"""
import subprocess

from app.api import production_asset_routes as par


def _draw(*chains):
    g = "color=c=white:s=1920x1080:d=1[v0]"
    last = "v0"
    for i, (x, y, w, h, style, clip) in enumerate(chains, 1):
        f, last = par._box_chain(last, i, x, y, w, h, 1920, 1080, 0, 2, style, clip)
        g += ";" + f
    out = "/tmp/test_region_box.png"
    subprocess.run([par._ffmpeg(), "-v", "error", "-y", "-filter_complex", g, "-map", f"[{last}]",
                    "-frames:v", "1", out], check=True)
    from PIL import Image
    return Image.open(out).convert("RGB")


def test_frame_draws_outline_outside_region_and_solid_fills():
    im = _draw((400, 300, 500, 100, "frame", {"effect_color": "#ff2a2a", "effect_strength": 6}),
               (400, 600, 500, 8, "solid", {"effect_color": "#f00"}))
    assert im.getpixel((397, 350)) == (255, 42, 42)      # 枠の線（範囲の外側）
    assert im.getpixel((600, 350)) == (255, 255, 255)    # 枠の中は元の絵のまま
    assert im.getpixel((600, 603)) == (255, 0, 0)        # 塗り
    assert im.getpixel((600, 620)) == (255, 255, 255)


def test_defaults_match_preview():
    f, _ = par._box_chain("v", 1, 0, 0, 10, 10, 1920, 1080, 0, 1, "frame", {})
    assert "0xffe14d" in f and ":t=4:" in f
    f, _ = par._box_chain("v", 1, 0, 0, 10, 10, 1920, 1080, 0, 1, "solid", {"effect_color": "bad"})
    assert "0x000000" in f and "t=fill" in f
