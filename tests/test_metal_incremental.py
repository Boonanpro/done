"""Export quality and invalidation across real Metal jobs and independent part joins."""
import json
import subprocess
import sys

import numpy as np
import pytest

from app.api import production_asset_routes as par
from app.services import metal_export as m
from app.services.metal_export_cache import Cache, digest


def test_part_boundary_and_moving_mask():
    layers = m.Layers(320, 180, 30, 1500)
    layers.layers = [
        dict(base=True, a=0, b=450), dict(base=True, a=450, b=600),
        dict(base=True, hold=True, a=600, b=601), dict(base=True, a=601, b=1500),
        dict(a=390, b=510, graph="animated"),
        dict(a=500, b=700, rects=list(range(200))),
        dict(a=0, b=1500, still=True, graph="logo"),
    ]
    assert list(m.ranges(layers)) == [(0, 601), (601, 1500)]
    left, right = (m.part_spec(layers, *span)["layers"] for span in m.ranges(layers))
    assert left[-2]["rects"] + right[-2]["rects"] == list(range(200))
    assert right[-1]["a"] == 601


def test_cache_rejects_incomplete_or_corrupt_data(tmp_path, monkeypatch):
    monkeypatch.setenv("DAN_METAL_CACHE", str(tmp_path))
    cache = Cache("room")
    source, dest = tmp_path / "movie.mp4", tmp_path / "copy.mp4"
    source.write_bytes(b"original")
    key = digest("part")
    cache.put_video(key, source)
    assert cache.get_video(key, dest)
    dest.unlink()
    source.write_bytes(b"modified")
    assert not cache.get_video(key, dest)
    assert not dest.exists()
    cache.pack(key := digest("png"), {"kind": "static"}, [source])
    assert cache.unpack(key, tmp_path / "art")["count"] == 1
    (cache.root / key / "frames.zip").write_bytes(b"interrupted")
    assert cache.unpack(key, tmp_path / "other") is None


def test_file_change_invalidates_same_filter(tmp_path):
    src = tmp_path / "original.mp4"
    job = tmp_path / "work"
    src.write_bytes(b"first")
    spec = {"layers": [{"graph": par._movie_input(src, 0.)}]}
    key = m.video_key(spec, job, "v1")
    src.write_bytes(b"other")
    assert key != m.video_key(spec, job, "v1")


@pytest.mark.skipif(sys.platform != "darwin", reason="requires Metal and VideoToolbox")
def test_regenerate_only_changed_shot_at_fractional_rate(tmp_path, monkeypatch):
    monkeypatch.setattr(par, "ASSET_ROOT", tmp_path)
    monkeypatch.setenv("DAN_METAL_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(par, "_native_export_canvas", lambda _: (320, 180))
    monkeypatch.setattr(par, "_append_job_event", lambda *a: None)
    d = tmp_path / "room"
    d.mkdir()
    src = d / "clip.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "testsrc2=s=320x180:r=2997/100:d=17", "-c:v", "libx264", str(src)], check=True)
    (d / "assets.json").write_text(json.dumps([dict(id="v", kind="video", local_path=str(src),
        metadata=dict(width=320, height=180, duration=17, has_audio=False))]))
    clips = [dict(id=str(i), asset_id="v", timeline_start=i*16, timeline_end=i*16+16,
                  source_start=0, source_end=16) for i in range(3)]
    mask = dict(id="box", style="solid", effect_color="#000000", timeline_start=18,
                timeline_end=22, region=dict(x=.2, y=.1, width=.5, height=.5))
    seq = dict(format="16:9", frame_rate=29.97, tracks=[
        dict(type="video", clips=clips), dict(type="video", clips=[mask])])
    def export(name):
        job = par._render_sequence_job("room", name, "c", dict(timeline=dict(sequence=seq), no_register=True), d)
        assert job["render_engine"] == "metal"
        data = subprocess.check_output(["ffmpeg", "-v", "error", "-nostdin", "-i", job["output_path"],
            "-an", "-vf", "scale=32:18,format=gray", "-fps_mode", "passthrough", "-f", "rawvideo", "-"])
        return np.frombuffer(data, np.uint8).reshape(-1,18,32)
    first = export("initial")
    assert len(first) == par._frame_index(48, 29.97)
    assert len(list((tmp_path/"cache").rglob("video.mp4"))) == 3
    mask["region"]["x"] = .5
    changed = export("changed")
    assert len(list((tmp_path/"cache").rglob("video.mp4"))) == 4
    assert np.array_equal(first[:470], changed[:470])
    assert np.array_equal(first[970:], changed[970:])
    assert np.abs(first[600].astype(float) - changed[600]).mean() > 5


def test_reveals_across_part_boundary_and_caption_edits(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("DAN_METAL_CACHE", str(tmp_path / "cache"))
    clip = dict(id="caption", text="First", timeline_start=14, timeline_end=16,
                style=dict(animation="typewriter"))
    renders = []

    def paint(clips, w, h, d, fps, *, batch_fonts):
        assert batch_fonts
        renders.append(clips[0]["text"])
        for start in (0, 20):
            png = d / f"{start:05d}.png"
            png.write_text(clips[0]["text"] + str(start))
            for i in range(1, 20):
                (d / f"{start+i:05d}.png").hardlink_to(png)
        return [dict(kind="anim", seq_dir=d, fps=20, start=14, end=16)]

    monkeypatch.setattr(par, "_render_caption_overlays", paint)
    def export(run):
        folder = tmp_path / run
        folder.mkdir()
        layers = m.Layers(320, 180, 30, 600)
        layers.cache = Cache("room")
        with ThreadPoolExecutor(1) as layers.pool:
            index, = layers.captions([clip], 320, 180, folder, 30)
            layers.caption(clip, index, 3)
            parts = [m.part_spec(layers, 0, 450), m.part_spec(layers, 450, 600)]
        assert [[(x["a"], x["b"]) for x in s["layers"]] for s in parts] == [[(420,450)],[(450,480)]]
        return [m.video_key(s, folder, "v1") for s in parts]

    first = export("first")
    assert first == export("warm")
    clip["text"] = "Second"
    assert first != export("changed")
    assert renders == ["First", "Second"]
