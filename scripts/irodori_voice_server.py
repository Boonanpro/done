"""みきさん本人の声（ポルノアンチの声）で1文ずつ読み上げる、手元の小さな声のサーバー。

12/16 本人「台本は俺の声（ポルノアンチの声）でも読み上げれるようにしてほしいね」。声は 12/10 に本人が
「4の方がいい！」と選んだ④: Irodori-TTS v5-Small にみきさんの声の LoRA（voice-models/miki-data/lora1/checkpoint_final）、
本物の録音の続きとして話させ、最後にX固定ポストと同じ「声G」（声を高くして EQ・圧縮）をかける。
経緯は dan-workspace/pornanti-ai-avatar-1210/NOTES.md。

台本室（app/services/script_listen.py の VOICES の engine='irodori'）が POST /synthesize {"text": "..."} を呼び、
48kHz モノラルの wav を受け取る。モデルは起動時に1回読み込んで温めておく（最初の1文は温めないと約60秒かかる）。
読み込んだモデルはメモリを約8GB使うので、30分使われないと自分で止まり、台本室が次に声を頼んだ時に launchd が起こし直す。
Irodori の仮想環境の Python で動かす（launchd: scripts/install_irodori_voice.py）。

  <Irodori-TTS>/.venv/bin/python scripts/irodori_voice_server.py [--port 10102]
"""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WS = Path(os.environ.get('DAN_VOICE_MODELS', Path.home() / 'dan-workspace' / 'voice-models'))
IRODORI = WS / 'Irodori-TTS'
LORA = WS / 'miki-data' / 'lora1' / 'checkpoint_final'
CLIPS = WS / 'miki-data' / 'clips'
sys.path.insert(0, str(IRODORI))
# Speaker reference: 2 minutes of the owner's own (not raised) voice. The continuation: a real 9.4 s line the owner said
# (another sentence than any script line, so its words do not leak into the head of the new one; 12/10 they did when
# the continuation was the same sentence).
REF = Path(os.environ.get('DAN_VOICE_REF', Path.home() / 'dan-workspace' / 'pornanti-ai-avatar-1210' / 'voice' / 'miki_raw_120s.wav'))
CONT = CLIPS / '0023.wav'
CONT_TEXT = '生活はむしろ健康的なはずなのに見た目がタイプだったり初対面だったりする女性に対して緊張して勃起できなくなってしまいました'
STEPS = 20          # 40 is the default; 20 reads every word the same (whisper) in about 2/3 of the time
SEED = 11
# 声G (dan-work-win/pornblock_pin_20261003/voice_chain_G_1003.txt): the voice of the published ポルノアンチ videos.
PITCH = '1.2968'
CHAIN = ('highpass=f=95,equalizer=f=200:t=o:w=1.4:g=5,equalizer=f=480:t=o:w=1.2:g=-3,equalizer=f=1100:t=o:w=1.2:g=1.5,'
         'equalizer=f=1800:t=o:w=1.6:g=3,highshelf=f=6000:g=-1.5,acompressor=threshold=0.03:ratio=5:attack=4:release=120:makeup=3.2,'
         'acompressor=threshold=0.14:ratio=3.5:attack=3:release=70:makeup=1.5,volume=4.5dB,alimiter=limit=0.84:level=0')

# The loaded model takes about 8 GB of the Mac mini's memory, so the server leaves after this long unused; launchd starts
# it again when the script room asks for the voice (script_listen._wake_irodori; warming takes about a minute).
IDLE_SECONDS = int(os.environ.get('DAN_IRODORI_IDLE', 30 * 60))

_rt = None
_lock = threading.Lock()
_state = {'ready': False, 'error': None, 'since': time.time()}
_last_use = [time.time()]


def _runtime():
    global _rt
    if _rt is None:
        from irodori_tts.inference_runtime import InferenceRuntime, RuntimeKey, download_hf_checkpoint
        _rt = InferenceRuntime.from_key(RuntimeKey(checkpoint=download_hf_checkpoint('Aratako/Irodori-TTS-v5-Small'),
                                                   model_device='mps'))
    return _rt


def _raise_voice(raw: Path, out: Path):
    """The 声G chain: pitch up with rubberband (formants shifted, like the videos), then EQ and compression."""
    with tempfile.TemporaryDirectory() as t:
        m, rb = Path(t) / 'm.wav', Path(t) / 'rb.wav'
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(raw), '-ac', '1', '-ar', '48000', str(m)], check=True)
        subprocess.run(['rubberband', '-q', '-2', '-f', PITCH, str(m), str(rb)], check=True, capture_output=True)
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(rb), '-af', CHAIN, '-ar', '48000', '-ac', '1',
                        '-c:a', 'pcm_s16le', str(out)], check=True)


def synthesize(text: str) -> bytes:
    from irodori_tts.inference_runtime import SamplingRequest, save_wav
    with _lock:
        rt = _runtime()
        r = rt.synthesize(SamplingRequest(text=text, seed=SEED, num_steps=STEPS, lora_adapter=str(LORA),
                                          ref_wav=str(REF), continuation_wav=str(CONT), original_text=CONT_TEXT))
        with tempfile.TemporaryDirectory() as t:
            raw, out = Path(t) / 'raw.wav', Path(t) / 'out.wav'
            save_wav(str(raw), r.audio, r.sample_rate)
            _raise_voice(raw, out)
            _last_use[0] = time.time()
            return out.read_bytes()


def _warm():
    try:
        synthesize('こんにちは。今日はよろしくお願いします。')
        _state['ready'] = True
    except Exception as e:  # noqa: BLE001 - reported on /health
        _state['error'] = f'{type(e).__name__}: {e}'


def _leave_when_idle():
    while True:
        time.sleep(30)
        if time.time() - _last_use[0] > IDLE_SECONDS and not _lock.locked():
            os._exit(0)     # a clean exit; launchd (KeepAlive only on a crash) leaves it stopped


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, body: bytes, ctype='application/json'):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/health':
            return self._send(200, json.dumps(_state).encode())
        self._send(404, b'{}')

    def do_POST(self):
        if self.path != '/synthesize': return self._send(404, b'{}')
        try:
            n = int(self.headers.get('Content-Length') or 0)
            text = (json.loads(self.rfile.read(n) or b'{}').get('text') or '').strip()
            if not text or len(text) > 400: return self._send(400, b'{"error":"text"}')
            self._send(200, synthesize(text), 'audio/wav')
        except Exception as e:  # noqa: BLE001
            self._send(500, json.dumps({'error': f'{type(e).__name__}: {e}'}, ensure_ascii=False).encode())


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--port', type=int, default=int(os.environ.get('DAN_IRODORI_PORT', 10102)))
    a = p.parse_args()
    threading.Thread(target=_warm, name='warm', daemon=True).start()
    threading.Thread(target=_leave_when_idle, name='idle', daemon=True).start()
    ThreadingHTTPServer(('127.0.0.1', a.port), H).serve_forever()


if __name__ == '__main__':
    main()
