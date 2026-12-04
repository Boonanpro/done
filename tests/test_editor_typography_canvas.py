from PIL import Image

from app.services import editor_media, timeline_draft


def test_full_canvas_keeps_text_anchor_after_edit(tmp_path, monkeypatch):
    monkeypatch.setattr(timeline_draft, 'UPLOAD_ROOT', tmp_path / 'rooms')
    image = Image.new('RGBA', (100, 80))
    image.paste((255, 0, 0, 255), (30, 40, 70, 52))
    source = tmp_path / 'caption.png'
    image.save(source)
    actual = editor_media.import_media('sample', source, preserve_canvas=True)
    assert actual['ok']
    with Image.open(actual['path']) as saved:
        assert saved.size == image.size
        assert saved.getbbox() == image.getbbox()


def test_ae_source_is_editable_on_placement_including_copied_and_replaced_media():
    from app.services import timeline_commands as tc

    spec = {'template': 'title', 'values': ['会社を買う']}
    scene = {'width': 1920, 'height': 1080, 'html': '<svg/>',
             'ae_title': {'key': 'title', 'text': '会社を買う'}}
    assets = {
        'title': {'kind': 'image', 'metadata': {'ae_text': spec, 'ae_scene': scene}},
        'composite': {'kind': 'image', 'metadata': {'ae_text': {'template': 'opening', 'values': ['左', '右']}}},
        'photo': {'kind': 'image', 'metadata': {}},
    }
    seq = {'format': '16:9', 'tracks': []}
    clip_id = tc.add_clip(seq, assets, asset_id='title', timeline_start=0, duration=3)['clip_id']
    clip = tc._find_clip(seq, clip_id)[2]
    assert clip['asset_id'] is None and clip['scene']['ae_title']['text'] == '会社を買う'
    assert tc.set_clip(seq, clip_id=clip_id, text='引き継ぐ')['ok']
    assert clip['scene']['params']['edits']['title']['text'] == '引き継ぐ' and 'params' not in scene

    clip_id = tc.append_clip(seq, assets, asset_id='composite', source_start=0, duration=2)['clip_id']
    clip = tc._find_clip(seq, clip_id)[2]
    assert clip['ae_text']['values'] == ['左', '右'] and clip['asset_id'] == 'composite'
    assert tc.set_clip_props(seq, assets, clip_id=clip_id, props={'asset_id': 'photo'})['ok']
    assert 'ae_text' not in clip and clip['asset_id'] == 'photo'
    assert tc.set_clip_props(seq, assets, clip_id=clip_id, props={'asset_id': 'composite'})['ok']
    assert clip['ae_text']['values'] == ['左', '右']


def test_template_edit_keeps_other_fields_design_and_trim(tmp_path, monkeypatch):
    import json
    from scripts.ae_typography import render as worker

    room = 'd744bb7e-f707-42df-aef4-fc8ca7dad573'
    content = '95fe95aa-4c79-4cde-84ae-eb866d0bd2da'
    folder = tmp_path / room
    folder.mkdir()
    monkeypatch.setattr(timeline_draft, 'UPLOAD_ROOT', tmp_path)
    recipe = {'component': 'original', 'license_project': 'test', 'font': 'Original-Font',
              'text_color': '#ff0000', 'values': {'表題': '初稿', '写真': 'photo', '副題': '本文'}}
    clip = {'id': 'title', 'asset_id': 'original', 'envato': recipe,
            'ae_text': {'template': 'envato', 'labels': ['表題', '副題'], 'values': ['初稿', '本文']},
            'source_start': .5, 'source_end': 1.25, 'timeline_start': 1, 'timeline_end': 1.75}
    path = tmp_path / 'image.png'
    Image.new('RGB', (100, 100)).save(path)
    (folder / 'assets.json').write_text(json.dumps([{'id': 'photo', 'kind': 'image', 'local_path': str(path)},
                                                    {'id': 'original', 'kind': 'image', 'local_path': str(path)}]))
    sequence = {'format': '16:9', 'tracks': [{'type': 'video', 'clips': [clip]}]}
    contents = folder / 'contents.json'
    contents.write_text(json.dumps([{'id': content, 'timeline': {'sequence': sequence}}]))
    item = {'id':'original','fields':[{'label':k, 'type': 'photo' if k == '写真' else 'text'} for k in recipe['values']]}
    monkeypatch.setattr(worker.shelf, 'catalog', lambda **kwargs: [item])
    def draw(actual, inputs, folder, **style):
        assert actual == item and inputs == ['改稿', str(path), '本文']
        assert style['font'] == 'Original-Font' and style['text_color'] == [1, 0, 0]
        return path
    monkeypatch.setattr(worker.shelf, 'render', draw)
    request = {'room': room, 'content': content, 'clip': 'title', 'asset': 'original',
               'original': ['初稿', '本文'], 'values': ['改稿', '本文'], 'operation':'edit'}
    worker.update(request)
    after = json.loads(contents.read_bytes())[0]['timeline']['sequence']['tracks'][0]['clips'][0]
    assert after['envato']['values'] == {'表題': '改稿', '写真': 'photo', '副題': '本文'}
    assert after['ae_text']['values'] == ['改稿', '本文']
    assert [after[k] for k in ('source_start','source_end','timeline_start','timeline_end')] == [.5,1.25,1,1.75]
    import pytest
    with pytest.raises(ValueError, match='クリップが変わりました'):
        worker.update(request)
