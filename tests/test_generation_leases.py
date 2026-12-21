"""Pins count only while their call or turn goes on (2026-12-21: the owner's room stayed on the 12/18 release)."""
import asyncio
import os
import time

import pytest

from app.core import generations as G, gateway
from app.core import generation_retirement as R
from app.core import code_follow as F


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(G, 'ROOT', tmp_path)
    monkeypatch.setattr(G, '_held', {})
    monkeypatch.setattr(G, '_start_renewer', lambda: None)
    monkeypatch.setenv('DAN_GENERATION', 'old')
    old = {'id': 'old', 'core': 9201, 'sandbox': 8201, 'owner': G.identity()}
    new = {'id': 'new', 'core': 9202, 'sandbox': 8202, 'owner': G.identity()}
    G.write('release-old', old); G.write('release-new', new)
    G.write('active', new)
    return old, new


def age(name, seconds):
    saved = G.read(name); saved['renewed'] = time.time() - seconds; G.write(name, saved)


def test_a_pin_nobody_renews_lapses_although_its_process_lives(registry):
    old, new = registry
    G.track('voice-room', 'room')
    assert G.target('core', 'room') == old['core']
    age(G.key('voice-room', 'room'), G.LEASE + 1)
    assert G.target('core', 'room') == new['core']
    assert list(G.refs('old')) == []
    assert G.sweep() == [G.key('voice-room', 'room') + '.json']


def test_renewal_keeps_a_going_pin_and_drops_an_ended_one(registry):
    old, new = registry
    going = {'call': True}
    G.track('call', 's1', alive=lambda: going['call'])
    age(G.key('call', 's1'), G.LEASE - 5)
    G.renew_once()
    assert G.owner('call', 's1')['id'] == 'old'
    going['call'] = False
    G.renew_once()
    assert G.owner('call', 's1') is None
    assert not (G.ROOT / (G.key('call', 's1') + '.json')).exists()


def test_a_pin_taken_over_by_another_process_is_not_renewed(registry):
    G.track('room', 'r', alive=lambda: True)
    G.write(G.key('room', 'r'), {'generation': 'new', 'owner': {'pid': 1, 'created': 0}, 'renewed': time.time()})
    G.renew_once()
    assert G.key('room', 'r') not in G._held
    assert G.read(G.key('room', 'r'))['generation'] == 'new'


def test_pins_from_before_leases_count_for_a_call_length_only(registry):
    name = G.key('call', 'legacy')
    G.write(name, {'generation': 'old', 'owner': G.identity()})
    assert G.current(G.read(name), name)
    stamp = time.time() - G.OLD_PIN_LIMIT - 10
    os.utime(G.ROOT / (name + '.json'), (stamp, stamp))
    assert not G.current(G.read(name), name)


def test_ended_call_frees_the_room_for_the_active_release(registry, monkeypatch):
    old, new = registry
    from app.services import voice_live as v, voice_sideband as sb
    monkeypatch.setattr(v, '_sessions', {})
    monkeypatch.setattr(sb, '_tasks', {'s1': object()})
    v.register('s1', 'u', 'room')
    assert v.going('s1') and G.target('core', 'room') == old['core']
    # OpenAI closed the call; the app never sent its close (the 12/18 call).
    sb._tasks.clear()
    v.ended('s1')
    assert G.target('core', 'room') == new['core']
    # The app's trailing requests still reach the call's process for a moment, then the pin lapses.
    assert v.going('s1')
    v._sessions['s1']['seen'] = time.monotonic() - v.AFTER_SIDEBAND - 1
    assert not v.going('s1')
    G.renew_once()
    assert G.owner('call', 's1') is None


def test_call_without_sideband_counts_while_the_app_talks(registry, monkeypatch):
    from app.services import voice_live as v, voice_sideband as sb
    monkeypatch.setattr(v, '_sessions', {})
    monkeypatch.setattr(sb, '_tasks', {})
    v.register('s2', 'u', 'room2')
    v._sessions['s2']['at'] = time.monotonic() - 20 * 60
    assert v.going('s2')
    v._sessions['s2']['at'] = time.monotonic() - v.WITHOUT_SIDEBAND - 1
    assert not v.going('s2')
    v.get_session('s2', 'u')
    assert v.going('s2')


def test_a_call_no_release_holds_goes_to_the_active_release_not_legacy(registry):
    old, new = registry
    scope = {'server': ('127.0.0.1', 8100)}
    port = gateway.destination(scope, '/api/v1/voicelog/live/backend/routing', {'session_id': 'gone', 'room_id': 'x'})
    assert port == new['sandbox']


def test_retirement_closes_feeds_of_an_idle_old_release(registry, monkeypatch):
    old, new = registry
    old['draining'] = True; G.write('release-old', old)
    monkeypatch.setattr(R, 'connections', {8201: 1})
    closed = []
    monkeypatch.setattr(R, 'feeds', {})
    R.feed(8201, lambda: closed.append(1))
    monkeypatch.setattr(R, 'quiescent', lambda release: True)
    monkeypatch.setattr(R, 'lease', lambda path: __import__('contextlib').nullcontext(True))
    R.retire_once()
    assert closed == [1] and not G.read('release-old').get('retired')
    # A request that is not a feed keeps the release.
    R.connections[8201] = 2
    closed.clear()
    R.retire_once()
    assert closed == []


def test_commit_at_reads_the_head_moves(monkeypatch):
    class P:
        def __init__(self, out): self.stdout = out; self.returncode = 0
    monkeypatch.setattr(F, 'git', lambda *a: P('ccc HEAD@{300}\nbbb HEAD@{200}\naaa HEAD@{100}\n'))
    assert F.commit_at(250) == 'bbb'
    assert F.commit_at(300) == 'ccc'
    assert F.commit_at(50) is None


def test_gateway_waits_for_work_and_calls_before_restarting(registry, monkeypatch):
    monkeypatch.setattr(R, 'connections', {9201: 1})
    monkeypatch.setattr(R, 'feeds', {})
    assert not F.quiet()
    R.feed(9201, lambda: None)
    assert F.quiet()
    G.track('call', 'live', alive=lambda: True)
    assert not F.quiet()
