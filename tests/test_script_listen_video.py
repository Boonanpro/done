"""台本室に映像も出す（2026-12-14 本人「その台本室に今画像しかないですけど、あの、映像も入れてください」）。
ドキュメントには映像の1コマの絵を入れ、その絵のリンクに映像の住所を付ける。台本室はそれを映像として出す。"""
from app.services import script_listen as S


def _doc(link=None):
    ts = {'link': {'url': link}} if link else {}
    return {'inlineObjects': {'i.0': {'inlineObjectProperties': {'embeddedObject': {'imageProperties': {'contentUri': 'https://lh7.googleusercontent.com/x'}}}}},
            'body': {'content': [
                {'paragraph': {'elements': [{'startIndex': 1, 'endIndex': 4, 'textRun': {'content': '前の文\n', 'textStyle': {}}}]}},
                {'paragraph': {'elements': [{'startIndex': 5, 'endIndex': 6, 'inlineObjectElement': {'inlineObjectId': 'i.0', 'textStyle': ts}}]}},
            ]}}


def _image(doc):
    return next(u for u in S.outline(doc) if u['kind'] == 'image')


def test_picture_linked_to_our_film_shows_as_film_by_path():
    u = _image(_doc('https://dan.paina.info/api/v1/files/genkou-video-ab12.mp4'))
    assert u['video'] == '/api/v1/files/genkou-video-ab12.mp4'
    assert u['src'].startswith('https://lh7')            # the frame stays the cover


def test_film_elsewhere_keeps_its_address():
    assert _image(_doc('https://example.com/a/b.MOV?x=1'))['video'] == 'https://example.com/a/b.MOV?x=1'


def test_plain_picture_and_page_link_stay_pictures():
    assert 'video' not in _image(_doc())
    assert 'video' not in _image(_doc('https://example.com/page'))
    assert 'video' not in _image(_doc('javascript:alert(1).mp4'))


def test_film_reserves_its_frame_before_the_poster_arrives():
    doc = _doc('https://example.com/portrait.mp4')
    obj = doc['inlineObjects']['i.0']['inlineObjectProperties']['embeddedObject']
    obj['size'] = {'width': {'magnitude': 225}, 'height': {'magnitude': 500}}
    assert _image(doc)['posterRatio'] == 0.45
    obj['size']['height']['magnitude'] = 0
    assert 'posterRatio' not in _image(doc)
