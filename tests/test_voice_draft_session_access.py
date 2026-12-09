from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api import voicelog_routes as routes
from app.services import owner, voice_draft_session


@pytest.mark.asyncio
@pytest.mark.parametrize('user_id, permitted', [('owner', True), ('guest', False)])
async def test_only_owner_can_start_a_paid_draft_session(monkeypatch, user_id, permitted):
    monkeypatch.setattr(routes, '_get_user', lambda req: SimpleNamespace(user_id=user_id))
    monkeypatch.setattr(owner, 'resolve_owner_user_id', lambda: 'owner')
    connect = AsyncMock(return_value={'model': 'gemini-4-live', 'token': 'test-token'})
    monkeypatch.setattr(voice_draft_session, 'create', connect)
    body = routes.DraftVoiceSession(provider='gemini')
    if permitted:
        response = await routes.draft_voice_session(None, body)
        assert response.headers['cache-control'] == 'no-store'
        connect.assert_awaited_once_with('gemini', None)
    else:
        with pytest.raises(HTTPException) as denied:
            await routes.draft_voice_session(None, body)
        assert denied.value.status_code == 403
        connect.assert_not_awaited()
