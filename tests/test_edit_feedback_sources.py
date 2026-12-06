import json

import pytest

from app.services import timeline_authors, video_learning


def test_sources_across_edits(tmp_path, monkeypatch):
    from app.services import edit_feedback_sources as sources
    monkeypatch.setattr(video_learning, 'ROOT', tmp_path / 'private')
    monkeypatch.setattr(timeline_authors, 'UPLOAD_ROOT', tmp_path)
    before = {'tracks': [{'id': 'sub', 'clips': [{'id': 'a', 'text': '旧'}]}]}
    after = {'tracks': [{'id': 'sub', 'clips': [{'id': 'a', 'text': '実物'}]}]}
    timeline_authors.record('r', 'video', before, after, timeline_authors.OWNER)
    timeline_authors.record('r', 'video', after, before, {'kind': 'dan'})
    ann = dict(kind='clip', id='c1', start=6, end=9, note='ここで用紙を見せて', data={'clip_ids': ['a']})
    sources.clip('r', 'video', ann, 'j1')
    sources.clip('r', 'video', ann, 'j1')
    for mid, text in [('m1', '検査用紙を大きく'), ('m2', '🎙 その行が読めたらいい')]:
        sources.message('r', 'video', 'editor', {'id':mid,'sender_type':'human','content':text})
    sources.message('r', 'video', 'editor', {'id':'bot','sender_type':'ai','content':'直しました'})
    transcript = tmp_path / 'tr.txt'
    transcript.write_text('[0:07] 下の字幕が用紙に重なっている')
    sources.loom('r', 'video', 'https://www.loom.com/share/abc', transcript, '0:07', '下の字幕が用紙に重なっている')
    with pytest.raises(ValueError):
        sources.loom('r', 'video', 'https://www.loom.com/share/abc', transcript, '0:07', 'ダンの想像')
    rows = sources.read('r', 'video')
    assert sorted(r['source'] for r in rows) == ['chat','clip','loom','manual','voice']
    assert sources.read('r', 'other') == []
    edit = next(r for r in rows if r['source']=='manual')['detail']['changes'][0]
    assert edit['clip_id']=='a' and edit['before']['text']=='旧' and edit['after']['text']=='実物'
    assert '直しました' not in json.dumps(rows, ensure_ascii=False)


def test_accepted_version_reaches_learning_once(tmp_path, monkeypatch):
    from app.services import edit_feedback_sources as s
    monkeypatch.setattr(video_learning, 'ROOT', tmp_path)
    monkeypatch.setattr(video_learning, 'LEDGER', tmp_path / 'ledger.json')
    monkeypatch.setenv('DAN_VIDEO_LEARNING_NO_JOBS', '1')
    s.clip('case', 'w', dict(kind='clip', note='この文字は白で', id='c7'), 'job7')
    s.message('case', 'w', 'e', dict(sender_type='human', id='m9', content='この字幕でいい'))
    args = ('case', 'w', 'sub7', 'v3', ['clip/job7'], 'chat/m9')
    with pytest.raises(ValueError):
        s.learn(*args, '動画全部これでいい', '字幕を直した')
    for _ in range(2):
        s.learn(*args, 'この字幕でいい', 'この字幕を白にした')
    records = video_learning.load()['records']
    assert len(records) == 1
    assert records[0]['scene'] == 'sub7' and records[0]['video'] == 'v3'
    assert {r['source'] for r in records[0]['source_evidence']} == {'chat', 'clip'}
    assert s.decisions('case', 'w')[0]['words'] == 'この字幕でいい'
    assert s.decisions('other', 'w') == []
