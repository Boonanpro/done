"""台本の部屋は台本で探す: 本体の部屋が後から変わっても、前の会話の部屋を開く（2026-12-02 履歴が消えて見えた件）。"""
import asyncio
import types

from app.services import script_rooms as R


class _Q:
    def __init__(self, db, table):
        self.db, self.table, self.filters, self.patch = db, table, [], None

    def select(self, *_a):
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def limit(self, _n):
        return self

    def update(self, patch):
        self.patch = patch
        return self

    def _get(self, row, key):
        if key.startswith('metadata->script->>'):
            return ((row.get('metadata') or {}).get('script') or {}).get(key.split('->>')[1])
        return row.get(key)

    def execute(self):
        rows = [r for r in self.db[self.table] if all(self._get(r, k) == v for k, v in self.filters)]
        if self.patch is not None:
            for r in rows:
                r.update(self.patch)
        return types.SimpleNamespace(data=[dict(r) for r in rows])


class _SB:
    def __init__(self, db):
        self.db = db

    def table(self, name):
        return _Q(self.db, name)


def test_finds_old_room_after_origin_moved(monkeypatch):
    from app.services import script_listen_thumbs as T
    monkeypatch.setattr(T, 'room_of', lambda _d: 'new-origin')
    created = []

    class _PS:
        async def create_project(self, **kw):
            created.append(kw)
            return {'id': 'p-new', 'room_id': 'r-new', 'title': kw['title']}

    import app.services.project_service as P
    monkeypatch.setattr(P, 'ProjectService', _PS)
    db = {'projects': [
        {'id': 'p-old', 'room_id': 'r-old', 'title': '台本: 3本目', 'user_id': 'u', 'origin_room_id': 'old-origin',
         'created_at': '2026-11-29', 'metadata': {'hidden': True, 'script': {'doc_id': 'D', 'origin_room_id': 'old-origin'}}},
        {'id': 'p-parent', 'room_id': 'new-origin', 'title': '本体', 'user_id': 'u', 'metadata': {}},
    ]}
    got = asyncio.run(R._ensure('u', 'D', _SB(db)))
    assert got['room_id'] == 'r-old'
    assert not created
    old = db['projects'][0]
    assert old['origin_room_id'] == 'new-origin'
    assert old['metadata']['script']['origin_room_id'] == 'new-origin'


def test_new_doc_still_gets_a_room(monkeypatch):
    from app.services import script_listen_thumbs as T
    monkeypatch.setattr(T, 'room_of', lambda _d: 'o')
    monkeypatch.setattr(R, '_doc_title', lambda _d: '新しい台本')

    class _PS:
        async def create_project(self, **kw):
            return {'id': 'p1', 'room_id': 'r1', 'title': kw['title']}

    import app.services.project_service as P
    monkeypatch.setattr(P, 'ProjectService', _PS)
    db = {'projects': [{'id': 'pp', 'room_id': 'o', 'title': '本体', 'user_id': 'u', 'metadata': {}}]}
    got = asyncio.run(R._ensure('u', 'D2', _SB(db)))
    assert got['room_id'] == 'r1'
