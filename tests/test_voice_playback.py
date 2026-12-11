import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import voicelog_routes
from app.services import voice_live, voice_sideband


def test_browser_audio_state_is_saved_with_the_owners_call(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(voicelog_routes.router)
    client = TestClient(app)
    path = '/voicelog/live/backend/playback'
    log = tmp_path / 'voice.jsonl'
    monkeypatch.setattr(voice_sideband, 'LOG', log)
    monkeypatch.setattr(voice_live, '_sessions', {'call': {'user_id': 'owner', 'room_id': 'room'}})
    body = {'session_id': 'call', 'entries': [{
        'event': 'context', 'at': 100, 'context': 'suspended', 'path': 'element',
        'muted': False, 'paused': False, 'held': False, 'sounding': False,
    }]}
    assert client.post(path, json=body).status_code == 401
    monkeypatch.setattr(voicelog_routes, '_get_user', lambda _: SimpleNamespace(user_id='other'))
    assert client.post(path, json=body).status_code == 403
    assert not log.exists()
    monkeypatch.setattr(voicelog_routes, '_get_user', lambda _: SimpleNamespace(user_id='owner'))
    assert client.post(path, json=body).json() == {'accepted': True}
    row = json.loads(log.read_text())
    assert (row['room_id'], row['session_id'], row['phase']) == ('room', 'call', 'browser_playback')
    assert row['entries'] == body['entries']
