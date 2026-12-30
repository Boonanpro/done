"""スヤの次回の初稿で、文字・枠・カメラのずれを止める。"""

import pytest
from PIL import Image, ImageDraw

from app.services import suya_kata as K


def make():
    return K.Kata({k: {} for k in ['cam', 'demo', 'opening', K.AID['top']]}, None, 'suya-youtube')


def check(k):
    return K.check(k.sequence({}, 60))


def test_mincho_matches_dialogue_for_both_roles_and_excludes_titles():
    k = make()
    ordinary = k.talk(1, 2, 'M', '質問です')
    for i, note in enumerate((False, True)):
        c = k.center(3+i, 4+i, '本当ですか？', note=note)
        assert c['style']['fontSize'] == ordinary['style']['fontSize'] == 1.3
    k.cap(5, 30, 33, '会社を買う', 't2', 'タイトル')
    assert not check(k)['center-mincho']
    for c in (k.O[7][-1], k.O[8][0]):
        c['style']['fontSize'] = 1.9
    assert len(check(k)['center-mincho']) == 2


def test_topic_old_and_new_and_manual_reposition():
    k = make()
    k.topics([(0, '第2位 制限を気にせず使う'), (4, '売り時'), (8, 'AIで何が変わる？')], 12)
    assert not check(k)['topic-layout']
    a, b, c = k.O[6]
    assert a['style']['fontSize'] > .65
    assert b['style']['fontSize'] >= a['style']['fontSize']
    a['style'].update(x=-.321, y=.902, fontSize=.55)
    b['style']['y'] -= .02
    c['style']['x'] += .03
    assert len(check(k)['topic-layout']) == 3
    k.O[5][0]['timeline_end'] = 9
    assert any('枠がない' in item for item in check(k)['topic-layout'])
    with pytest.raises(ValueError):
        k.topics([(13, 'とても長い話題名'*6)], 16)


def test_title_panels_check_ink_inside_each_cell():
    k = make()
    title = k.media(3, 0, 5, 'opening', 'タイトル｜投資')
    assert check(k)['title-band']
    boxes = [(0, 0, 560, 80), (560, 0, 940, 80)]
    cells = []
    for box in boxes:
        x, y, u, v = K.band_cell(box, (480, 66))['ink']
        mask = Image.new('L', (940, 80))
        ImageDraw.Draw(mask).rectangle((x, y, u-1, v-1), fill=255)
        cells.append(K.measure_cell(box, mask))
    K.title_band(title, cells)
    assert not check(k)['title-band']
    title['title_band']['cells'][1]['ink'] = [602, 18, 939, 68]
    assert check(k)['title-band']
    K.title_band(title, [])
    assert not check(k)['title-band']
    title['asset_id'] = 'changed'
    assert check(k)['title-band']


def test_locked_face_across_cuts_while_zooming_then_holding():
    k = make()
    parts = [k.media(0, i, i+1, 'cam', '本編', src=i*3) for i in range(3)]
    K.portrait(parts, .41, scale=1.28, ramp=1.2)
    assert not check(k)['camera']
    assert parts[0]['motion_keys'][-1]['x'] == parts[1]['motion_keys'][0]['x']
    assert abs(.5+(.41-.5)*1.28+parts[2]['transform']['x']-.5) < .01
    parts[2]['transform']['x'] -= .015
    assert check(k)['camera']
    parts[2]['transform']['x'] += .015
    parts[0]['motion_keys'][-1]['x'] += .01
    assert check(k)['camera']


def test_no_empty_right_or_retracking_even_if_two_anchors_were_requested():
    k = make()
    parts = [k.media(0, i, i+1, 'cam', '本編', tf=(1.22, -.11, 0)) for i in range(2)]
    parts[1]['transform']['x'] = -.085
    assert check(k)['camera']
    for c, fx in zip(parts, [.42, .47]):
        K.portrait([c], fx)
    assert check(k)['camera']
    K.portrait(parts, .41)
    parts[0]['motion_keys'] = [dict(t=0, **parts[0]['transform']), dict(t=.5, scale=1.28, x=0)]
    assert any('同じ倍率' in item for item in check(k)['camera'])
    right = k.media(3, 0, 2, 'demo', '右の実演', tf=(.42, .24, 0))
    K.portrait(parts, .41, scale=1.28, right=right)
    assert not check(k)['camera']
    right['timeline_end'] = 1.5
    assert check(k)['camera']
    right['timeline_end'] = 2
    right['transform']['x'] = -.3
    assert check(k)['camera']
    k.O[3].clear()
    assert check(k)['camera']
    K.portrait(parts, .41)
    assert not check(k)['camera']


def test_screen_zoom_and_unrelated_channels_are_not_subject_to_portrait_rules():
    from app.services import video_first_draft as draft
    k = make()
    k.media(2, 0, 1, 'demo', '実演', tf=(1.3, -.11, 0))
    k.media(0, 0, 1, 'cam', '本編')
    assert not check(k)['camera']
    assert not draft.automatic('kosmos-invest', k.sequence({}, 2))
    sheet = draft.sheet('suya-youtube')
    for name in ('camera', 'topic-layout', 'title-band', 'center-mincho'):
        assert sheet['checks'][name]['refs'] == [draft.AUTO]


def test_periodic_qr_keeps_left_title_hides_logo_and_has_a_readable_window():
    k = make()
    k.imp = lambda *_: 'demo'
    k.topics([(0, '店舗の選び方'), (77, '人件費は？')], 600)
    for start in (61, 250, 490):
        k.small(start, start+20, 'band')
    seq = k.sequence({}, 620)
    errors = K.check(seq)
    assert not errors['line-small'] and not errors['topic-layout']
    plates = seq['tracks'][5]['clips']
    assert [(p['timeline_start'], p['timeline_end']) for p in plates
            if p.get('crop', {}).get('right') == .3] == [(61, 81), (250, 270), (490, 510)]
    assert all(not p.get('crop') for p in plates[::2])
    assert not k.O[5][0].get('crop') and len(k.O[5]) == 1
    plates[0]['crop'] = plates[1]['crop']
    assert K.check(seq)['line-small']
    del plates[0]['crop']
    plates[1]['timeline_start'] += .5
    assert K.check(seq)['topic-layout']
    assert K.check(seq)['line-small']


@pytest.mark.parametrize('starts,length', [([60, 200, 300], 10), ([245, 340, 450], 20),
                                           ([60, 300], 20), ([60, 240, 350, 450], 35)])
def test_qr_rejects_short_late_missing_or_overlong_runs(starts, length):
    k = make()
    k.imp = lambda *_: 'demo'
    k.topics([(0, '事業を買う')], 600)
    for start in starts:
        k.small(start, start+length, 'band')
    assert K.check(k.sequence({}, 620))['line-small']


def test_ending_qr_stays_still_and_rejects_position_jump():
    k = K.Kata({a: {'metadata': {'duration': 2}} for a in [*K.AID.values(), K.SE['end'][0], 'band']}, lambda *_: 'band', 'suya-youtube')
    k.ending(50, 'band')
    seq = k.sequence({}, 60)
    card = seq['tracks'][3]['clips'][0]
    assert not card.get('motion_keys') and not K.check(seq)['ending']
    card['motion_keys'] = [dict(t=0, x=0, ease='hold'), dict(t=3, x=-.08)]
    assert K.check(seq)['ending']
    seq['tracks'][3]['clips'].remove(card)
    assert K.check(seq)['ending']


def test_voice_cta_is_not_an_extra_periodic_qr():
    k = make()
    k.imp = lambda *_: 'demo'
    k.topics([(0, '問い合わせ方法')], 600)
    for start, length in ((30, 15), (200, 30), (400, 21)):
        k.small(start, start+length, 'band')
    k.img(3, 530, 538, 'band', 'LINE案内｜相談会のQR')
    seq = k.sequence({}, 620)
    assert not K.check(seq)['line-small']
    assert seq['tracks'][5]['clips'][-2]['timeline_start'] == 530
    seq['tracks'][5]['clips'][-1]['timeline_end'] -= .48
    assert K.check(seq)['topic-layout']
