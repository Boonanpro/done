import json,wave
from app.services import editor_media as m,timeline_draft as td


def test_media_intake_probes_and_preserves_source(tmp_path,monkeypatch):
    monkeypatch.setattr(td,'UPLOAD_ROOT',tmp_path/'rooms')
    source=tmp_path/'source.wav'
    with wave.open(str(source),'wb') as f:
        f.setnchannels(1);f.setsampwidth(2);f.setframerate(16000);f.writeframes(bytes(32000))
    before=source.read_bytes()
    result=m.import_media('room',str(source))
    assert result['ok'] and result['metadata']['duration']==1
    assert result['metadata']['has_audio'] and not result['metadata']['has_video']
    rows=json.loads((td._room_dir('room')/'assets.json').read_text())
    assert rows[0]['id']==result['asset_id'] and source.read_bytes()==before
    assert not (td._room_dir('room')/'contents.json').exists()


def test_video_import_makes_the_watching_copy_at_once(tmp_path,monkeypatch):
    """2026-12-25: the copy was only made after the owner opened the timeline, so placed clips were blank."""
    import shutil,subprocess,pytest
    from app.api import production_asset_routes as r
    from scripts import make_view_copy
    if not shutil.which('ffmpeg'):pytest.skip('ffmpeg missing')
    monkeypatch.setattr(td,'UPLOAD_ROOT',tmp_path);monkeypatch.setattr(r,'ASSET_ROOT',tmp_path)
    src=tmp_path/'t.mov'
    subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=red@0.5:s=1920x1080:r=30:d=1,format=yuva444p10le',
                    '-c:v','prores_ks','-profile:v','4444','-pix_fmt','yuva444p10le',str(src)],check=True)
    started=[]
    monkeypatch.setattr(m,'start_view_copy',lambda *a:started.append(a))
    aid=m.import_media('room',str(src))['asset_id']
    assert started==[('room',aid)]
    monkeypatch.setattr(make_view_copy.os,'nice',lambda n:0)
    assert make_view_copy.main('room',aid)==0
    row=json.loads((td._room_dir('room')/'assets.json').read_text())[0]
    assert row['view_alpha']=='stacked' and row['view_url']
