from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.voicelog_routes import speech_endpoint
from app.services import owner, voice_endpoint
from app.api import voicelog_routes


class PCMRequest:
    headers = {'content-type': 'application/octet-stream'}

    def __init__(self, chunks):
        self.chunks = chunks
        self.read = False

    async def stream(self):
        self.read = True
        for chunk in self.chunks:
            yield chunk


@pytest.mark.asyncio
async def test_only_owner_audio_reaches_classifier(monkeypatch):
    monkeypatch.setattr(owner, 'resolve_owner_user_id', lambda: 'owner')
    monkeypatch.setattr(voicelog_routes, '_get_user', lambda _: SimpleNamespace(user_id='guest'))
    request = PCMRequest([bytes(640)])
    with pytest.raises(HTTPException) as denied:
        await speech_endpoint(request)
    assert denied.value.status_code == 403 and not request.read
    monkeypatch.setattr(voicelog_routes, '_get_user', lambda _: SimpleNamespace(user_id='owner'))
    monkeypatch.setattr(voice_endpoint, 'finished_probability', lambda data: 0.95 if len(data) == 640 else 0.0)
    assert await speech_endpoint(request) == {'probability': 0.95}
    for chunks, status in [([bytes(641)], 422), ([bytes(256000), bytes(2)], 413)]:
        with pytest.raises(HTTPException) as invalid:
            await speech_endpoint(PCMRequest(chunks))
        assert invalid.value.status_code == status
