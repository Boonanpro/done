"""台本室の「ポルノアンチ（みきさんの声）」を作る声のサーバー（scripts/irodori_voice_server.py）を launchd で常駐させる。
何度走らせてもよい（入っていれば起こし直す）。手元の Mac mini で動き、費用はかからない。
30分使われないと自分で止まる（メモリ約8GB）。止まった後は台本室が launchctl kickstart で起こす。

  python scripts/install_irodori_voice.py           # 入れる・起こす
  python scripts/install_irodori_voice.py --remove  # 止めて登録を外す（声のモデルと学習データは消さない）

声のモデル: ~/dan-workspace/voice-models（Irodori-TTS とその .venv、miki-data/lora1）。消さない（12/16 本人「学習も続けたい」）。
"""
import json
import os
import plistlib
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

LABEL = 'com.dan.irodori-voice'
PORT = 10102
PLIST = Path.home() / 'Library/LaunchAgents' / f'{LABEL}.plist'
MODELS = Path.home() / 'dan-workspace' / 'voice-models'
PY = MODELS / 'Irodori-TTS' / '.venv' / 'bin' / 'python'
SERVER = Path(__file__).resolve().parents[0] / 'irodori_voice_server.py'
LOG = Path.home() / '.dan' / 'irodori-voice.log'


def _health():
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/health', timeout=3) as r:
            return json.load(r)
    except Exception:
        return None


def main():
    if sys.platform != 'darwin':
        raise SystemExit('Mac mini でだけ動かす')
    domain = f'gui/{os.getuid()}'
    subprocess.run(['launchctl', 'bootout', f'{domain}/{LABEL}'], capture_output=True)
    for _ in range(30):
        if subprocess.run(['launchctl', 'print', f'{domain}/{LABEL}'], capture_output=True).returncode != 0: break
        time.sleep(0.5)
    if '--remove' in sys.argv:
        PLIST.unlink(missing_ok=True); print('止めました'); return
    if not PY.exists():
        raise SystemExit(f'Irodori-TTS の仮想環境がありません: {PY}')
    # The live tree (/Users/mikihonda/done) is what follow_github keeps current; run the server from there.
    server = Path('/Users/mikihonda/done/scripts/irodori_voice_server.py')
    if not server.exists(): server = SERVER
    env = {'PATH': '/opt/homebrew/bin:/usr/bin:/bin', 'PYTORCH_ENABLE_MPS_FALLBACK': '1', 'HOME': str(Path.home())}
    value = {'Label': LABEL, 'ProgramArguments': [str(PY), str(server), '--port', str(PORT)],
             'WorkingDirectory': str(MODELS / 'Irodori-TTS'), 'RunAtLoad': True, 'KeepAlive': {'SuccessfulExit': False}, 'ThrottleInterval': 30,
             'ProcessType': 'Interactive', 'EnvironmentVariables': env,
             'StandardOutPath': str(LOG), 'StandardErrorPath': str(LOG)}
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with PLIST.open('wb') as f:
        plistlib.dump(value, f)
    subprocess.run(['launchctl', 'bootstrap', domain, str(PLIST)], check=True)
    print('起こしました。温まるまで待っています…')
    for _ in range(240):
        h = _health()
        if h and (h.get('ready') or h.get('error')):
            print(h); return
        time.sleep(1)
    print('4分たっても温まりませんでした。', LOG)


if __name__ == '__main__':
    main()
