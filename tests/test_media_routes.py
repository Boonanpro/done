"""A request reaches one provider, with the actual recording, and returns the final answer."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services import astra_media, video_analyzer as video
from app.services.studio_render_service import StudioRenderService


@pytest.fixture
def sdk(monkeypatch):
    monkeypatch.setattr(video.settings, "OPENAI_API_KEY", "test")
    monkeypatch.setattr(video.settings, "GOOGLE_GEMINI_API_KEY", "test")
    client = MagicMock()
    client.__enter__.return_value = client
    client.files.create.return_value.id = "file-example"
    client.responses.create.return_value = SimpleNamespace(status="completed", output_text="4秒に字幕")
    monkeypatch.setattr(astra_media, "OpenAI", lambda **kwargs: client)
    monkeypatch.setattr(video, "_gemini_file_sync", lambda *a: pytest.fail("unexpected Gemini upload"))
    return client


@pytest.mark.asyncio
async def test_loom_and_studio_default_to_video_with_audio(sdk, monkeypatch, tmp_path):
    clip = tmp_path / "loom.mp4"
    clip.write_bytes(b"example")
    monkeypatch.setattr(video, "_download_loom_video", lambda key: str(clip))
    result = await video.tool(dict(action="ask", source="https://www.loom.com/share/abc", question="字幕は？"))
    assert result == {"success": True, "output": "4秒に字幕"}
    assert not clip.exists()
    request = sdk.responses.create.call_args.kwargs
    assert request["model"] == "gpt-6.3-astra" and not request["store"]
    assert request["tools"] == [{"type": "video_read", "execution": "server"}]
    media, query = request["input"][0]["content"]
    assert media == dict(type="input_video_reference", execution="server", file_id="file-example")
    assert query["text"] == "字幕は？"
    assert sdk.files.create.call_args.kwargs["purpose"] == "user_data"
    sdk.files.delete.assert_called_once_with("file-example")
    clip.write_bytes(b"another")
    review = await StudioRenderService().evaluate(str(clip), "音が遅くない")
    assert review == {"success": True, "evaluation": "4秒に字幕"}
    assert "音が遅くない" in sdk.responses.create.call_args.kwargs["input"][0]["content"][1]["text"]
    assert clip.exists()


@pytest.mark.asyncio
async def test_audio_default_and_explicit_override(sdk, monkeypatch, tmp_path):
    clip = tmp_path / "sample.WAV"
    clip.write_bytes(b"sound")
    monkeypatch.setattr(video, "_gemini_file_sync", lambda path, q: "<answer>音だけ</answer>")
    params = dict(action="ask", source=str(clip), question="何の音？")
    assert (await video.tool(params))["output"] == "音だけ"
    sdk.files.create.assert_not_called()
    assert (await video.tool(dict(params, provider="openai")))["success"]
    request = sdk.responses.create.call_args.kwargs
    assert request["tools"] == []
    assert request["input"][0]["content"][0] == dict(type="input_audio", file_id="file-example")


@pytest.mark.asyncio
async def test_explicit_choice_limits_and_no_cross_provider_retry(sdk, monkeypatch, tmp_path):
    path = tmp_path / "sample.mp4"
    path.write_bytes(b"clip")
    params = dict(action="ask", source=str(path), question="ずれは？")
    sdk.responses.create.side_effect = RuntimeError("failed")
    assert not (await video.tool(params))["success"]
    sdk.files.delete.assert_called_once_with("file-example")
    assert not (await video.tool(dict(params, provider="unknown")))["success"]
    assert not (await video.tool(dict(params, source="https://youtu.be/a", provider="openai")))["success"]
    monkeypatch.setattr(video, "_gemini_file_sync", lambda path, q: "結果")
    assert (await StudioRenderService().evaluate(str(path), "確認", provider="gemini"))["evaluation"] == "結果"
    monkeypatch.setattr(video, "MAX_VIDEO_BYTES", 3)
    assert (await video.tool(params))["output"] == "結果"
    assert sdk.files.create.call_count == 1


@pytest.mark.asyncio
async def test_provider_options_reach_editor_and_worker_tools():
    from app import timeline_mcp_server
    from app.agent.v2.tools import STUDIO_EVALUATE_TOOL

    schemas = {t.name: t.inputSchema for t in await timeline_mcp_server.list_tools()}
    for schema in [video.TOOL["input_schema"], STUDIO_EVALUATE_TOOL["input_schema"],
                   schemas["watch_video"], schemas["watch_render"]]:
        assert set(schema["properties"]["provider"]["enum"]) == {"openai", "gemini"}
        assert "provider" not in schema["required"]
