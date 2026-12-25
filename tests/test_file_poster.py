"""A sent video gets a still, so it is never a blank square in the chat."""
import shutil
import subprocess

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import file_routes


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(file_routes, "UPLOAD_DIR", tmp_path)
    app = FastAPI()
    app.include_router(file_routes.router, prefix="/files")
    return TestClient(app)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")
@pytest.mark.parametrize("seconds", ["2", "0.2"])
def test_video_has_a_still(client, tmp_path, seconds):
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=s=640x360:d={seconds}", str(tmp_path / "a.mp4")], check=True)
    first = client.get("/files/a.mp4/poster")
    assert first.status_code == 200 and first.content[:2] == b"\xff\xd8"
    assert client.get("/files/a.mp4/poster").content == first.content
    assert [p.name for p in (tmp_path / ".posters").iterdir()] == ["a.mp4.jpg"]


def test_no_still_for_other_files(client, tmp_path):
    (tmp_path / "a.txt").write_text("x")
    (tmp_path / "broken.mp4").write_bytes(b"not a video")
    for name in ("a.txt", "broken.mp4", "missing.mp4", "%2e%2e"):
        assert client.get(f"/files/{name}/poster").status_code in (400, 404)
