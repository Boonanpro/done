import copy
import json

import pytest

from app.services import editor_workflows, timeline_authors, timeline_draft, timeline_live
from app.services.lane_switches import clip_lanes


def clip(cid, lane, start, end, **fields):
    return dict(id=cid, layer=lane, timeline_start=start, timeline_end=end, **fields)


def track(kind, cid, *clips):
    return dict(type=kind, id=cid, clips=list(clips))


@pytest.fixture
def work(tmp_path, monkeypatch):
    for module in (timeline_draft, timeline_authors):
        monkeypatch.setattr(module, 'UPLOAD_ROOT', tmp_path)
    room = tmp_path / 'room'
    room.mkdir()

    def put(seq):
        (room / 'contents.json').write_text(json.dumps([{'id': 'work', 'timeline': {'sequence': seq}}]))
    return put


def read():
    return timeline_live.live_sequence('room', 'work')[1]


def add_tracks(tracks, checkpoint=False):
    d = timeline_draft.create_draft('room', 'work')
    d['sequence']['tracks'].extend(tracks)
    if checkpoint:
        d['live_updates'] = True
        timeline_draft.save_draft(d)
        result = timeline_draft.publish_checkpoint('room', d['draft_id'])
    else:
        result = editor_workflows.commit(d, set(d['baseline_problems']))
    assert result.get('ok'), result
    return {c: z for c, (_, z) in clip_lanes(read()['tracks']).items()}


@pytest.mark.parametrize('checkpoint', [True, False])
def test_edits_reuse_rows_and_preserve_manual_placements(work, checkpoint):
    original = track('caption', 'hand', clip('manual', 7.5, 0, 1, text='残す'))
    work({'duration': 10, 'tracks': [original], 'lane_switches': {'visual-2': {'locked': True}}})
    first = track('caption', 'a', clip('one', 16.25, 2, 4, text='前'))
    second = track('caption', 'b', clip('two', 22.5, 4, 6, text='次'))
    assert add_tracks([first, second], checkpoint) == {'manual': 7.5, 'one': 3, 'two': 3}
    assert read()['tracks'][0] == original

    before = read()
    after = copy.deepcopy(before)
    after['tracks'][1]['clips'][0]['layer'] = 10
    work(after)
    timeline_authors.record('room', 'work', before, after, timeline_authors.OWNER)
    lanes = add_tracks([track('caption', 'c', clip('three', 19, 6, 8, text='追加'))], checkpoint)
    assert lanes == {'manual': 7.5, 'one': 10, 'two': 3, 'three': 3}


def test_integer_lanes_keep_stack_even_when_a_fraction_has_to_move_up():
    from app.services.visual_lane_layout import compact
    rows = [track('video', 'base', clip('base', 0, 0, 8)),
            track('video', 'page', clip('page', .25, 1, 3)),
            track('caption', 'cap', clip('caption', .75, 1, 3, text='字')),
            track('video', 'picture', clip('picture', 20, 1, 3))]
    seq = {'tracks': rows}
    compact(seq)
    assert [t['clips'][0]['layer'] for t in rows] == [0, 1, 2, 3]


def test_audio_roles_reuse_rows_and_leave_muted_or_hidden_items_alone():
    from app.services.visual_lane_layout import compact
    hidden = track('caption', 'hidden', clip('hidden', 6.5, 0, 4))
    hidden['hidden'] = True
    locked = clip('locked', 8, 0, 1, locked=True)
    muted = clip('muted', 3.25, 0, 2)
    seq = {'tracks': [hidden, track('video', 'v', locked),
                      track('audio', 'a', muted, clip('dialogue', 0, 0, 6, role='dialogue'),
                            clip('hit', 9.5, 2, 3, role='sfx'), clip('hit2', 15, 4, 5, role='sfx'),
                            clip('bgm', 18, 1, 6, role='bgm'))],
           'lane_switches': {'audio-1': {'locked': True}, 'audio-3.25': {'muted': True}}}
    protected = copy.deepcopy([hidden, locked, muted])
    compact(seq)
    assert [hidden, locked, muted] == protected
    assert [c['layer'] for c in seq['tracks'][-1]['clips']] == [3.25, 0, 2, 2, 4]
    assert compact(seq)['moved'] == 0


def test_removing_overlap_packs_earlier_additions_but_a_concurrent_manual_move_sticks(work):
    work({'duration': 12, 'tracks': []})
    rows = [track('caption', name, clip(name, z, start, end, text=name))
            for name, z, start, end in [('one', 20, 0, 3), ('two', 40, 1, 4), ('three', 22, 5, 9)]]
    assert add_tracks(rows) == {'one': 2, 'two': 3, 'three': 2}
    d = timeline_draft.create_draft('room', 'work')
    d['sequence']['tracks'][0]['clips'] = []
    timeline_draft.save_draft(d)
    before = read()
    after = copy.deepcopy(before)
    after['tracks'][-1]['clips'][0]['layer'] = 9.75
    work(after)
    timeline_authors.record('room', 'work', before, after, timeline_authors.OWNER)
    assert timeline_draft.commit_draft('room', d['draft_id'], lambda *_: [])['ok']
    assert clip_lanes(read()['tracks']) == {'two': ('visual', 2), 'three': ('visual', 9.75)}


def test_fractional_stack_under_a_fixed_foreground():
    from app.services.visual_lane_layout import compact
    seq = {'tracks': [track('video', 'v', clip('back', .5, 0, 3),
                            clip('overlay', .75, 1, 3), clip('manual', 1, 2, 3)),
                      track('caption', 'c', clip('later', 16.5, 4, 5))]}
    assert compact(seq, eligible={'back', 'overlay', 'later'})['ok']
    assert [z for _, z in clip_lanes(seq['tracks']).values()] == [.5, .75, 1, 2]


def test_cut_preserves_a_manual_lane_for_both_halves_on_later_commits(work):
    work({'duration': 12, 'tracks': [track('caption', 'hand', clip('manual', 7.5, 0, 8, text='分割'))]})
    assert timeline_live.apply_edit('room', 'work', 'split_clip', {'clip_id': 'manual', 'at': 3})['ok']
    rows = add_tracks([track('caption', 'c', clip('later', 14, 8, 10, text='追加'))])
    assert list(rows.values()) == [7.5, 7.5, 2]
