"""Single-clock Mac export. Reuse the editor's per-asset filters and caption renderer.
Only the active clips have decoders; Metal blends them into one continuous stream.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from app.api import production_asset_routes as par
from app.services import sequence_window as sw

log = logging.getLogger(__name__)


def _pkg_config():
    # The service does not always inherit the login shell's Homebrew PATH.
    return shutil.which("pkg-config") or shutil.which("/opt/homebrew/bin/pkg-config")


def build(folder):
    exe = folder / "metal-export"
    flags = subprocess.check_output(
        [_pkg_config(), "--cflags", "--libs", "libavfilter", "libavutil"], text=True, timeout=15)
    subprocess.run(["clang++", "-O3", "-std=c++17", "-fobjc-arc", "-framework", "Foundation",
                    "-framework", "Metal", "-framework", "AVFoundation", "-framework", "CoreMedia",
                    "-framework", "CoreVideo", "-framework", "CoreGraphics", str(Path(__file__).with_suffix(".mm")), *flags.split(),
                    "-o", str(exe)], capture_output=True, check=True, timeout=90)
    subprocess.run([str(exe), "--probe"], check=True, capture_output=True, timeout=30)
    return exe


class Layers:
    def __init__(self, width, height, fps, frames):
        self.w, self.h, self.fps, self.frames = width, height, fps, frames
        self.layers = []
        self.pending = None
        self.camera = None

    def span(self, clip):
        return (max(0, par._frame_index(clip["timeline_start"], self.fps)),
                min(self.frames, par._frame_index(clip["timeline_end"], self.fps)))

    def begin_base(self, filters, clip, index):
        self.end_base(filters)
        self.pending = (clip, len(filters), index)

    def end_base(self, filters):
        if self.pending is not None:
            clip, pos, index = self.pending
            self.layer(clip, filters[pos:], f"v{index}", base=True, hold=bool(clip.get("_hold_previous")))
            if self.camera:
                self.layers[-1]["camera"] = self.camera
                self.camera = None
            self.pending = None

    def camera_source(self, clip, path, start, end, cw, ch, left, top):
        if (path.suffix.lower() in (".mp4", ".mov", ".m4v") and not clip.get("shape")
                and not par._grade_values(clip) and not par._opacity_filter(clip)
                and par._clip_speed(clip) == 1 and not clip.get("effects")):
            self.camera = [str(path), round(start,4), round(end,4), cw, ch, left, top]

    def layer(self, clip, filters, label, span=None, **attrs):
        a, b = span or self.span(clip)
        a, b = max(0, a), min(self.frames, b)
        if b <= a:
            return
        fmt = "yuv420p" if attrs.get("base") else "yuva420p"
        graph = ";".join(filters) + f";[{label}]format={fmt}"
        self.layers.append(dict(a=a, b=b, graph=graph, **attrs))

    @staticmethod
    def captions(clips, w, h, folder, fps):
        # Independent caption artwork, in lane order. No picture or sound is cut here.
        count = min(4, max(1, len(clips) // 12))
        def render(i):
            d = folder / f"captions{i}"
            d.mkdir(exist_ok=True)
            return par._render_caption_overlays(clips[i::count], w, h, d, fps)
        with ThreadPoolExecutor(count) as pool:
            batches = list(pool.map(render, range(count)))
        return [batches[i % count][i // count] for i in range(len(clips))]

    def effect(self, clip):
        a, b = self.span(clip)
        if b <= a:
            return
        region, style = clip["region"], clip.get("style", "gaussian")
        W, H = self.w, self.h
        x = max(0, min(W-2, round(region["x"]*W)))
        y = max(0, min(H-2, round(region["y"]*H)))
        w = max(2, min(W-x, round(region["width"]*W)))
        h = max(2, min(H-y, round(region["height"]*H)))
        duration = (b-a)/self.fps
        if style == "mosaic":
            keys = [dict(k, w=k.get("w", region["width"]), h=k.get("h", region["height"]))
                    for k in clip.get("region_keys") or []]
            if not keys:
                # A static mosaic crops first; a tracked one samples the whole picture.
                x, y, w, h = x & ~1, y & ~1, w & ~1, h & ~1
                rects = [[x, y, x+w, y+h, max(2, w//12), max(2, h//12), x, y, w, h]] * (b-a)
            else:
                keys.sort(key=lambda k: k['t'])
                block = max(2, round(max(k['w'] for k in keys)*W)//12)
                grid = [max(2, W//block), max(2, H//block), 0, 0, W, H]
                fixed = all(max(k[axis] for k in keys) - min(k[axis] for k in keys) < 1e-4
                            for axis in ("w", "h"))
                kw = max(2, min(W, round(keys[0]["w"] * W)))
                kh = max(2, min(H, round(keys[0]["h"] * H)))
                # Clamp each edge before interpolation, as in _kf_expr. Fixed-size
                # regions use a chroma-aligned crop instead of a variable mask.
                edges = [dict(t=k["t"], x=max(0, min(W-kw if fixed else W, round(k["x"]*W))),
                              y=max(0, min(H-kh if fixed else H, round(k["y"]*H))),
                              w=max(0, min(W, round((k["x"]+k["w"])*W))),
                              h=max(0, min(H, round((k["y"]+k["h"])*H)))) for k in keys]
                rects = []
                for i in range(b-a):
                    r = par._key_box_at(edges, i/self.fps)
                    if fixed:
                        left, top = int(r["x"]) & ~1, int(r["y"]) & ~1
                        rects.append([left, top, left+(kw & ~1), top+(kh & ~1), *grid])
                        continue
                    rects.append([max(0, math.ceil(r["x"])), max(0, math.ceil(r["y"])),
                                  min(W, math.floor(r["w"])+1), min(H, math.floor(r["h"])+1), *grid])
            self.layers.append(dict(a=a, b=b, rects=rects))
            return
        if style in ("solid", "frame"):
            graph, out = par._box_chain("input", 0, x,y,w,h,W,H,0,duration,style,clip)
        elif style in ("spotlight", "zoom", "marker"):
            graph, out = par._focus_chain("input", 0, x,y,w,h,W,H,0,duration,style,self.fps,
                                          clip.get("effect_strength"), clip.get("effect_opacity"))
        elif style == "gaussian" and not clip.get("region_keys"):
            graph, out = par._blur_chain("input", 0, x,y,w,h,0,duration,style)
        else:
            raise ValueError("unsupported region")
        self.layers.append(dict(a=a, b=b, graph=f"{graph};[{out}]format=yuv420p", fx=True))

    def save(self, path):
        path.write_text(json.dumps(dict(width=self.w, height=self.h, fps=self.fps,
                                        frames=self.frames, layers=self.layers)))


def plan(room, job, instruction, folder, assets):
    seq = instruction["timeline"]["sequence"]
    fps = par._sequence_frame_rate(seq)
    seq = sw.continuous_base(seq, assets, fps)
    base, _ = par._sequence_z_items(seq)
    frames = par._frame_index(base[-1]["timeline_end"], fps)
    picture = sw.trim_sequence(seq, assets, 0, frames, fps)
    args = dict(instruction, timeline=dict(instruction["timeline"], sequence=picture))
    canvas = par._native_export_canvas(seq.get("format") or instruction["timeline"].get("format"))
    layers = Layers(*canvas, fps, frames)
    par._render_sequence_pass(room, job, args, folder, folder/"layers.mp4", video_only=True, metal=layers)
    layers.save(folder/"layers.json")
    return layers


def mix(room, seq, assets, folder, duration):
    """One stereo sample clock. Never reopen an entire long recording per cut."""
    import numpy as np
    import soundfile as sf
    clips = par._export_audio_clips(seq, assets)
    if not clips:
        return None
    sources = par._decoded_audio_sources(clips, assets, folder)
    sr = 48000
    mix = np.zeros((round(duration * sr), 2), np.float32)
    for clip in clips:
        asset = assets[str(clip["asset_id"])]
        src = par._asset_source_path(asset)
        meta = asset.get("metadata") or {}
        if not par._meta_has_audio(meta, src):
            continue
        start, end, _, _, freeze = par._clip_source_range(clip, meta)
        if freeze:
            continue
        a = round(clip["timeline_start"]*sr)
        b = min(len(mix), round(clip["timeline_end"]*sr))
        if a >= b:
            continue
        if par._clip_speed(clip) != 1:
            # Keep the reference pitch-preserving atempo filters for retimed audio.
            piece = folder / "speed.wav"
            sub = dict(seq, tracks=[dict(type="audio", clips=[clip])])
            par._render_audio_window(room, sub, a/sr, b/sr, piece, sources)
            data, rate = sf.read(piece, dtype="float32", always_2d=True)
        else:
            path, offset = par._decoded_for(sources, src, start, end)
            if path == src:
                raise RuntimeError("missing decoded sound")
            count = min(b-a, round(end*sr)-round(start*sr))
            if count <= 0:
                continue
            data, rate = sf.read(path, start=round(start*sr)-round(offset*sr), frames=count,
                                 dtype="float32", always_2d=True)
            if clip.get("volume") is not None and abs(float(clip["volume"]) - 1) > 1e-3:
                data *= round(float(clip["volume"]), 3)
        if rate != sr or a < 0 or data.shape[1] != 2:
            raise ValueError("audio format mismatch")
        mix[a:a+len(data)] += data
    out = folder/"mix.wav"
    sf.write(out, mix, sr, subtype="FLOAT")
    return out


def encode(exe, folder, layers, wav, output):
    cmd = [par._ffmpeg(), "-nostdin", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "yuv420p",
           "-s", f"{layers.w}x{layers.h}", "-framerate", str(layers.fps), "-i", "pipe:0"]
    if wav:
        cmd += ["-i", str(wav), "-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "192k"]
    cmd += [*par._VT_H264, "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output)]
    with (folder/"metal.log").open("wb") as log_file:
        with subprocess.Popen([str(exe),str(folder/"layers.json")], stdout=subprocess.PIPE,
                              stderr=log_file) as draw:
            try:
                with subprocess.Popen(cmd, stdin=draw.stdout, stderr=log_file) as encoder:
                    draw.stdout.close()
                    try:
                        changed, size = time.monotonic(), 0
                        while encoder.poll() is None:
                            try:
                                encoder.wait(timeout=3)
                            except subprocess.TimeoutExpired:
                                n = output.stat().st_size if output.exists() else 0
                                if n > size:
                                    changed, size = time.monotonic(), n
                                if time.monotonic()-changed >= par._EXPORT_STALL_SECONDS:
                                    raise TimeoutError("Metal export stalled")
                        if encoder.returncode or draw.wait(timeout=10):
                            raise RuntimeError("Metal pipeline failed")
                    finally:
                        if encoder.poll() is None:
                            encoder.kill()
            finally:
                if draw.poll() is None:
                    draw.kill()
    frames = subprocess.check_output([par._ffprobe(), "-v","error","-select_streams","v:0",
                                      "-show_entries","stream=nb_frames","-of","csv=p=0",str(output)], timeout=30)
    if int(frames) != layers.frames:
        raise RuntimeError("incomplete video")


def render(room, job, instruction, folder, output):
    seq = instruction["timeline"]["sequence"]
    assets = par._assets_by_id(room)
    base, layers = par._sequence_z_items(seq)
    if not base or par._blur_annotations(instruction):
        return None
    for kind, c in layers:
        if c.get("blur_track") or c.get("blend") or c.get("effects"):
            return None
        if kind == "overlay" and c.get("crop") and par._asset_is_image_kind(assets[str(c["asset_id"])]):
            return None
    fps = par._sequence_frame_rate(seq)
    duration = par._frame_index(max(c["timeline_end"] for c in base), fps)/fps
    exe = build(folder)
    with ThreadPoolExecutor(1) as pool:
        audio = pool.submit(mix, room, seq, assets, folder, duration)
        layers = plan(room, job, instruction, folder, assets)
        wav = audio.result()
    encode(exe, folder, layers, wav, output)
    return len(base), layers.w, layers.h


def try_render(room, job, instruction, folder, output):
    """Leave registration and the final privacy passes to the shared job handler."""
    seq = instruction["timeline"]["sequence"]
    canvas = par._native_export_canvas(seq.get("format") or instruction["timeline"].get("format"))
    if (sys.platform != "darwin" or os.environ.get("DAN_EXPORT_DISABLE_NATIVE")
            or os.environ.get("DAN_EXPORT_SINGLE_PASS") or not _pkg_config()
            or not shutil.which("clang++") or not par._use_videotoolbox(*canvas)):
        return None
    try:
        with tempfile.TemporaryDirectory(dir=folder, prefix="metal-") as work:
            tmp = Path(work) / "movie.mp4"
            result = render(room, job, instruction, Path(work), tmp)
            if result:
                os.replace(tmp, output)
            return result
    except Exception as exc:
        log.warning("Metal export unavailable, using windowed reference: %s", exc)
        return None
