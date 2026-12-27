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
    monkeypatch.setattr(reader.S, 'CHANGED', tmp_path / 'changed')
    monkeypatch.setattr(reader.S, 'version', lambda key: None)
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
    body = response.json()
    assert body.pop('tag')
    assert body == {'title': '撮影用', 'cast': [], 'lines': [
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


def test_each_line_knows_its_speaker():
    body = reader._body(_doc('◎台本\n', '＃ヨダ\n', '質問\n', '［画面を出す］\n', '＃スヤ\n', '答え\n'))
    assert body['cast'] == ['ヨダ', 'スヤ']
    assert [(x['text'], x.get('who'), x.get('tag')) for x in body['lines']] == [
        ('＃ヨダ', 'ヨダ', True), ('質問', 'ヨダ', None), ('［画面を出す］', None, None),
        ('＃スヤ', 'スヤ', True), ('答え', 'スヤ', None)]


def test_waiting_reader_gets_an_edit_at_once_and_ignores_unseen_changes(screen, monkeypatch):
    import threading
    import time
    doc = _doc('最初の文\n')
    fetched = []
    monkeypatch.setattr(reader.S, 'fetch', lambda key: fetched.append(key) or doc)
    monkeypatch.setattr(reader, 'LOOK', 30)
    monkeypatch.setattr(reader, 'HOLD', 1)
    reader.set_enabled(ID, True)
    link = '/script-listen/reader/' + ID
    tag = screen.get(link).json()['tag']
    reader.S._changed(ID)          # a write that leaves the visible text alone
    began = time.monotonic()
    assert screen.get(link, params={'since': tag}).json()['tag'] == tag
    assert time.monotonic() - began >= 0.9 and len(fetched) == 2

    monkeypatch.setattr(reader, 'HOLD', 20)
    def edit():
        doc.update(_doc('直した文\n'))
        reader.S._changed(ID)
    threading.Timer(0.5, edit).start()
    began = time.monotonic()
    assert screen.get(link, params={'since': tag}).json()['lines'][0]['text'] == '直した文'
    assert time.monotonic() - began < 2
