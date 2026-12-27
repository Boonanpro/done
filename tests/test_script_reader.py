from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.api import script_listen_screen as api
from app.services import script_reader as reader
from tests.test_script_listen import _doc

ID = 'a' * 44


@pytest.fixture
def screen(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, 'ROOT', tmp_path)
    monkeypatch.setattr(api, 'resolve_owner_user_id', lambda: 'owner')
    reader._slot.cache_clear()
    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app) as client:
        yield client


def test_link_shows_only_confirmed_script_then_revokes(screen, monkeypatch):
    doc = _doc('◎前提と狙い\n', '未公開メモ\n', '◎台本\n', ('▼冒頭\n', 'HEADING_2'),
               [('確定', {}, {'suggestedDeletionIds': ['d']}), ('提案', {}, {'suggestedInsertionIds': ['i']}),
                ('した本文\n', {}, {})])
    doc.update(title='撮影用', revisionId='private')
    calls = []
    monkeypatch.setattr(reader.S, 'fetch', lambda key: calls.append(key) or doc)
    access = '/script-listen/access/' + ID
    link = '/script-listen/reader/' + ID
    assert screen.get(link).status_code == 404
    assert screen.post(access, json={'enabled': True}).status_code == 401
    assert not calls
    screen.app.dependency_overrides[api.get_current_user] = lambda: SimpleNamespace(user_id='owner')
    assert screen.post(access, json={'enabled': True}).json() == {'enabled': True}
    screen.app.dependency_overrides.clear()
    response = screen.get(link)
    assert 'no-store' in response.headers['cache-control']
    assert response.json() == {'title': '撮影用', 'lines': [
        {'text': '▼冒頭', 'heading': True}, {'text': '確定した本文', 'heading': False}]}
    assert screen.get(link + 'z').status_code == 404
    assert screen.get('/script-listen/doc/' + ID).status_code == 401
    assert screen.get('/script-listen/doc/' + ID + '/comments').status_code == 401
    assert screen.post('/script-listen/doc/' + ID + '/edit', json={'old':'a', 'new':'b'}).status_code == 401
    assert calls == [ID]
    reader._slot(ID)['until'] = 0
    doc.update(_doc('更新した台本\n'))
    assert screen.get(link).json()['lines'][0]['text'] == '更新した台本'
    reader.set_enabled(ID, False)
    assert screen.get(link).status_code == 404
    assert calls == [ID, ID]


def test_other_account_cannot_open_editor_or_grant_access(screen):
    def other():
        return SimpleNamespace(user_id='someone-else')
    screen.app.dependency_overrides.update({api.get_current_user: other, api.get_optional_user: other})
    access = '/script-listen/access/' + ID
    assert screen.get(access).json()['editor'] is False
    assert screen.post(access, json={'enabled': True}).status_code == 403
    assert screen.get('/script-listen/doc/' + ID).status_code == 403
    assert not reader.enabled(ID)
