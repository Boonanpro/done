from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.services.artifact_site_bundle import bundle_digest, stage_site
from app.tools.publish_site.vercel_domains import VercelDomains


def test_stage_includes_only_the_site_and_its_inputs(tmp_path):
    framework = Path(__file__).resolve().parents[1] / "frontend"
    for name in ("package.json", "package-lock.json"):
        (tmp_path / name).write_text("{}")
    for name in ("first", "other"):
        route = tmp_path / "src/app/artifacts" / name
        route.mkdir(parents=True)
        (route / "page.tsx").write_text('fetch("/api/forms/send");')
        private = route / "_server"
        private.mkdir()
        (private / "records.json").write_text("private")
        asset = tmp_path / "public/artifacts" / name
        asset.mkdir(parents=True)
        (asset / "a.txt").write_text(name)
    api = tmp_path / "src/app/api/forms"
    api.mkdir(parents=True)
    (api / "route.ts").write_text("export function GET(){}")

    def stage(name):
        out = tmp_path / name
        stage_site(framework, "first", out, tmp_path)
        assert (out / "src/app/artifacts/first/page.tsx").is_file()
        assert (out / "src/app/api/forms/route.ts").is_file()
        assert (out / "public/artifacts/first/a.txt").is_file()
        assert not (out / "src/app/chat").exists()
        assert not (out / "src/middleware.ts").exists()
        assert not (out / "public/artifacts/other").exists()
        assert not (out / "src/app/artifacts/first/_server").exists()
        return bundle_digest(out, "{}")

    first = stage("one")
    assert not (tmp_path / "one/src/app/login").exists()
    (tmp_path / "public/artifacts/other/a.txt").write_text("another site's edit")
    assert stage("two") == first
    (tmp_path / "public/artifacts/first/a.txt").write_text("this site's edit")
    assert stage("three") != first
    (tmp_path / "src/app/artifacts/first/page.tsx").write_text('<a href="/login"/>; fetch("/api/forms/send");')
    stage("gated")
    for route in ("login", "register"):
        assert (tmp_path / "gated/src/app" / route / "page.tsx").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("aliased,new_target,deleted", [
    (False,"new.vercel.app",True), (True,"new.vercel.app",False), (False,"later.vercel.app",False)])
async def test_retire_only_unaliased_previous_production(aliased,new_target,deleted):
    api = VercelDomains("test","team_test")
    api.get_project = AsyncMock(return_value={"targets":{"production":{"id":"dpl_new","url":new_target}}})
    api._request = AsyncMock(side_effect=[
        {"projectId":"prj_test","target":"production"},
        {"aliases":[{"alias":"customer.example"}] if aliased else []}, {}])
    assert await api.remove_superseded_production("prj_test","dpl_old","https://new.vercel.app") == deleted
    assert any(call.args[:1] == ("DELETE",) for call in api._request.await_args_list) == deleted
