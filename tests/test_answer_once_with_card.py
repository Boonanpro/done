"""カードと一緒に答えを届けたら、最後の返事で同じ答えを書かせない（2026-12-25 同じ返事が1日に3回、2通ずつ届いた）。"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agent.reply_text import already_answered
from app.services import confirm_cards, draft_thread


@pytest.mark.parametrize('revised', [None, 'replaced', 'pending_update'])
def test_the_draft_card_says_the_answer_already_arrived(monkeypatch, revised):
    from app.agent.v2 import tools
    from app.services import outbound_message_service as out
    svc = MagicMock()
    svc.create_draft.return_value = {'id': 'p', '_revised': revised, 'action_data': {'channel': 'line'}}
    monkeypatch.setattr(out, 'OutboundMessageService', lambda: svc)
    monkeypatch.setattr(draft_thread, 'stop_reason', AsyncMock(return_value=('', None)))
    monkeypatch.delenv('DAN_COMMAND_JOB_ID', raising=False)
    ask = {'action': 'propose', 'channel': 'line', 'to': 'k', 'body': 'x'}
    told = asyncio.run(tools._execute_compose_message({**ask, 'owner_reply': '勘違いでした。'}, 'r', 'u'))
    assert told['success'] and 'もう本人のチャットに届いた' in told['message']
    quiet = asyncio.run(tools._execute_compose_message({**ask, 'owner_reply': ''}, 'r', 'u'))
    assert quiet['success'] and 'もう本人のチャットに届いた' not in quiet['message']


def test_the_confirm_card_says_it_too(monkeypatch):
    monkeypatch.setenv('DAN_USER_ID', 'u')
    monkeypatch.setenv('DAN_SESSION_ID', 'r')
    monkeypatch.setattr('app.services.supabase_client.get_supabase_client', MagicMock())
    monkeypatch.setattr('app.services.room_log.append', MagicMock())
    card = {'title': '時間を予約', 'items': [{'label': '日時', 'value': '10時'}], 'confirm_label': '予約する'}
    assert 'もう本人のチャットに届いた' in asyncio.run(confirm_cards.tool({**card, 'owner_reply': '空いています。'}))['output']
    assert '最終回答で伝える' in asyncio.run(confirm_cards.tool({**card, 'owner_reply': ''}))['output']


def test_no_answer_no_note_and_the_last_reply_still_notifies():
    assert already_answered(' ') == ''
    assert '1文だけ' in already_answered('答え') and 'WATCH_NO_CHANGE' not in already_answered('答え')
