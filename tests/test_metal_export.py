"""Compare the public export entry points, including every frame, on a Mac."""
import json
import subprocess
import sys

import numpy as np
import pytest

from app.api import production_asset_routes as p


def media(*args):
    return subprocess.check_output(['ffmpeg', '-nostdin', '-v', 'error', '-y', *map(str,args)], timeout=90)


def picture(path):
    return np.frombuffer(media('-i',path,'-an','-pix_fmt','gray','-f','rawvideo','-'),np.uint8).reshape(-1,180,320)


@pytest.mark.skipif(sys.platform != 'darwin', reason='requires Metal and VideoToolbox')
def test_one_pass_moving_mask_alpha_and_audio(tmp_path,monkeypatch):
    monkeypatch.setattr(p,'ASSET_ROOT',tmp_path)
    monkeypatch.setattr(p,'_native_export_canvas',lambda _: (320,180))
    monkeypatch.setattr(p,'_append_job_event',lambda *a: None)
    monkeypatch.delenv('DAN_EXPORT_DISABLE_NATIVE',raising=False)
    monkeypatch.setattr(p,'_EXPORT_CHUNK_MIN_CLIPS',1)
    monkeypatch.setattr(p,'_EXPORT_WINDOW_SEC',1.)
    d=tmp_path/'room'
    d.mkdir()
    src=d/'src.mov'
    media('-f','lavfi','-i','testsrc2=s=320x180:r=30:d=4','-f','lavfi','-i',
          'sine=frequency=310:sample_rate=48000:duration=4','-c:a','pcm_s16le',
          '-c:v','libx264','-g','15','-pix_fmt','yuv420p',src)
    logo=d/'logo.png'
    media('-f','lavfi','-i','color=white@0.8:s=80x40,format=rgba','-frames:v','1',logo)
    assets=[dict(id='v',kind='video',local_path=str(src),
                 metadata=dict(width=320,height=180,duration=4,has_audio=True)),
            dict(id='p',kind='image',local_path=str(logo),metadata=dict(width=80,height=40))]
    (d/'assets.json').write_text(json.dumps(assets))
    base=[dict(id='a',asset_id='v',timeline_start=0,timeline_end=1.,source_start=0,source_end=1),
          dict(id='b',asset_id='v',timeline_start=1+1/30,timeline_end=3,source_start=1.2,source_end=3.56,speed=1.2)]
    tracks=[dict(type='video',clips=base),dict(type='video',clips=[
        dict(id='m',style='mosaic',timeline_start=0,timeline_end=3,
             region=dict(x=.1,y=.1,width=.4,height=.5),
             region_keys=[dict(t=0,x=.1,y=.1,w=.4,h=.5),dict(t=3,x=.3,y=.25,w=.5,h=.4)]),
        dict(id='p',asset_id='p',timeline_start=.3,timeline_end=2.8,
             position=dict(x=0,y=0,width=.25,height=40/180))]),
        dict(type='audio',clips=[dict(id='s',asset_id='v',timeline_start=0,timeline_end=3,
                                      source_start=.25,source_end=3.25)])]
    ins=dict(timeline=dict(sequence=dict(format='16:9',frame_rate=30,tracks=tracks)),no_register=True)
    gpu=p._render_sequence_job('room','gpu','c',ins,d)
    assert gpu['render_engine']=='metal'
    monkeypatch.setenv('DAN_EXPORT_DISABLE_NATIVE','1')
    ref=p._render_sequence_job('room','ref','c',ins,d)
    a,b=[picture(o['output_path']).astype(float) for o in (gpu,ref)]
    assert a.shape==b.shape==(90,180,320)
    assert np.abs(a-b).mean((1,2)).max()<6
    assert a[9:84,:40,:80].mean()>190
    x,y=[np.frombuffer(media('-i',o['output_path'],'-vn','-ac','1','-f','f32le','-'),np.float32) for o in (gpu,ref)]
    assert len(x)==len(y) and np.corrcoef(x,y)[0,1]>.99


@pytest.mark.skipif(sys.platform != "darwin", reason="requires Metal and VideoToolbox")
@pytest.mark.parametrize("rate", ["30", "60000/1001"])
def test_camera_starts_between_source_frames(tmp_path, monkeypatch, rate):
    # A frame that straddles the trim point must be discarded, even if
    # AVAssetReader returns that sample with its timestamp moved to the edit.
    monkeypatch.setattr(p, "ASSET_ROOT", tmp_path)
    monkeypatch.setattr(p, "_native_export_canvas", lambda _: (320, 180))
    monkeypatch.setattr(p, "_append_job_event", lambda *args: None)
    monkeypatch.delenv("DAN_EXPORT_DISABLE_NATIVE", raising=False)
    room = tmp_path / "cam"
    room.mkdir()
    src = room / "cam.mp4"
    media("-f", "lavfi", "-i", f"nullsrc=s=320x180:r={rate}:d=2,"
          "geq=lum='20+mod(N*73,200)':cb=128:cr=128", "-c:v", "libx264", src)
    assets = [dict(id="v", kind="video", local_path=str(src),
                   metadata=dict(width=320, height=180, duration=2, has_audio=False))]
    (room / "assets.json").write_text(json.dumps(assets))
    clips = [dict(id="c", asset_id="v", timeline_start=0, timeline_end=1,
                  source_start=.3, source_end=1.3)]
    seq = dict(format="16:9", frame_rate=30, tracks=[dict(type="video", clips=clips)])
    ins = dict(timeline=dict(sequence=seq), no_register=True)
    actual = p._render_sequence_job("cam", "mac", "c", ins, room)
    assert actual["render_engine"] == "metal"
    monkeypatch.setenv("DAN_EXPORT_DISABLE_NATIVE", "1")
    ref = p._render_sequence_job("cam", "ref", "c", ins, room)
    a, b = (picture(o["output_path"]).mean((1, 2)) for o in (actual, ref))
    assert len(a) == len(b) == 30
    assert np.max(np.abs(a - b)) < 3
