"""Read the right sound without changing the printed script, another voice or another doc."""
import json

from app.services import script_listen as S

DOC = 'sample_document_1'


def test_reading_and_filler(tmp_path, monkeypatch):
    folder = tmp_path / 'readings'
    folder.mkdir()
    monkeypatch.setattr(S, 'STATE', tmp_path)
    monkeypatch.setattr(S, 'CACHE', tmp_path / 'cache')
    monkeypatch.setattr(S, 'OWN_DOCS', tmp_path / 'own-voice-docs.json')
    monkeypatch.setattr(S, '_own_done', {})
    monkeypatch.setattr(S, 'version', lambda d: 'same')
    monkeypatch.setattr(S, 'view', lambda d: ({}, [], None))
    monkeypatch.setattr(S, 'warm', lambda vs: None)
    monkeypatch.setattr(S, 'start_own_voice_filler', lambda: None)
    monkeypatch.setattr(S, 'watch_soon', lambda d: None)
    lines = ['20歳になりました。', '今日は雨です。', '生地は生ものです。']
    monkeypatch.setattr(S, 'outline', lambda d: [dict(kind='say', gap='p', text=t, speak=t, para=i)
                                               for i, t in enumerate(lines)])

    def make(t, v, g, urgent=False):
        S.CACHE.mkdir(exist_ok=True)
        (S.CACHE / (S.clip_key(t, v, g) + '.mp3')).touch()

    monkeypatch.setattr(S, 'synthesize', make)
    before = S.read(DOC, 'pornanti')['units']
    assert S.fill_own_once() == 3
    path = folder / (DOC + '.json')
    path.write_text(json.dumps({'20歳': 'はたち', '生': 'なま', '生地': 'きじ'}))
    after = S.read(DOC, 'pornanti')['units']
    assert [u['text'] for u in after] == lines
    assert [u['speak'] for u in after] == ['はたちになりました。', lines[1], 'きじはなまものです。']
    assert [u['key'] != b['key'] for u, b in zip(after, before)] == [True, False, True]
    assert S.fill_own_once() == 2
    assert all(u['ready'] for u in S.read(DOC, 'pornanti')['units'])
    assert [u['speak'] for u in S.read(DOC + '2', 'pornanti')['units']] == lines
    assert [u['speak'] for u in S.read(DOC, S.DEFAULT_VOICE)['units']] == lines


def test_add_reading_is_atomic_and_can_be_undone(tmp_path, monkeypatch):
    import pytest
    from scripts.script_reading import update
    doc = 'example_document_12345'
    monkeypatch.setattr(S, 'STATE', tmp_path)
    monkeypatch.setattr(S, 'view', lambda d: ({}, [], None))
    monkeypatch.setattr(S, 'outline', lambda d: [dict(kind='say', gap='s', speak='明日は晴れ。')])
    said = []
    monkeypatch.setattr(S, 'synthesize', lambda t, *a, **kw: said.append(t))
    update(doc, ['明日=あした'])
    assert said == ['あしたは晴れ。']
    with pytest.raises(ValueError):
        update(doc, ['不在=ふざい'])
    with monkeypatch.context() as m:
        def fail(*args, **kwargs):
            raise RuntimeError()
        m.setattr(S, 'synthesize', fail)
        with pytest.raises(RuntimeError):
            update(doc, ['明日=あす'])
    assert S._readings(doc) == {'明日': 'あした'}
    update(doc, ['明日='])
    assert said[-1] == '明日は晴れ。'
    assert S._readings(doc) == {}
