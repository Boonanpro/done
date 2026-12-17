"""A broken line to a call that goes on is attached again (voice_sideband._run.reattach, 12/17 21:10 test call)."""
import asyncio
import json

import websockets
from websockets.frames import Close

from app.services import voice_sideband as vs


class Line:
    def __init__(self, events, then):
        self.events, self.then, self.sent, self.closed = list(events), then, [], False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True

    async def recv(self):
        await asyncio.sleep(0)
        if self.events:
            return json.dumps(self.events.pop(0))
        if self.then == 'broken':
            self.then = 'dead'
            raise websockets.ConnectionClosedError(None, None)
        if self.then == 'dead':
            raise websockets.ConnectionClosedError(None, None)
        return json.dumps({'type': 'session.closed'})

    async def send(self, text):
        if self.then == 'dead':
            raise websockets.ConnectionClosedError(None, None)
        self.sent.append(json.loads(text))


def run(monkeypatch, lines, connection=None):
    made, notes = [], []
    def connect(*a, **k):
        line = lines.pop(0)
        made.append(line)
        if isinstance(line, Exception):
            raise line
        return line
    monkeypatch.setattr(websockets, 'connect', connect)
    monkeypatch.setattr(vs, 'REATTACH_PAUSES', (0, 0, 0))
    monkeypatch.setattr(vs, 'note', lambda session, room, phase, **f: notes.append((phase, f)))
    async def no_log(*a, **k): pass
    monkeypatch.setattr(vs, 'call_log', no_log)
    asyncio.run(vs._run('live_test', 'u', '', 'k', False, connection=connection))
    return made, [n[0] for n in notes]


def test_a_broken_line_is_attached_again_and_the_call_goes_on(monkeypatch):
    first = Line([{'type': 'session.started'}], 'broken')
    second = Line([{'type': 'session.input_transcript.delta', 'delta': 'うん'}], 'closed')
    made, phases = run(monkeypatch, [first, second])
    assert made == [first, second]
    assert 'sideband_reattached' in phases and 'sideband_failed' not in phases
    assert phases[-1] == 'sideband_closed'


def test_it_tries_three_times_then_gives_up(monkeypatch):
    first = Line([], 'broken')
    made, phases = run(monkeypatch, [first, OSError('x'), OSError('x'), OSError('x')])
    assert phases.count('sideband_reattach_failed') == 3
    assert 'sideband_failed' in phases


def test_a_call_that_ended_on_its_own_is_not_attached_again(monkeypatch):
    class Ended(Line):
        async def recv(self):
            raise websockets.ConnectionClosedOK(Close(1000, ''), Close(1000, ''))
    made, phases = run(monkeypatch, [Ended([], 'closed')])
    assert len(made) == 1 and 'sideband_reattached' not in phases

