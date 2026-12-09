"""Exercise both browser editors with generated Japanese and a practice draft.
Run against a local worktree whose sandbox has DAN_OWNER_USER_ID set to place_shot.TEST_USER['id'].
"""
import argparse
import base64
import json
from pathlib import Path
import subprocess
import tempfile
import time

from playwright.sync_api import expect, sync_playwright

from voice_goal_call import INIT
from place_shot import token


def speak(page, words, folder):
    audio = folder / 'voice.aiff'
    subprocess.run(['say', '-v', 'Kyoko', '-o', str(audio), words], check=True)
    pcm = subprocess.check_output(['ffmpeg', '-loglevel', 'error', '-i', str(audio), '-ac', '1',
                                   '-ar', '24000', '-f', 's16le', '-'])
    page.evaluate('(pcm) => window.__say(pcm, 24000)', base64.b64encode(pcm).decode())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base', default='http://localhost:3128')
    parser.add_argument('--provider', choices=['live', 'gemini', 'both'], default='both')
    args = parser.parse_args()
    out = Path('.data/draft-voice-compare')
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p, tempfile.TemporaryDirectory() as temporary:
        browser = p.chromium.launch(args=['--mute-audio', '--autoplay-policy=no-user-gesture-required'])
        page = browser.new_page(viewport={'width': 390, 'height': 844})
        page.add_init_script(INIT.replace('const row = {t:', 'const row = {inner:m.event?.type, tool:m.event?.item?.name, err:m.error?.code, t:'))
        page.add_init_script('localStorage.setItem("done-token",' + json.dumps(token()) + ')')
        page.goto(args.base + '/voice-draft')
        for provider, name in [('live', 'Live 1.1'), ('gemini', 'Gemini 4 Live')]:
            if args.provider not in ('both', provider):
                continue
            section = page.locator('section').filter(has=page.get_by_role('heading', name=name, exact=True))
            field = section.get_by_role('textbox')
            original = field.input_value()
            assert '木曜日の午後' in original
            untouched = page.locator('section').filter(has_not=page.get_by_role('heading', name=name, exact=True)).get_by_role('textbox')
            other = untouched.input_value()
            section.get_by_role('button', name=name + ' で話す').click()
            try:
                expect(section.get_by_role('status')).to_have_text('話してください', timeout=45000)
                expected = original
                for old, new in [('木曜日の午後', '金曜日の午前'), ('ご都合をお聞かせください。', 'お返事お待ちしています。')]:
                    # Ask the second question only after the changed draft is actually visible.
                    words = f'本文の「{old.rstrip("。")}」を「{new.rstrip("。")}」に書き換えてください。'
                    speak(page, words, Path(temporary))
                    started = time.monotonic()
                    expected = expected.replace(old, new)
                    expect(field).to_have_value(expected, timeout=30000)
                    assert untouched.input_value() == other
                    print(name, old, '→', new, round(time.monotonic() - started, 1), '秒', flush=True)
                page.screenshot(path=str(out / f'{provider}.png'), full_page=True)
            except Exception:
                print('表示:', section.get_by_role('status').inner_text(), flush=True)
                print('受信:', page.evaluate('window.__ev.filter(e => e.delta).map(e => e.delta).join("").slice(-700)'), flush=True)
                raise
            finally:
                stop = section.get_by_role('button', name='音声を終了', exact=True)
                if stop.count():
                    stop.click()
        browser.close()


if __name__ == '__main__':
    main()
