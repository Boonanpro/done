"""Render designed captions to transparent PNGs by screenshotting the Next.js /caption-frame
route. Called by the export pipeline (app/api/production_asset_routes.py) as a subprocess so
Playwright runs fully isolated from the render thread / asyncio loop.

Usage:  python scripts/render_caption_pngs.py <spec.json>

spec.json = {
  "outW": 1080, "outH": 1920,
  "web_base": "http://127.0.0.1:3000",
  "items": [
    # static caption -> single PNG
    {"png": "C:/abs/cap0.png", "text": "...", "time": 0.0, "design": {...}, "words": [...]},
    # animated caption -> PNG sequence 00000.png.. in seq_dir, sampled at fps over [start,end]
    # (or over [sample_start,sample_end] inside it when given)
    {"seq_dir": "C:/abs/cap1_seq", "text": "...", "start": 1.0, "end": 3.5, "fps": 20,
     "design": {...}, "words": [...]}
  ]
}

Because the route renders the SAME <CaptionLayer> as the live editor preview, the PNGs match the
timeline. Prints one line per item: "OK ..." or "FAIL ...". Exit 0 if all succeeded.
"""
import base64
import bisect
import json
import math
import os
import shutil
import sys
import time
from pathlib import Path

_DBG_PATH = os.environ.get("RENDER_CAPTION_DEBUG_LOG") or ""
_T0 = time.time()


def _dbg(msg: str) -> None:
    """Stage log for hang forensics (in-job bakes stalled at an unknown step for
    180s while the same spec finished in 2s from a shell). Enabled via env only."""
    if not _DBG_PATH:
        return
    try:
        with open(_DBG_PATH, "a", encoding="utf-8") as f:
            f.write(f"+{time.time() - _T0:7.2f}s {msg}\n")
    except OSError:
        pass


def caption_payload(out_w: int, out_h: int, item: dict, time_val: float) -> dict:
    return {
        "outW": out_w,
        "outH": out_h,
        "time": float(time_val),
        "captions": [{
            "text": str(item.get("text") or ""),
            "start": float(item.get("start") or 0.0),
            "end": float(item.get("end") or 1e9),
            "design": item.get("design") or {},
            "words": item.get("words") or [],
        }],
    }


def wait_for_caption(page):
    page.wait_for_selector("body[data-caption-ready='1'], body[data-caption-font-error]",
                           state="attached", timeout=30000)
    error = page.locator("body").get_attribute("data-caption-font-error")
    if error:
        raise RuntimeError(error)


def reveal_boundaries(item: dict) -> list[float] | None:
    """Times at which a typewriter PNG can change (same clock as CaptionLayer).
    Include both word clocks to cover legacy words that the preview shifts to the
    caption start. Extra boundaries only cost a screenshot."""
    if (item.get("design") or {}).get("animation") != "typewriter":
        return None
    start, end = float(item["start"]), float(item["end"])
    times = [start, end]
    # CaptionLayer gates visibility by its nearest frame (the page defaults to 30fps).
    times.extend((math.floor(t * 30 + 0.5) - 0.5) / 30 for t in (start, end))
    words = item.get("words") or []
    if words:
        try:
            starts = [float(word["start"]) for word in words]
        except (KeyError, TypeError, ValueError):
            return None
        times.extend(starts)
        times.extend(t + start - starts[0] for t in starts)
    return sorted(times)


def render_scene(page, web_base: str, out_w: int, out_h: int, item: dict) -> None:
    """An editable scene clip: the same sandboxed frame the editor preview draws, one transparent
    PNG per output frame. Frame f is the scene at scene_t0 + f/fps (the frame's own time, the
    HyperFrames rule), and each screenshot waits until the frame has confirmed that time."""
    fps = float(item.get("fps") or 30)
    n = int(item.get("frames") or 1)
    t0 = float(item.get("scene_t0") or 0)
    seq = Path(item["seq_dir"])
    seq.mkdir(parents=True, exist_ok=True)
    payload = {"outW": out_w, "outH": out_h, "time": t0,
               "captions": [{"id": str(item.get("clip_id") or "scene"), "text": "", "start": 0.0, "end": 1e9,
                             "design": {}, "scene": item["scene"], "placement": item.get("placement"),
                             "placementOrigin": t0 - float(item.get("placement_offset") or 0)}]}
    raw = base64.urlsafe_b64encode(json.dumps({**payload, "captions": []}, ensure_ascii=False).encode("utf-8")).decode("ascii")
    page.goto(f"{web_base.rstrip('/')}/caption-frame?p={raw}", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_function("() => typeof window.__setCaptionPayload === 'function'", timeout=15000)
    page.evaluate("(p) => window.__setCaptionPayload(p)", payload)
    page.wait_for_selector("[data-scene-ready]", state="attached", timeout=30000)
    if page.get_attribute("[data-scene-ready]", "data-scene-ready") != "true":
        raise RuntimeError("scene frame failed to draw")
    previous_time = None
    duration = float(item["scene"]["duration"])
    for f in range(n):
        t = t0 + f / fps
        source_time = min(duration, max(0.0, t))
        if source_time == previous_time and not (item.get("placement") or {}).get("motion_keys"):
            shutil.copyfile(seq / f"{f-1:05d}.png", seq / f"{f:05d}.png")
            continue
        previous_time = source_time
        page.evaluate("(t) => window.__renderCaptionAt(t)", t)
        page.wait_for_function("(t) => Math.abs((window.__nativeSceneTime ?? -1) - t) < 1e-4", arg=source_time, timeout=10000)
        page.screenshot(path=str(seq / f"{f:05d}.png"), omit_background=True,
                        clip={"x": 0, "y": 0, "width": out_w, "height": out_h})
    print(f"OK {seq} (scene {n} frames @ {fps}fps)")


def open_caption_page(page, web_base: str) -> None:
    """A local dashboard swap must not turn designed captions into plain subtitles."""
    from playwright.sync_api import Error
    url = f"{web_base.rstrip('/')}/caption-frame"
    for delay in (0, 1, 2, 4, 8):
        if delay:
            time.sleep(delay)
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if response is None or response.status not in (502, 503, 504):
                return
        except Error as exc:
            if not any(code in str(exc) for code in ("ERR_CONNECTION_REFUSED", "ERR_CONNECTION_RESET")):
                raise
            if delay == 8:
                raise
    raise RuntimeError("caption frame unavailable")


def main() -> int:
    spec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    out_w = int(spec["outW"])
    out_h = int(spec["outH"])
    web_base = str(spec.get("web_base") or "http://127.0.0.1:3000")
    items = spec.get("items") or []
    clip = {"x": 0, "y": 0, "width": out_w, "height": out_h}

    _dbg("spec loaded; importing playwright")
    from playwright.sync_api import sync_playwright

    failures = 0
    _dbg("starting playwright driver")
    with sync_playwright() as pw:
        _dbg("driver up; launching chromium (channel=chrome)")
        browser = pw.chromium.launch(headless=True, channel="chrome", args=["--mute-audio"])
        _dbg("browser up; opening page")
        page = browser.new_page(viewport={"width": out_w, "height": out_h}, device_scale_factor=1)
        open_caption_page(page, web_base)
        wait_for_caption(page)
        page.wait_for_function("() => typeof window.__setCaptionPayload === 'function'", timeout=15000)
        _dbg("page open; rendering items")
        # Resolve the glyphs for a small batch together. Each screenshot still
        # shows just one caption, at its own time and on the original canvas.
        ids = []
        if spec.get("batch_fonts") and 2 <= len(items) <= 64 and not any(item.get("scene") for item in items):
            ids = [str(i) for i in range(len(items))]
            captions = [dict(caption_payload(out_w, out_h, item, 0)["captions"][0], id=key)
                        for key, item in zip(ids, items)]
            page.evaluate("(p) => window.__setCaptionPayload(p)", {
                "outW": out_w, "outH": out_h, "time": 0,
                "captions": captions, "hiddenCaptionIds": ids,
            })
        for i, item in enumerate(items):
            hidden = ids[:i] + ids[i+1:]

            def draw(t):
                page.evaluate("([t, hidden]) => window.__renderCaptionAt(t, hidden)", [t, hidden])

            try:
                if item.get("scene"):
                    render_scene(page, web_base, out_w, out_h, item)
                    continue
                if item.get("seq_dir"):
                    start = float(item.get("start") or 0.0)
                    end = max(start + 0.05, float(item.get("end") or start + 1.0))
                    fps = float(item.get("fps") or 20)
                    # sample_start/sample_end: draw only part of the caption's span (a cut window)
                    if "sample_start" in item:
                        s0 = float(item["sample_start"])
                        n = max(1, math.ceil((float(item["sample_end"]) - s0) * fps - 1e-6))
                    else:
                        s0 = start
                        n = max(1, round((end - start) * fps))
                    seq = Path(item["seq_dir"])
                    seq.mkdir(parents=True, exist_ok=True)
                    if not ids:
                        page.evaluate("(p) => window.__setCaptionPayload(p)", caption_payload(out_w, out_h, item, start))
                    boundaries = reveal_boundaries(item)
                    previous_phase = previous_png = None
                    for f in range(n):
                        t = s0 + (f + 0.5) / fps  # sample mid-frame
                        png = seq / f"{f:05d}.png"
                        phase = bisect.bisect_right(boundaries, t) if boundaries is not None else f
                        # Keep the image2 frame grid without repainting unchanged words.
                        png.unlink(missing_ok=True)
                        if phase == previous_phase and previous_png is not None:
                            try:
                                os.link(previous_png, png)
                            except OSError:
                                shutil.copyfile(previous_png, png)
                        else:
                            draw(t)
                            page.screenshot(path=str(png), omit_background=True, clip=clip)
                            previous_phase, previous_png = phase, png
                    print(f"OK {seq} ({n} frames @ {fps}fps)")
                else:
                    png = item["png"]
                    t = float(item.get("time") or 0)
                    if ids:
                        draw(t)
                    else:
                        page.evaluate("(p) => window.__setCaptionPayload(p)", caption_payload(out_w, out_h, item, t))
                    Path(png).parent.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=png, omit_background=True, clip=clip)
                    _dbg("screenshot done")
                    print(f"OK {png}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"FAIL {item.get('seq_dir') or item.get('png')} {exc}")
        # The isolated browser driver can hang on shutdown even when all PNGs
        # have been written. Bound only shutdown, preserving any render failures.
        status = 1 if failures else 0
        if __name__ == "__main__":
            import threading
            sys.stdout.flush()
            sys.stderr.flush()
            shutdown = threading.Timer(15, os._exit, args=(status,))
            shutdown.daemon = True
            shutdown.start()
        browser.close()
    return status


if __name__ == "__main__":
    sys.exit(main())
