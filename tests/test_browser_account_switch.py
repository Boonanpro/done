"""Regression tests for logins learned while changing the active account."""
import pytest

from app.agent.v2.tools import _execute_browser_tool
from app.services import browser_recipes as recipes
from tests.test_browser_replay import ORIGIN, bank, ref, saved


@pytest.mark.asyncio
async def test_logout_then_manual_login_only_records_the_login_form(bank):
    page, _, directory = bank
    await _execute_browser_tool('open_target', {'url': ORIGIN+'/account'})
    await page.locator('button').evaluate("""el => {
        el.innerText = 'ユーザーからログアウト';
        el.onclick = () => { location.href = '/login'; };
    }""")
    await _execute_browser_tool('click', {'ref': await ref(page, 'button')})
    await _execute_browser_tool('fill_credential', {'ref': await ref(page, '#pw'), 'url': ORIGIN+'/login'})
    await _execute_browser_tool('click', {'ref': await ref(page, '#go')})
    recipe, = saved(directory)
    assert recipe['landing'] == 'bank.example.test/login'
    assert [s['action'] for s in recipe['steps']] == ['fill_credential', 'click']
    assert page.url == ORIGIN+'/account'

    # With a known login, an intentional logout must still leave the choice of identity to the caller.
    await page.locator('button').evaluate("el => { el.onclick = () => { location.href = '/login'; }; }")
    result = await _execute_browser_tool('click', {'ref': await ref(page, 'button')})
    assert 'replay' not in result and page.url == ORIGIN+'/login'


@pytest.mark.asyncio
async def test_legacy_recipe_cannot_click_on_a_signed_in_page(bank):
    page, _, directory = bank
    from tests.test_browser_replay import manual_login
    await manual_login(page)
    recipe, = saved(directory)
    button = recipe['steps'][-1]
    button['targets']['ref'].update(name='入出金明細', role='link', tag='A', type='')
    recipe.update(landing='bank.example.test/account', steps=[button])
    button['pre'] = recipe['landing']
    recipes._write(directory/'bank.example.test.json', [recipe])
    result = await _execute_browser_tool('open_target', {'url': ORIGIN+'/account'})
    assert page.url == ORIGIN+'/account'
    assert 'replay' not in result


@pytest.mark.asyncio
async def test_legacy_account_switch_step_blocks_the_whole_recipe_on_login_form(bank):
    page, _, directory = bank
    from tests.test_browser_replay import manual_login
    await manual_login(page)
    recipe, = saved(directory)
    recipe['steps'][-1]['targets']['ref']['name'] = 'Switch account'
    recipes._write(directory/'bank.example.test.json', [recipe])
    result = await _execute_browser_tool('open_target', {'url': ORIGIN+'/login'})
    assert 'replay' not in result
    assert await page.input_value('#pw') == ''


def test_password_change_form_is_not_a_login_screen():
    screen = {'url': ORIGIN+'/settings?next=/login', 'password': True, 'elements': [
        {'role': 'textbox', 'name': 'Current password', 'type': 'password', 'disabled': False},
        {'role': 'button', 'name': 'Save password', 'disabled': False},
    ]}
    assert not recipes.login_screen(screen)
