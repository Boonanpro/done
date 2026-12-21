"""Bounded, typed decisions. No tool authority, generated strings, or retries."""
from __future__ import annotations

import asyncio
import json
import math
import os
import time

import httpx
from app.services import jev_browser_budget as budget

from app.tools.browser_metrics import record_timing

_credential_cache = {}  # Per-user, process memory only; never persisted.


def choice_answers(data, questions):
    """Reject malformed/partial distributions rather than trusting a label alone."""
    answers = data.get('answers')
    if not isinstance(answers, dict) or set(answers) != set(questions):
        raise ValueError('answer_set')
    for name, question in questions.items():
        answer = answers[name]
        kind = question.get('type', 'choice')
        if not isinstance(answer, dict) or answer.get('type') != kind:
            raise ValueError('answer_type')
        if kind == 'noul':   # one probability that the statement is true
            value = answer.get('noul')
            if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError('noul_value')
            continue
        if kind == 'score':   # a position on ordered rubric levels, with the distribution over levels
            levels = {str(i) for i in range(len(question['criteria']))}
            probs = answer.get('probabilities')
            if not isinstance(probs, dict) or set(probs) != levels or abs(sum(probs.values()) - 1) > .01:
                raise ValueError('score_distribution')
            if any(type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= 1 for v in probs.values()):
                raise ValueError('score_values')
            value = answer.get('score')
            if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= len(levels) - 1:
                raise ValueError('score_value')
            continue
        options = question['criteria']
        probs = answer.get('probabilities')
        if not isinstance(probs, dict) or set(probs) != set(options):
            raise ValueError('distribution_keys')
        if any(type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= 1 for v in probs.values()):
            raise ValueError('distribution_values')
        confidence = answer.get('confidence')
        if type(confidence) not in (float, int) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise ValueError('confidence')
        selected = answer.get('choice')
        # Probabilities come rounded to 2 decimals: with ~40 options their sum is 0.99 or 1.01, and a fixed 0.01
        # tolerance (0.99 is 0.01000000001 away in floating point) threw away 1 answer in 3 (2026-09-24: the saved-address
        # lookup said 「確認できなかった」). Allow the rounding error of this many options, then renormalise.
        total = sum(probs.values())
        if selected not in options or abs(total - 1) > min(.05, max(.01, .005 * len(options))) + 1e-9:
            raise ValueError('choice')
        if total > 0:
            answer['probabilities'] = probs = {k: v / total for k, v in probs.items()}
        if probs[selected] + 1e-6 < max(probs.values()):
            raise ValueError('choice_not_maximum')
    return answers


class Decisions:
    """One authenticated keepalive connection pool for a bounded workflow.

    The existing credential service owns secrets. Use the evaluation credential
    name first, then the older editor name; do not copy or log either value.
    """
    def __init__(self, user_id, *, timeout=1.2, max_calls=12, enabled=None, retry_transient_after=None, independent_timeouts=False):
        self.user_id = user_id
        self.timeout = timeout
        self.max_calls = max_calls
        self.calls = 0
        self._key = None
        self._client = None
        self.unavailable = False
        self.retry_transient_after = retry_transient_after
        self.independent_timeouts = independent_timeouts
        self.retry_at = None
        self.recoveries = 0
        self.enabled = budget.enabled() if enabled is None else enabled

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        if self._client:
            await self._client.aclose()
        self._key = None

    async def _credential(self):
        if self._key:
            return self._key
        if not self.user_id:
            return None
        cached = _credential_cache.get(self.user_id)
        if cached and time.monotonic() < cached[0]:
            self._key = cached[1]
            return self._key
        from app.services.credentials_service import get_credentials_service
        def read():
            async def lookup():
                service = get_credentials_service()
                for name in ('typesafe', 'typesafe_jev'):
                    value = await service.get_credential(self.user_id, name)
                    if value and value.get('credential_type') == 'api_key' and value.get('password'):
                        return value['password']
            return asyncio.run(lookup())
        self._key = await asyncio.to_thread(read)
        if len(_credential_cache) >= 128:
            _credential_cache.pop(next(iter(_credential_cache)))
        _credential_cache[self.user_id] = (time.monotonic() + (30 if self._key else 5), self._key)
        return self._key

    async def choose(self, state, questions, *, model="jev-latest"):
        if not self.enabled:
            return {'available': False, 'reason': 'disabled', 'elapsed_ms': 0}
        if self.unavailable and self.retry_at is not None and time.monotonic() >= self.retry_at:
            self.unavailable, self.retry_at = False, None
            self.recoveries += 1
        if self.unavailable or self.calls >= self.max_calls:
            return {'available': False, 'reason': 'decision_budget', 'elapsed_ms': 0}
        # A conservative byte bound, not an estimate that Japanese bytes=tokens.
        body = {'model': model, 'state': state, 'questions': questions}
        if len(json.dumps(body, ensure_ascii=False).encode('utf-8')) > 24000:
            return {'available': False, 'reason': 'state_too_large', 'elapsed_ms': 0}
        def well_formed(q):
            kind = q.get('type', 'choice')
            if kind == 'choice': return isinstance(q.get('criteria'), dict) and 2 <= len(q['criteria']) <= 255
            if kind == 'score': return isinstance(q.get('criteria'), list) and 2 <= len(q['criteria']) <= 10
            if kind == 'noul': return bool(q.get('instructions'))
            return False
        if not questions or not all(well_formed(q) for q in questions.values()):
            return {'available': False, 'reason': 'invalid_questions', 'elapsed_ms': 0}
        started = time.perf_counter()
        async def request():
            key = await self._credential()
            if not key:
                return {'available': False, 'reason': 'not_configured'}
            if not await asyncio.to_thread(budget.reserve,body,self.user_id):
                return {'available':False,'reason':'approved_budget_unavailable'}
            if self._client is None:
                self._client = httpx.AsyncClient(timeout=self.timeout)
            self.calls += 1
            response = await self._client.post('https://api.typesafe.ai/v1/systemone',
                headers={'Authorization': 'Bearer ' + key}, json=body)
            if response.status_code in (401,403):
                _credential_cache.pop(self.user_id, None)
            response.raise_for_status()
            data = response.json()
            answers = choice_answers(data, questions)
            return {'available': True, 'answers': answers, 'model': data.get('model'), 'usage': data.get('usage', {})}
        transient = timed_out = False
        try:
            result = await asyncio.wait_for(request(), timeout=self.timeout)
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError, KeyError, TypeError) as exc:
            # Error bodies can echo inputs. Only the category leaves this layer.
            result = {'available': False, 'reason': 'unavailable'}
            timed_out = isinstance(exc, (asyncio.TimeoutError, httpx.TimeoutException))
            transient = isinstance(exc, (asyncio.TimeoutError, httpx.TransportError)) or (
                isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500)
        # A timeout on one utterance cannot veto a different utterance. Never repeat the
        # failed request. Authentication, budget and transport errors keep their guards.
        if not result['available'] and not (timed_out and self.independent_timeouts):
            self.unavailable = True
            # Opt-in for a long call: the next utterance may probe once after a cooldown.
            # Never retry the same request, authentication, budget denial, or indefinitely.
            if transient and self.retry_transient_after is not None and self.recoveries < 2:
                self.retry_at = time.monotonic() + self.retry_transient_after
        result['elapsed_ms'] = round((time.perf_counter()-started)*1000, 2)
        record_timing('decision', 'jev', result['elapsed_ms'], 'ok' if result['available'] else result['reason'])
        return result
