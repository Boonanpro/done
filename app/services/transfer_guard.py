"""Reserve a netbk transfer before dispatch, shared by all local browser executors.

Tapping a notification, a worker exit or a timeout is never proof of non-payment.
Persist only a digest of the scheduled transfer, never the account or the code.
"""
import hashlib
import os
from pathlib import Path
import re
import unicodedata
from urllib.parse import urlsplit


def is_bank(url):
    if not isinstance(url, str) or 'netbk.co.jp' not in url.lower():
        return False
    return urlsplit(url).hostname in {'netbk.co.jp', 'www.netbk.co.jp'}


def _compact(text):
    return ''.join(unicodedata.normalize('NFKC', text).split())


def reserve(text):
    content = _compact(text)
    amount = re.search(r'振込金額([0-9,]+)円', content)
    target = re.search(r'振込先口座(.+?)(?:振込・送金方法|振込指定日)', content)
    date = re.search(r'振込指定日(\d{4})年(\d{1,2})月(\d{1,2})日', content)
    if not (amount and target and date):
        raise RuntimeError('振込先・金額・指定日を照合できないため確定を止めました。')
    # Isolate the bank/branch and deposit number even when labels wrap.
    # Never fall back to a different key if part of the destination is missing.
    lines = [_compact(x) for x in text.splitlines() if x.strip()]
    try:
        name = lines[lines.index('振込先口座') + 1]
    except (ValueError, IndexError):
        name = ''
    account = target[1].removeprefix(name)
    if not name or not re.fullmatch(r'.+(?:普通|当座|貯蓄)\d{7}', account):
        raise RuntimeError('振込先口座を照合できないため確定を止めました。')
    key = (account, int(amount[1].replace(',', '')), *map(int, date.groups()))
    digest = hashlib.sha256(repr(key).encode()).hexdigest()
    root = Path(os.environ.get('DAN_TRANSFER_ROOT') or Path.home()/'.dan'/'transfer-claims')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        # O_EXCL: claims also compete across processes, not just coroutines.
        (root / digest).touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        raise RuntimeError('重複防止のため確定を止めました。同じ振込先・金額・指定日で既に確定操作があります。'
                           '振込の成否は未確認です。番号を再発行せず、振込結果照会と明細を確認してください。') from None


_CLICK = {'click_by_ref', 'locator_click', 'locator_click_nth', 'mouse_click', 'mouse_down'}
_JS = {'evaluate', 'frame_evaluate', 'locator_evaluate'}


async def before_command(page, cmd, args):
    if cmd not in _CLICK and cmd not in _JS and cmd != 'keyboard_press':
        return
    if not is_bank(getattr(page, 'url', '')):
        return
    if cmd == 'keyboard_press' and args['key'].split('+')[-1] not in ('Enter', 'Space', ' '):
        return
    if cmd in _JS:
        # The incident used dispatchEvent on an anchor in both rooms.
        js = args.get('expression', '')
        if not re.search(r'dispatchEvent|\b(?:click|submit|requestSubmit|trigger|fetch|send)\s*(?:\?\.)?\(|MouseEvent|KeyboardEvent', js):
            return
    await _check_target(page, cmd, args)


async def before_click(page, handle):
    if is_bank(getattr(page, 'url', '')):
        await _check_target(page, 'guarded_click', {}, handle)


async def _check_target(page, cmd, args, handle=None):
    text = await page.locator('body').inner_text(timeout=3000)
    if not (urlsplit(page.url).path.endswith('/DI04010305') or
            ('振込確認' in _compact(text) and '確定する' in text)):
        return
    if cmd not in _JS:
        if handle is not None:
            el = handle
        elif cmd == 'click_by_ref':
            el = page.locator('[data-dan-ref="' + args['ref'].lstrip('@') + '"]')
        elif cmd in ('locator_click', 'locator_click_nth'):
            el = page.locator(args['selector']).nth(args.get('index', 0))
        elif cmd == 'mouse_down':
            el = await page.evaluate_handle("Array.from(document.querySelectorAll(':hover')).pop()")
        elif cmd == 'keyboard_press':
            el = await page.evaluate_handle('document.activeElement')
        else:
            el = await page.evaluate_handle('([x,y]) => document.elementFromPoint(x,y)', [args['x'], args['y']])
        label = await el.evaluate("""e => {
            const btn = e?.closest('a,button,input,[role=button]') || e;
            return btn?.innerText || btn?.value || btn?.getAttribute('aria-label') || '';
        }""")
        if label and '確定する' not in _compact(label):
            return
    reserve(text)
