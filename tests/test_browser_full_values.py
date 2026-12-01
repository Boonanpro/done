"""What the model copies from the page must reach it whole, and a cut must say so.

2026-12-01: the element list and 「入力済み」 cut every field value at 50 characters with
no mark. A LINE admin invitation URL (66 characters) reached the model as the first 50,
its token 14 of 30 characters, and that broken URL was sent to a client three times.
"""
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from playwright.async_api import async_playwright

from app.agent.v2.tools import _execute_browser_tool
from tests.test_browser_plan import PageAdapter

INVITE = 'https://manager.line.biz/invitation/aV7FhNMftMN2VOZvMdnqlT38YyCiif'
LONG_TOKEN = 'https://example.test/' + 'x' * 5000
PROSE = '長い説明の文です。' * 40

PAGE = f'''<meta charset="utf-8"><title>メンバーを招待</title>
<main><h1>メンバーを招待</h1>
<input aria-label="招待URL" readonly value="{INVITE}">
<input aria-label="長いトークン" value="{LONG_TOKEN}">
<textarea aria-label="メモ">{PROSE}</textarea>
<a href="{INVITE}">{INVITE}</a>
<p>{PROSE}<button>{PROSE}</button></p>
</main>'''


@pytest_asyncio.fixture
async def site(monkeypatch, tmp_path):
    monkeypatch.setenv('DAN_BROWSER_TIMING_LOG', str(tmp_path / 'timing.jsonl'))
    monkeypatch.setenv('DAN_BROWSER_RECIPES_DIR', str(tmp_path / 'recipes'))
    monkeypatch.delenv('DAN_COMMAND_JOB_ID', raising=False)
    monkeypatch.setattr('app.tools.browser._browser_room_id', lambda: '')
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page()
        await page.route('https://invite.example.test/**', lambda route: route.fulfill(
            content_type='text/html; charset=utf-8', body=PAGE))
        monkeypatch.setattr('app.tools.browser.get_executor_page', AsyncMock(return_value=PageAdapter(page)))
        try:
            yield page
        finally:
            await browser.close()


def text_of(result):
    return '\n'.join(b['text'] for b in result['content'] if b['type'] == 'text')


def element_lines(text):
    return text.split('要素一覧:')[1].split('\n---')[0].splitlines()


@pytest.mark.asyncio
async def test_invitation_url_in_a_field_reaches_the_model_whole(site):
    text = text_of(await _execute_browser_tool('open', {'url': 'https://invite.example.test/', 'observation': 'dom'}))
    field = [ln for ln in element_lines(text) if '[input' in ln and 'invitation' in ln]
    assert field and field[0].rstrip().endswith(INVITE), field
    filled = [ln for ln in text.splitlines() if '入力済み:' in ln][0]
    assert f'招待URL={INVITE}' in filled
    # the link text, a URL, also stays whole
    assert any('[a' in ln and ln.rstrip().endswith(INVITE) for ln in element_lines(text))


@pytest.mark.asyncio
async def test_anything_cut_says_its_full_length(site):
    text = text_of(await _execute_browser_tool('open', {'url': 'https://invite.example.test/', 'observation': 'dom'}))
    lines = element_lines(text)
    token = [ln for ln in lines if 'example.test/xxx' in ln][0]
    assert f'…（全{len(LONG_TOKEN)}字）' in token and len(token) < 500
    memo = [ln for ln in lines if '[textarea' in ln][0]
    assert f'…（全{len(PROSE)}字）' in memo
    button = [ln for ln in lines if '[button' in ln][0]
    assert f'…（全{len(PROSE)}字）' in button and len(button) < 200
    filled = [ln for ln in text.splitlines() if '入力済み:' in ln][0]
    assert f'メモ={PROSE[:300]}…（全{len(PROSE)}字）' in filled


@pytest.mark.asyncio
async def test_find_keeps_urls_and_marks_cut_text(site):
    await _execute_browser_tool('open', {'url': 'https://invite.example.test/', 'observation': 'dom'})
    found = text_of(await _execute_browser_tool('find', {'query': 'invitation'}))
    assert INVITE in found
    long = text_of(await _execute_browser_tool('find', {'query': '長い説明'}))
    assert f'…（全{len(PROSE)}字）' in long
