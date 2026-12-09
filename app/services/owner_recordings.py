"""本人がチャットに貼った自分の録画（Loom）で話した言葉を、文字として読む。

2026-12-08 本人「Loomの言葉では送信の確認が通らず、まだ送っていません。→ならダンの作り自体が間違っています」。
本人は指示を Loom で話して渡す。録画の中の「僕にメッセージ送ってもらっていいんで」は本人の言葉なのに、
送る前の関所（send_authorization）がチャットの文字しか読まず、許可として扱えなかった。

ここは録画の言葉を聞き取って（whisper-1）、Loom の id ごとに作業場所に控える。
同じ録画は2回目から控えを読む（聞き取りは1回だけ）。
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Optional

from app.paths import DAN_WORKSPACE

logger = logging.getLogger(__name__)

LOOM_RE = re.compile(r"https?://(?:www\.)?loom\.com/(?:share|embed)/([0-9a-f]{16,})", re.IGNORECASE)
CACHE_DIR = DAN_WORKSPACE / ".owner-recordings"


def loom_ids(text: str) -> list[str]:
    seen: list[str] = []
    for m in LOOM_RE.finditer(text or ""):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def _cache(loom_id: str) -> Path:
    return CACHE_DIR / f"loom_{loom_id}.json"


def cached_text(loom_id: str) -> Optional[str]:
    p = _cache(loom_id)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("text")
    except Exception:  # noqa: BLE001
        return None


def cached_timed_lines(loom_id: str) -> list[str]:
    """Readable passages in recording time. Only use the transcription already made for this link."""
    try:
        words = json.loads(_cache(loom_id).read_text(encoding="utf-8"))["words"]
    except (OSError, ValueError, KeyError):
        return []
    lines = []
    parts: list[str] = []
    start = end = 0.0
    for left, right, word in words:
        if parts and (left - end >= 1.0 or left - start >= 15):
            lines.append(f"[{int(start) // 60}:{int(start) % 60:02}] {''.join(parts).strip()}")
            parts = []
        if not parts:
            start = left
        parts.append(word)
        end = right
    if parts:
        lines.append(f"[{int(start) // 60}:{int(start) % 60:02}] {''.join(parts).strip()}")
    return lines


def _audio(loom_id: str, out: Path) -> None:
    import requests
    r = requests.post(f"https://www.loom.com/api/campaigns/sessions/{loom_id}/transcoded-url", json={},
                      headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"}, timeout=20)
    r.raise_for_status()
    url = r.json().get("url")
    if not url:
        raise RuntimeError("Loom の動画の場所が返ってこない")
    from app.services.timeline_captions import _ffmpeg
    p = subprocess.run([_ffmpeg(), "-nostdin", "-y", "-v", "error", "-i", url, "-vn", "-ac", "1", "-ar", "16000",
                        "-c:a", "pcm_s16le", str(out)], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                       timeout=900)
    if p.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        raise RuntimeError(f"Loom の音声を取り出せない: {(p.stderr or '')[-300:]}")


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def loom_text(loom_id: str) -> str:
    """録画で話した言葉の全文。控えが無ければ聞き取って控える。失敗は例外。"""
    hit = cached_text(loom_id)
    if hit is not None:
        return hit
    with _locks_guard:
        lock = _locks.setdefault(loom_id, threading.Lock())
    with lock:  # 先に聞き取りを始めた方を待つ（同じ録画を2回聞き取らない）
        hit = cached_text(loom_id)
        if hit is not None:
            return hit
        return _transcribe(loom_id)


def warm(content: str) -> None:
    """本人が録画を貼った時に、裏で先に聞き取っておく。30分の Loom で約2分かかるので、
    送る時の関所で待たせない（会話は止めない）。"""
    ids = [i for i in loom_ids(content) if cached_text(i) is None]
    if not ids:
        return

    def run():
        for i in ids:
            try:
                loom_text(i)
            except Exception:  # noqa: BLE001
                logger.warning("owner recording warm failed: loom %s", i, exc_info=True)

    threading.Thread(target=run, name="owner-recording-warm", daemon=True).start()


def _transcribe(loom_id: str) -> str:
    from app.services.timeline_captions import transcribe_cloud_words
    with tempfile.TemporaryDirectory(prefix="loom_") as d:
        wav = Path(d) / "a.wav"
        _audio(loom_id, wav)
        words = transcribe_cloud_words(wav)
    text = "".join(w[2] for w in words)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _cache(loom_id).with_suffix(".tmp")
    tmp.write_text(json.dumps({"loom_id": loom_id, "text": text, "words": words}, ensure_ascii=False),
                   encoding="utf-8")
    tmp.replace(_cache(loom_id))
    logger.info("owner recording transcribed: loom %s (%d chars)", loom_id, len(text))
    return text
