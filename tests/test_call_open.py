"""「出して」 on a call reaches any room's things at once. No live connection, model or owner data."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import call_catalog, call_direct, call_open, editor_rooms, voice_router, voice_sideband, voice_stage

VIDEO = dict(id='video:five', kind='video', title='スヤさん｜12体のAIエージェント', room='suya', content='five', at='2026-12-25', names=['スヤさんの5本目'], room_title='スヤさん')
OTHER = dict(id='video:four', kind='video', title='スヤさん｜太陽光と中華料理店', room='suya', content='four', at='2026-12-24', names=['スヤさんの4本目'], room_title='スヤさん')
THUMBS = dict(id='thumbs:five', kind='thumbs', title=VIDEO['title'], room='suya', content='five', at='2026-12-26', names=[], room_title='スヤさん',
              pictures=[dict(id=f't{i}', label=f'案{i}', updated='1') for i in (1, 2, 3)])
SCRIPT = dict(id='script:doc', kind='script', title='AI社員の台本', room='script-room', path='/script-listen?doc=doc', at='2026-12-20', names=[], room_title='台本')


def choice(key, p=.95, **rest):
    return {'choice': key, 'probabilities': {key: p, **rest}}


@pytest.fixture
def call(tmp_path, monkeypatch):
    monkeypatch.setattr(voice_stage, 'ROOT', tmp_path)
    monkeypatch.setattr(voice_stage, '_stages', {})
    monkeypatch.setenv('DAN_VOICE_ROUTER', '1')
    found = [THUMBS, VIDEO, OTHER, SCRIPT]
    monkeypatch.setattr(call_catalog, 'rows', AsyncMock(return_value=found))
    monkeypatch.setattr(call_catalog, 'known', lambda user: found)
    clip = dict(id='shot', timeline_start=0, timeline_end=6, asset_id='real')
    seq = {'duration': 6, 'tracks': [{'type': 'video', 'clips': [clip]}]}
    monkeypatch.setattr(call_direct.td, '_read_contents_raw', lambda room: [
        dict(id=i, title=t, timeline={'sequence': seq}) for i, t in (('five', VIDEO['title']), ('four', OTHER['title']))] if room == 'suya' else [])
    monkeypatch.setattr(editor_rooms, 'ensure_room', AsyncMock(side_effect=lambda user, room, content: {'room_id': 'editor-' + content}))
    monkeypatch.setattr(voice_sideband.Dialogue, 'set_focus', lambda self, room, title='': (setattr(self, 'focus_room', room), setattr(self, 'focus_title', title)))
    d = voice_sideband.Dialogue()
    d.standalone_call, d.session_id = True, 'live'
    stage = voice_stage.Stage('phone', 'live', d, lambda *a, **k: None, user_id='owner')
    stage.direct_allowed = True
    router = voice_router.Router('live', 'owner', 'phone', d, AsyncMock(), stage.record, {}, stage=stage, observe_only=True)
    router.reply = AsyncMock()
    router.running = lambda: []
    router.found = found
    d.opener = router
    return router


def says(call, words, route, target, about=None):
    call.dialogue.add('user', words)
    call.mark = (len(call.dialogue.history) - 1, 0)
    call.dialogue.heard_at = time.monotonic() - 1
    async def choose(state, questions, **kwargs):
        keys = {}
        for key, line in questions['target']['criteria'].items():
            kind = key.rstrip('0123456789')
            keys.setdefault(kind, []).append((key, line))
        spread = {next(k for k, l in keys[kind] if word in l): p for (kind, word), p in target.items()}
        best = max(spread, key=spread.get) if spread else 'none'
        spread.setdefault('none', max(0, 1 - sum(spread.values())))
        answers = {'route': route, 'target': {'choice': best, 'probabilities': spread}}
        if 'about' in questions and about: answers['about'] = choice(about)
        return {'available': True, 'answers': answers}
    call.judge = SimpleNamespace(choose=choose)
    return call.answer('id', time.monotonic())


@pytest.mark.asyncio
async def test_a_video_of_another_room_opens_and_takes_the_work_with_it(call):
    await says(call, 'スヤさんの5本目のエディター出して', choice('show'), {('video', '12体'): .9})
    assert call.stage.direct['kind'] == 'video' and call.stage.direct['id'] == 'five' and call.stage.direct['room'] == 'suya'
    assert call.dialogue.focus_room == 'editor-five'
    assert 'five' in call.dialogue.shown


@pytest.mark.asyncio
async def test_the_nearest_thing_opens_when_jev_is_only_fairly_sure(call):
    await says(call, 'エディター出して', choice('show'), {('video', '12体'): .5, ('video', '中華'): .1})
    assert call.stage.direct['id'] == 'five'


@pytest.mark.asyncio
async def test_a_clear_request_to_see_is_not_made_a_job(call):
    await says(call, 'AI社員の台本出して', choice('work', .6), {('script', '台本'): .85})
    assert call.stage.frame == '/script-listen?doc=doc'


@pytest.mark.asyncio
async def test_two_equal_things_are_listed_and_a_press_or_number_opens_one(call):
    await says(call, 'スヤさんの動画出して', choice('show'), {('video', '12体'): .4, ('video', '中華'): .4})
    view = call.stage.direct
    assert view['offer'] and len(view['rows']) == 2
    assert not await call_open.press(call.stage, 'owner', 'an older list', view['rows'][0]['id'])
    assert await call_open.press(call.stage, 'owner', view['rev'], 'video:four')
    assert call.stage.direct['id'] == 'four'


@pytest.mark.asyncio
async def test_thumbnails_large_one_by_number_and_back(call):
    await says(call, 'サムネ見せて', choice('show'), {('thumbs', '12体'): .9})
    assert call.stage.direct['gallery'] and not voice_stage.read_state('phone')['back']
    call.dialogue.add('user', '2番大きくして')
    assert '案2' in await call_direct.dispatch(call, '2番大きくして')
    assert 'content_id=t2' in call.stage.frame and voice_stage.read_state('phone')['back']
    assert await call_open.press(call.stage, 'owner', '', '')
    assert call.stage.direct['gallery'] and not voice_stage.read_state('phone')['back']


@pytest.mark.asyncio
async def test_chat_pictures_can_return_from_each_enlargement(call):
    pictures = [dict(path=f'/api/v1/files/{i}.jpg', label='', video=False) for i in (1, 2)]
    row = dict(id='pictures:two', title='追加の候補', kind='pictures', room='phone', at='2026-12-26', pictures=pictures)
    stage = call.stage
    assert (await call_open.open_row(stage, 'owner', 'live', row))['shown']
    for picture in reversed(pictures):
        view = voice_stage.read_state('phone')['direct']
        assert [r['path'] for r in view['rows']] == [p['path'] for p in pictures]
        assert await call_open.press(stage, 'owner', view['rev'], picture['path'])
        # The screen reads the file written when the scene changed, not the later in-memory state.
        state = voice_stage.read_state('phone')
        assert state['frame'] == picture['path'] and state['back']
        stage._apply('新しい見出し')
        assert voice_stage.read_state('phone')['back']
        assert await call_open.press(stage, 'owner', '', '')
        assert not voice_stage.read_state('phone')['back']
        assert not await call_open.press(stage, 'owner', '', '')
    assert voice_stage.read_state('phone')['direct']['gallery']
    assert call_open.shown_id(stage) == row['id']
    assert await call_open.press(stage, 'owner', stage.direct['rev'], pictures[0]['path'])
    await call_open.open_row(stage, 'owner', 'live', SCRIPT)
    assert voice_stage.read_state('phone')['frame'] == SCRIPT['path']
    assert await call_open.press(stage, 'owner', '', '')
    assert voice_stage.read_state('phone')['frame'] == pictures[0]['path'] and voice_stage.read_state('phone')['back']['list']


async def through(call):
    """A list, a video, a script and another video, one after the other."""
    for words, target in (('サムネ見せて', ('thumbs', '12体')), ('5本目の動画出して', ('video', '12体')), ('AI社員の台本出して', ('script', '台本')), ('4本目の動画出して', ('video', '中華'))):
        await says(call, words, choice('show'), {target: .9})


@pytest.mark.asyncio
async def test_every_screen_can_be_left_for_the_one_before_by_press_or_words(call):
    await through(call)
    stage = call.stage
    assert stage.direct['id'] == 'four' and not voice_stage.read_state('phone')['back']['list']
    back = voice_stage.read_state('phone')['back']
    assert back['title'] == SCRIPT['title']
    assert await call_open.press(stage, 'owner', back['rev'], '')
    assert stage.frame == SCRIPT['path'] and not stage.direct
    assert not await call_open.press(stage, 'owner', back['rev'], '')   # the same button pressed twice
    assert '戻した' in await call_direct.dispatch(call, '前の画面に戻して')
    assert stage.direct['id'] == 'five' and call.dialogue.focus_room == 'editor-five' and 'five' in call.dialogue.shown
    assert await call_direct.dispatch(call, '元に戻して') is None   # over a timeline this may be about an edit
    assert '戻した' in await call_direct.dispatch(call, 'あ、一つ前の画面に戻ってもらっていい？')
    assert stage.direct['gallery'] and call_open.shown_id(stage) == THUMBS['id']
    assert not voice_stage.read_state('phone')['back']
    assert '前の画面はない' in await call_direct.dispatch(call, '前の画面に戻して')
    assert '案2' in await call_direct.dispatch(call, '2番大きくして')   # the list that came back still works


@pytest.mark.asyncio
async def test_back_to_the_kind_he_names(call):
    await through(call)
    assert '戻した' in await call_direct.dispatch(call, 'さっきのサムネに戻して')
    assert call.stage.direct['gallery'] and not call.stage.past
    await says(call, 'AI社員の台本出して', choice('show'), {('script', '台本'): .9})
    assert call_open.back_words(call.stage, 'さっきの動画に戻して') == 0


@pytest.mark.asyncio
async def test_the_playhead_and_new_edits_are_there_on_return_and_an_unsaved_change_is_not(call):
    await says(call, '5本目の動画出して', choice('show'), {('video', '12体'): .9})
    call.stage.direct.update(at=3.5, selected='shot', pending={'message': 'x'})
    await says(call, 'AI社員の台本出して', choice('show'), {('script', '台本'): .9})
    assert '戻した' in await call_direct.dispatch(call, 'さっきのやつに戻して')
    view = call.stage.direct
    assert (view['at'], view['selected']) == (3.5, 'shot') and 'pending' not in view and not view['visible']


@pytest.mark.asyncio
async def test_a_message_draft_returns_in_its_present_state(call, monkeypatch):
    row = dict(id='p', status='pending', body='本文', title='', action_details={})
    call.stage._put_card(row)
    await says(call, 'AI社員の台本出して', choice('show'), {('script', '台本'): .9})
    monkeypatch.setattr(voice_stage, '_message_service', lambda: SimpleNamespace(get=lambda pid, user: dict(row, status='sent')))
    assert await call_open.press(call.stage, 'owner', '', '')
    assert call.stage.card['status'] == 'sent' and not call.stage.past


@pytest.mark.asyncio
async def test_the_map_closes_first_and_a_word_card_is_no_place_to_return_to(call):
    from app.services import call_flow
    await says(call, 'サムネ見せて', choice('show'), {('thumbs', '12体'): .9})
    call.stage._apply('値段', cue={'label': '値段', 'value': '5ドル', 'detail': ''})
    await says(call, 'AI社員の台本出して', choice('show'), {('script', '台本'): .9})
    assert call_flow.set_open(call.stage, True, call.stage.version)
    assert '戻した' in await call_direct.dispatch(call, '前の画面に戻して')
    assert not call.stage.direct and call.stage.frame == SCRIPT['path']
    assert '戻した' in await call_direct.dispatch(call, '前の画面に戻して')
    assert call.stage.direct['gallery']


@pytest.mark.asyncio
async def test_a_picture_finished_meanwhile_is_there_on_return(call, monkeypatch):
    from app.services import voice_stage_media
    monkeypatch.setattr(voice_stage_media, 'make', AsyncMock(return_value=('/api/v1/files/a.png', 9, 0)))
    media = dict(id='pic', prompt='絵', status='generating', image='', previous='')
    call.stage._put_media(media)
    await says(call, 'AI社員の台本出して', choice('show'), {('script', '台本'): .9})
    await call.stage._make_picture(media, '絵', None, None)
    assert await call_open.press(call.stage, 'owner', '', '')
    assert call.stage.media['status'] == 'done' and call.stage.media['image']


@pytest.mark.asyncio
async def test_opened_while_he_speaks_once_and_not_when_he_declines(call):
    short = call.candidates('スヤさんの5本目のエディター')
    key = next(k for k, r in short.items() if r['id'] == 'video:five')
    answers = {'route': choice('show'), 'target': choice(key)}
    await call.open_early(answers, short, '5本目は出さないで')
    assert not call.stage.direct
    await call.open_early(answers, short, '5本目のエディター出して')
    rev = call.stage.direct['rev']
    await says(call, '5本目のエディター出して', choice('show'), {('video', '12体'): .9})
    assert call.stage.direct['rev'] == rev   # the same thing is not loaded a second time


@pytest.mark.asyncio
async def test_another_matter_goes_back_to_the_calls_own_room(call, monkeypatch):
    await says(call, '5本目出して', choice('show'), {('video', '12体'): .9})
    assert call.dialogue.focus_room
    monkeypatch.setattr(voice_router, 'prepare_chat_task', AsyncMock(side_effect=RuntimeError('not in a test')))
    await asyncio.wait_for(says(call, '新幹線を調べて', choice('work'), {}, about='else'), 3)
    assert not call.dialogue.focus_room and not call.dialogue.shown


def test_nothing_fits_shows_nothing():
    answers = {'target': {'choice': 'none', 'probabilities': {'none': .85, 'video1': .1}}}
    assert voice_router.settle(answers, {'video1': VIDEO}, 'こすもすさんの動画出して', 'show') == ('show', None, .1, [])


def test_making_new_ones_is_still_work():
    answers = {'target': {'choice': 'none', 'probabilities': {'none': .6, 'thumbs1': .4}}}
    assert voice_router.settle(answers, {'thumbs1': THUMBS}, 'サムネの案を3つ出して', 'work')[0] == 'work'


def test_only_the_call_view_of_the_editor_may_be_framed():
    good = call_open.workspace('suya', 'five')
    assert voice_stage.frame_path(good) == good
    assert not voice_stage.frame_path('/production-workspace?room_id=suya&content_id=five')
    assert not voice_stage.frame_path('/production-workspace?room_id=a&content_id=b&app=0&call=1&next=//evil')


@pytest.mark.asyncio
async def test_without_the_list_the_editor_choice_stays(call, monkeypatch):
    monkeypatch.setattr(call_catalog, 'rows', AsyncMock(side_effect=OSError()))
    call.dialogue.opener, call.found = None, []
    try: await call.find_all()
    except OSError: pass
    assert 'editor' in voice_router.route_options(call.dialogue)


def test_the_call_reads_only_the_work_it_opens():
    from app.api.production_asset_routes import one_work
    works = [dict(id='v'), dict(id='t', video_id='v'), dict(id='other'), dict(id='x', video_id='other')]
    assert [c['id'] for c in one_work(works, 'v')] == [c['id'] for c in one_work(works, 't')] == ['v', 't']
    assert one_work(works, 'gone') == works
