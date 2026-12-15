"""Single-clock Mac export. Reuse the editor's per-asset filters and caption renderer.
Only active clips have decoders. Every worker uses the original timeline clock.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from app.api import production_asset_routes as par
from app.services import sequence_window as sw
from app.services.metal_export_cache import Cache, checksum, digest, signature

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

    def captions(self, clips, w, h, folder, fps):
        # Keys cover all caption inputs, the screenshot code and the editor design.
        # Scenes may depend on external media, so always ask the renderer for those.
        root = par.PROJECT_ROOT
        ui = root / "frontend/src/components/video-review"
        files = [root / "scripts/render_caption_pngs.py", root / "frontend/src/app/caption-frame/page.tsx",
                 root / "frontend/src/app/globals.css", ui / "adobe-fonts.ts",
                 *sorted(ui.glob("caption-*.ts*")), *sorted((root / "frontend/public/fonts").rglob("*"))]
        version = digest([w, h, fps, par._CAPTION_ANIM_FPS, os.getenv("DAN_CAPTION_RENDER_BASE"),
                          [(f.name, checksum(f)) for f in files if f.is_file()]])
        result = [None] * len(clips)
        missing = []
        for i, clip in enumerate(clips):
            key = digest(["caption-v1", version, clip]) if not clip.get("scene") else None
            d = folder / f"cap{i}"
            meta = self.cache.unpack(key, d) if key else None
            if meta:
                meta.pop("count")
                meta.update({"png": d / "00000.png"} if meta["kind"] == "static" else {"seq_dir": d})
                result[i] = meta
            else:
                missing.append((i, key))

        def render(batch):
            d = folder / f"captions{batch[0][0]}"
            d.mkdir(exist_ok=True)
            specs = par._render_caption_overlays([clips[i] for i, _ in batch], w, h, d, fps, batch_fonts=True)
            for (i, key), spec in zip(batch, specs, strict=True):
                if key:
                    meta = {k: v for k, v in spec.items() if k not in ("seq_dir", "png")}
                    if spec["kind"] == "static":
                        paths = [spec["png"]]
                    else:
                        paths = sorted(spec["seq_dir"].glob("*.png"))
                        if (clips[i].get("style") or {}).get("animation") == "typewriter":
                            # The screenshotter hard-links repeated frames. Retain only
                            # the actual changes, with their original image2 indices.
                            keys = []
                            prev = None
                            for n, path in enumerate(paths):
                                node = path.stat().st_ino
                                if node != prev:
                                    keys.append(n)
                                    prev = node
                            paths = [paths[n] for n in keys]
                            meta["runs"] = keys
                            spec.update(runs=keys, images=paths)
                    self.cache.pack(key, meta, paths)
                result[i] = spec

        # Queue in viewing order, retaining lane order in the manifest. Rendering
        # later captions overlaps motion artwork and encoding earlier shots.
        missing.sort(key=lambda pair: clips[pair[0]]["timeline_start"])
        self.art = result
        self.jobs = {}
        for i in range(0, len(missing), 32):
            batch = missing[i:i+32]
            job = self.pool.submit(render, batch)
            for index, _ in batch:
                self.jobs[index] = job
        log.info("Caption artwork: %d reused of %d", len(clips)-len(missing), len(clips))
        return range(len(clips))

    def caption(self, clip, index, ci):
        a, b = self.span(clip)
        animation = (clip.get("style") or {}).get("animation")
        static = not clip.get("scene") and (animation not in par._ANIMATED_CAPTIONS or animation == "typewriter")
        if a < b:
            self.layers.append(dict(a=a, b=b, caption=index, clip=clip, ci=ci, still=static))

    def resolve(self, first, stop):
        for layer in self.layers:
            if layer["a"] >= stop or layer["b"] <= first:
                continue
            if "caption" not in layer:
                yield layer
                continue
            i = layer["caption"]
            if i in self.jobs:
                self.jobs[i].result()
            spec = self.art[i]
            clip, ci = layer["clip"], layer["ci"]
            # Section workers may need the same caption at once.
            local = Layers(self.w, self.h, self.fps, self.frames)
            if spec.get("runs"):
                local.caption_runs(clip, spec, f"capsrc{ci}")
            else:
                graph = par._caption_source(spec, ci, .5/self.fps)
                local.layer(clip, [graph], f"capsrc{ci}", still=spec["kind"] == "static")
            yield from local.layers

    def caption_runs(self, clip, spec, label):
        # Same AVTB rounding and 1us tie tolerance as the original filter and
        # Input::advance. The first decoded picture is held even before its PTS.
        start, end = self.span(clip)
        offset = float(f"{spec['start'] - .5/self.fps:.9f}")
        rate = float(f"{spec['fps']:g}")
        boundaries = [start]
        for n in spec["runs"][1:]:
            pts = math.floor((n/rate + offset - .000001) * 1e6)
            k = math.floor(pts * self.fps / 1e6) - 1
            while k/self.fps + 1e-6 < pts * 1e-6:
                k += 1
            boundaries.append(max(start, min(k, end)))
        boundaries.append(end)
        for i, (a, b) in enumerate(zip(boundaries, boundaries[1:])):
            png = spec["images"][i] if "images" in spec else spec["seq_dir"] / f"{i:05d}.png"
            self.layer(clip, [par._movie_input(png, 0.) + f",format=rgba[{label}]"],
                       label, span=(a,b), still=True)

    def image_keys(self, clip, path, start, end, fps, w, h, folder):
        if not clip.get("transform_keys"):
            return None
        key = digest(["motion-v1", signature(path), clip, start, end, fps, w, h])
        meta = self.cache.unpack(key, folder)
        if meta:
            return folder, meta["first"], meta["count"], meta["last"]
        result = par._image_key_frames(clip, path, start, end, fps, w, h, folder)
        if result and result[2]:
            _, first, count, last = result
            self.cache.pack(key, dict(first=first, last=last),
                            [folder / f"{i:05d}.png" for i in range(count)])
        return result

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


def plan(room, job, instruction, folder, assets, pool):
    seq = instruction["timeline"]["sequence"]
    fps = par._sequence_frame_rate(seq)
    seq = sw.continuous_base(seq, assets, fps)
    base, _ = par._sequence_z_items(seq)
    frames = par._frame_index(base[-1]["timeline_end"], fps)
    picture = sw.trim_sequence(seq, assets, 0, frames, fps)
    args = dict(instruction, timeline=dict(instruction["timeline"], sequence=picture))
    canvas = par._native_export_canvas(seq.get("format") or instruction["timeline"].get("format"))
    layers = Layers(*canvas, fps, frames)
    layers.cache = Cache(room)
    layers.pool = pool
    par._render_sequence_pass(room, job, args, folder, folder/"layers.mp4", video_only=True, metal=layers)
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


def ranges(layers):
    """Start at a real shot boundary. Never seek into a running filter or a hold."""
    running = [x for x in layers.layers if not (x.get("still") or "rects" in x or x.get("base"))]
    first = 0
    for x in layers.layers:
        a = x["a"]
        if (x.get("base") and not x.get("hold") and a-first >= 15*layers.fps
                and not any(y["a"] < a < y["b"] for y in running)):
            yield first, a
            first = a
    yield first, layers.frames


def part_spec(layers, first, stop):
    items = []
    for layer in layers.resolve(first, stop):
        if layer["a"] >= stop or layer["b"] <= first:
            continue
        a, b = max(first, layer["a"]), min(stop, layer["b"])
        item = dict(layer, a=a, b=b)
        if "rects" in layer:
            item["rects"] = layer["rects"][a-layer["a"]:b-layer["a"]]
        elif a != layer["a"] and not layer.get("still"):
            raise ValueError("unsafe cut inside decoder")
        items.append(item)
    return dict(width=layers.w, height=layers.h, fps=layers.fps,
                first=first, frames=stop, layers=items)


def video_key(spec, folder, version):
    # Match the source paths quoted by _movie_input. Job paths are ephemeral:
    # hash the actual generated pixels, retaining every filter and layer in order.
    def fingerprint(match):
        path = Path(match[1].replace("\\:", ":"))
        if path.is_relative_to(folder):
            if path.name == "%05d.png":
                return digest([checksum(f) for f in sorted(path.parent.glob("*.png"))])
            return checksum(path)
        return digest(signature(path))
    items = []
    for layer in spec["layers"]:
        item = layer.copy()
        graph = item.get("graph", "")
        if graph:
            item["graph"], count = re.subn(r"movie=filename='([^']+)'", fingerprint, graph)
            if graph.count("movie=") != count:
                raise ValueError("unrecognised movie input")
        items.append(item)
    return digest([version, dict(spec, layers=items)])


def encode(exe, folder, layers, wav, output):
    parts = list(ranges(layers))
    cache = layers.cache
    rate = Fraction(str(layers.fps))
    version = [checksum(Path(__file__).with_suffix(".mm")), par._VT_H264, "parts-v1"]

    def process(span):
        first, stop = span
        spec = part_spec(layers, first, stop)
        work = folder / f"video{first}"
        work.mkdir()
        path = work / "part.mp4"
        key = video_key(spec, folder, version)
        if cache.get_video(key, path):
            return path, True
        (work / "layers.json").write_text(json.dumps(spec))
        encode_video(exe, work, layers, path, stop-first, rate)
        if cache.enabled and key == video_key(spec, folder, version):
            cache.put_video(key, path)
        return path, False

    # Keep only a bounded number of decoders, GPU canvases and encoders live.
    with ThreadPoolExecutor(max_workers=3) as pool:
        tasks = [pool.submit(process, part) for part in parts]
        try:
            results = [task.result() for task in tasks]
        except Exception:
            for task in tasks:
                task.cancel()
            raise
    log.info("Reused %d of %d video sections", sum(hit for _, hit in results), len(parts))
    listing = folder / "join.txt"
    listing.write_text("".join(f"file {path.relative_to(folder)}\n" for path, _ in results))
    cmd = [par._ffmpeg(), "-v", "error", "-nostdin", "-y", "-f", "concat", "-i", str(listing)]
    if wav:
        cmd += ["-i", str(wav), "-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "192k"]
    cmd += ["-c:v", "copy", "-video_track_timescale", str(rate.numerator),
            "-movflags", "+faststart", str(output)]
    subprocess.run(cmd, capture_output=True, check=True, timeout=max(180, layers.frames/layers.fps))
    # Check every packet including the joins. VideoToolbox uses no B frames.
    pts = subprocess.check_output([par._ffprobe(), "-v", "error", "-select_streams", "v:0",
                                   "-show_entries", "packet=pts", "-of", "csv=p=0", str(output)],
                                  timeout=90).splitlines()
    if len(pts) != layers.frames or any(int(t) != i * rate.denominator for i, t in enumerate(pts)):
        raise RuntimeError("invalid frame clock")
    cache.prune()


def encode_video(exe, folder, layers, output, count, rate):
    cmd = [par._ffmpeg(), "-nostdin", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "yuv420p",
           "-s", f"{layers.w}x{layers.h}", "-framerate", str(layers.fps), "-i", "pipe:0"]
    cmd += [*par._VT_H264, "-pix_fmt", "yuv420p", "-video_track_timescale", str(rate.numerator), str(output)]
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
    if int(frames) != count:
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
    with ThreadPoolExecutor(4) as pool:
        audio = pool.submit(mix, room, seq, assets, folder, duration)
        layers = plan(room, job, instruction, folder, assets, pool)
        encode(exe, folder, layers, audio.result(), output)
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
