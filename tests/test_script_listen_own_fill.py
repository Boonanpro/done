"""The owner's voice is made for the whole script in the background (12/17)."""
import time

from app.services import script_listen as S


def _setup(tmp_path, monkeypatch, units, cast_voice=None):
    monkeypatch.setattr(S, 'STATE', tmp_path)
    monkeypatch.setattr(S, 'CACHE', tmp_path / 'cache')
    monkeypatch.setattr(S, 'OWN_DOCS', tmp_path / 'own-voice-docs.json')
    monkeypatch.setattr(S, '_own_done', {})
    monkeypatch.setattr(S, 'view', lambda doc_id, doc=None: ({}, [], None))
    monkeypatch.setattr(S, 'outline', lambda doc: [dict(u) for u in units])
    monkeypatch.setattr(S, 'cast_of', lambda doc_id, us, voice=S.DEFAULT_VOICE:
                        [{'name': '相手', 'voice': cast_voice or 'mai'}])
    monkeypatch.setattr(S, 'version', lambda doc_id: 'rev1')
    made = []

    def fake(speak, voice, gap, urgent=True):
        made.append((speak, voice, urgent))
        (S.CACHE).mkdir(parents=True, exist_ok=True)
        (S.CACHE / f'{S.clip_key(speak, voice, gap)}.mp3').write_bytes(b'x')
    monkeypatch.setattr(S, 'synthesize', fake)
    return made


UNITS = [{'kind': 'say', 'speak': '一文目です。', 'gap': 's'},
         {'kind': 'image'},
         {'kind': 'say', 'speak': '二文目です。', 'gap': 'p'},
         {'kind': 'say', 'speak': '相手の文です。', 'gap': 's', 'who': '相手'}]


def test_remembered_script_is_made_in_owner_voice_and_not_again(tmp_path, monkeypatch):
    made = _setup(tmp_path, monkeypatch, UNITS)
    S.remember_own('doc1', 'pornanti', True)
    assert S.fill_own_once() == 2
    assert [m[0] for m in made] == ['一文目です。', '二文目です。']      # the character keeps their own voice
    assert all(m[1] == 'pornanti' and m[2] is False for m in made)    # behind the listener's clips
    made.clear()
    assert S.fill_own_once() == 0 and made == []


def test_edited_sentence_alone_is_made_again(tmp_path, monkeypatch):
    units = [dict(u) for u in UNITS]
    made = _setup(tmp_path, monkeypatch, units)
    S.remember_own('doc1', 'pornanti', True)
    S.fill_own_once(); made.clear()
    units[2]['speak'] = '直した二文目です。'
    monkeypatch.setattr(S, 'version', lambda doc_id: 'rev2')
    assert S.fill_own_once() == 1 and made[0][0] == '直した二文目です。'


def test_character_in_owner_voice_and_forgetting(tmp_path, monkeypatch):
    made = _setup(tmp_path, monkeypatch, UNITS, cast_voice='pornanti')
    S.remember_own('doc1', 'aida-calm', True)
    S.fill_own_once()
    assert [m[0] for m in made] == ['相手の文です。']
    made.clear()
    S.remember_own('doc1', 'aida-calm', False)          # read again with nobody in his voice
    monkeypatch.setattr(S, 'version', lambda doc_id: 'rev9')
    (tmp_path / 'cache').joinpath('x').write_bytes(b'')
    assert S.fill_own_once() == 0 and S._own_docs() == {}


def test_old_scripts_are_left(tmp_path, monkeypatch):
    made = _setup(tmp_path, monkeypatch, UNITS)
    S.remember_own('doc1', 'pornanti', True)
    docs = S._own_docs(); docs['doc1']['at'] = time.time() - 30 * 86400
    S.OWN_DOCS.write_text(__import__('json').dumps(docs))
    assert S.fill_own_once() == 0
