"""Audio files in the chat play in place: the files route names them with a type the browser plays (not audio/mp4a-latm)."""
import asyncio

import app.api.file_routes as fr


def _served(tmp_path, monkeypatch, name):
    monkeypatch.setattr(fr, "UPLOAD_DIR", tmp_path)
    (tmp_path / name).write_bytes(b"x")
    return asyncio.run(fr.get_file(name))


def test_m4a_is_audio_mp4(tmp_path, monkeypatch):
    r = _served(tmp_path, monkeypatch, "clip.m4a")
    assert r.media_type == "audio/mp4"
    assert "attachment" not in (r.headers.get("content-disposition") or "")


def test_mp3_and_ogg(tmp_path, monkeypatch):
    assert _served(tmp_path, monkeypatch, "a.mp3").media_type == "audio/mpeg"
    assert _served(tmp_path, monkeypatch, "b.ogg").media_type == "audio/ogg"


def test_other_files_unchanged(tmp_path, monkeypatch):
    r = _served(tmp_path, monkeypatch, "c.png")
    assert r.media_type == "image/png"
