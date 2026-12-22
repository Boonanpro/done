"""No real subscriptions, calls, user profiles, bank pages, or network requests."""
import asyncio

import pytest

from app.tools.browser import _execute_page_command


@pytest.mark.asyncio
async def test_duplicate_before_approval_number(tmp_path, monkeypatch):
    """Two isolated rooms click the same fake confirmation; count the actual DOM events."""
    from playwright.async_api import async_playwright
    monkeypatch.setenv('DAN_TRANSFER_ROOT', str(tmp_path))
    monkeypatch.delenv('DAN_SESSION_ID', raising=False)
    monkeypatch.delenv('DAN_COMMAND_JOB_ID', raising=False)
    monkeypatch.delenv('DAN_TOOL_HOST', raising=False)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=['--mute-audio'])
        pages = []
        for amount in ('14,520', '１４５２０', '23,000'):
            context = await browser.new_context(offline=True)
            page = await context.new_page()
            # A local file-free document. Only the guard sees the simulated origin.
            await page.set_content(f"""<h1>振込 確認</h1><div>振込金額</div><div>{amount}円</div>
            <div>振込先口座</div><div>カ）テスト</div><div>見本銀行架空支店</div><div>普通　0123456</div>
            <div>振込・送金方法</div><div>振込</div><div>振込指定日</div><div>2026年12月22日</div>
            <button data-dan-ref="e1" onclick="window.issued++">確定する</button>
            <script>window.issued=0</script>""")
            pages.append(page)
        from app.services import transfer_guard
        monkeypatch.setattr(transfer_guard, 'is_bank', lambda url: url == 'about:blank')

        async def perform(page, cmd, **kwargs):
            state = dict(current=page, all_pages=[page], unchecked=[], openers={}, notice=None)
            return await _execute_page_command(state, page.context, cmd, kwargs)

        click = "document.querySelector('button').dispatchEvent(new MouseEvent('click',{bubbles:true}))"
        results = await asyncio.gather(*(perform(p, 'evaluate', expression=click) for p in pages[:2]),
                                       return_exceptions=True)
        issued = [await p.evaluate('window.issued') for p in pages]
        assert sum(issued) == 1, results
        assert sum('重複' in str(r) for r in results) == 1
        for page in pages[:2]:
            assert '振込金額' in (await perform(page, 'evaluate', expression='document.body.innerText'))['result']
            with pytest.raises(RuntimeError, match='重複'):
                await perform(page, 'click_by_ref', ref='@e1')
        assert (await perform(pages[2], 'guarded_click', ref='@e1'))['success']
        with pytest.raises(RuntimeError, match='重複'):
            await perform(pages[2], 'guarded_click', ref='@e1')
        box = await pages[2].locator('button').bounding_box()
        with pytest.raises(RuntimeError, match='重複'):
            await perform(pages[2], 'mouse_click', x=box['x']+6, y=box['y']+6)
        with pytest.raises(RuntimeError, match='重複'):
            await perform(pages[2], 'keyboard_press', key='Enter')
        assert [await p.evaluate('window.issued') for p in pages] == issued[:2] + [1]
        await browser.close()


def test_same_recipient_date_amount_reserved_once_across_processes(tmp_path, monkeypatch):
    from concurrent.futures import ProcessPoolExecutor
    import multiprocessing
    from app.services.transfer_guard import reserve, is_bank
    assert is_bank('https://www.netbk.co.jp/contents/pages/wpl040101/i040101CT/DI04010305?CallerScreen=2')
    assert not is_bank('https://netbk.co.jp.example.org/')
    monkeypatch.setenv('DAN_TRANSFER_ROOT', str(tmp_path))
    body = '振込金額\n92,000円\n振込先口座\nテスト\n見本銀行架空支店\n普通 1234567\n振込指定日\n2026年12月23日'
    with ProcessPoolExecutor(2, mp_context=multiprocessing.get_context('spawn')) as pool:
        jobs = [pool.submit(reserve, t) for t in (body, body.replace('テスト', 'テスト 様').replace(',', ''))]
        errors = [job.exception() for job in jobs]
        assert errors.count(None) == 1 and sum('重複' in str(e) for e in errors) == 1
    reserve(body.replace('1234567', '7654321'))
    reserve(body.replace('23日', '24日'))
    with pytest.raises(RuntimeError, match='照合'):
        reserve(body.replace('1234567', '不明'))
    assert all(f.stat().st_size == 0 and '1234567' not in f.name for f in tmp_path.iterdir())
