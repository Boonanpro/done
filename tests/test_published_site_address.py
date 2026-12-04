"""Published sites must only ever be built against DAN's permanent address."""
from pathlib import Path

from app.services import artifact_publication_service as pub
from app.tools.publish_site import vercel_domains


def _tree(tmp_path: Path, core: str, sandbox: str) -> Path:
    (tmp_path / ".tunnel_core_url").write_text(core, encoding="utf-8")
    (tmp_path / ".tunnel_sandbox_url").write_text(sandbox, encoding="utf-8")
    return tmp_path


def test_permanent_address_is_used(tmp_path, monkeypatch):
    live = _tree(tmp_path, "https://dan.example.info", "https://dan.example.info")
    monkeypatch.setattr("app.paths.LIVE_ROOT", live)
    monkeypatch.setattr(pub, "PROJECT_ROOT", tmp_path / "generation-without-files")
    assert pub.public_backend_urls() == {
        "BACKEND_URL": "https://dan.example.info",
        "CORE_BACKEND_URL": "https://dan.example.info",
    }


def test_temporary_tunnel_address_is_never_baked(tmp_path, monkeypatch):
    live = _tree(
        tmp_path,
        "https://humidity-breed.trycloudflare.com",
        "https://adds-computers.trycloudflare.com",
    )
    monkeypatch.setattr("app.paths.LIVE_ROOT", live)
    monkeypatch.setattr(pub, "PROJECT_ROOT", live)
    assert pub.public_backend_urls() == {}


def test_team_is_found_from_the_running_tree(tmp_path, monkeypatch):
    monkeypatch.delenv("VERCEL_TEAM_ID", raising=False)
    monkeypatch.delenv("VERCEL_ORG_ID", raising=False)
    folder = tmp_path / "frontend" / ".vercel"
    folder.mkdir(parents=True)
    (folder / "project.json").write_text('{"orgId": "team_abc"}', encoding="utf-8")
    monkeypatch.setattr("app.paths.LIVE_ROOT", tmp_path)
    monkeypatch.setattr(vercel_domains, "__file__", str(tmp_path / "gen" / "a" / "b" / "c" / "vercel_domains.py"))
    assert vercel_domains._detect_team_id() == "team_abc"
