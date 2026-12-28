from __future__ import annotations

import json
import math
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import asyncio
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

from fastapi import APIRouter, BackgroundTasks, Body, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.api.chat_artifact_routes import get_current_user
from app.paths import local_file, real_dir
from app.services.auth_service import TokenData


router = APIRouter(prefix="/production-assets", tags=["production-assets"])

PROJECT_ROOT = Path(__file__).resolve().parents[2]
# 世代の写しの中では uploads はつなぎ。解いた本物の住所で台帳に書く（app/paths.py shared_file）
UPLOADS_DIR = real_dir(PROJECT_ROOT / "uploads")
ASSET_ROOT = UPLOADS_DIR / "production-assets"
ASSET_ROOT.mkdir(parents=True, exist_ok=True)

VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
AUDIO_SUFFIXES = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}


class ProductionAsset(BaseModel):
    id: str
    room_id: str
    kind: Literal["video", "image", "audio", "file"]
    # "agent_workspace"/"ready" are written by timeline_mcp_server (ダン指示エージェント)
    # — the response model must accept every value that exists in assets.json on disk,
    # or listing the room 500s and the native editor shows an empty library.
    source_type: Literal["local_path", "nas_path", "cloud_url", "upload", "generated", "agent_workspace"]
    original_uri: str
    local_path: str | None = None
    proxy_path: str | None = None
    proxy_url: str | None = None
    # 長い録画だけの、画面で見るための小さい写し（書き出しには使わない）。_make_view_copy 参照。
    view_path: str | None = None
    view_url: str | None = None
    # 透明な映像（元の動画に透明度がある）。見るための写しは「上に色・下に透明度」(stacked)
    has_alpha: bool | None = None
    view_alpha: str | None = None
    thumbnail_path: str | None = None
    thumbnail_url: str | None = None
    filename: str | None = None
    status: Literal["registered", "processing", "proxy_pending", "proxy_ready", "failed", "missing", "ready"] = "registered"
    metadata: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    created_at: str
    updated_at: str


class RegisterAssetRequest(BaseModel):
    room_id: str
    uri: str
    source_type: Literal["local_path", "nas_path", "cloud_url", "upload", "generated"] = "local_path"
    make_proxy: bool = True


class ProductionContent(BaseModel):
    id: str
    room_id: str
    title: str
    format: str = "9:16"
    status: Literal["draft", "running", "ready", "failed"] = "draft"
    asset_ids: list[str] = Field(default_factory=list)
    timeline: dict[str, Any] = Field(default_factory=dict)
    outputs: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str
    updated_at: str
    # サムネは動画とひと組（2026-11-21 本人「サムネだけというのは基本的にないし、動画だけというのも基本的に存在しない」）。
    # サムネの作品は video_id にその動画の作品を持ち、一覧には出ず動画のエディターの「サムネ」から開く。
    # archived は前に増えてしまった控えのサムネ（消さずに隠す）。script_doc は動画の台本（Google ドキュメントの ID）。
    video_id: str | None = None
    archived: bool = False
    script_doc: str | None = None


class CreateContentRequest(BaseModel):
    room_id: str
    title: str = "Untitled content"
    format: str = "9:16"
    asset_ids: list[str] = Field(default_factory=list)
    timeline: dict[str, Any] = Field(default_factory=dict)


class SaveContentRequest(BaseModel):
    title: str | None = None
    timeline: dict[str, Any] | None = None
    # エディターが直し始めた版（渡したタイムラインの _rev）。今の版と違えばクリップごとに重ねる
    base_rev: str | None = None
    asset_ids: list[str] | None = None
    status: Literal["draft", "running", "ready", "failed"] | None = None


class ProductionJob(BaseModel):
    id: str
    room_id: str
    content_id: str
    kind: str = "dan_execute"
    status: Literal["queued", "running", "done", "failed"] = "queued"
    instruction: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    created_at: str
    updated_at: str


class CreateJobRequest(BaseModel):
    room_id: str
    content_id: str
    instruction: dict[str, Any] = Field(default_factory=dict)


def _ffmpeg() -> str:
    candidates = [
        shutil.which("ffmpeg"),
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        r"C:\Users\Owner\ffmpeg\bin\ffmpeg.exe",
        r"C:\ffmpeg\bin\ffmpeg.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    raise RuntimeError("ffmpeg not found")


_FFMPEG_MAJOR: dict[str, int] = {}


def _ffmpeg_major(exe: str) -> int:
    if exe not in _FFMPEG_MAJOR:
        major = 0
        try:
            out = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=20).stdout
            m = re.match(r"ffmpeg version n?(\d+)", out.strip())
            major = int(m.group(1)) if m else 0
        except (OSError, subprocess.SubprocessError, ValueError):
            major = 0
        _FFMPEG_MAJOR[exe] = major
    return _FFMPEG_MAJOR[exe]


def _filter_script_args(exe: str, path: Path) -> list[str]:
    """Filtergraph read from a file. FFmpeg 7 added `-/filter_complex <file>` and 8 removed
    `-filter_complex_script`; older builds (and unknown versions) keep the old spelling."""
    if _ffmpeg_major(exe) >= 7:
        _cap_graph_threads(path)
        return ["-/filter_complex", str(path)]
    return ["-filter_complex_script", str(path)]


_GRAPH_SWS_THREADS = "sws_flags=bicubic:threads=1;"


def _cap_graph_threads(path: Path) -> None:
    """One graph holds hundreds of movie sources and format conversions. With FFmpeg's automatic
    thread counts each decoder and each converter starts a pool sized to the CPU, and a long
    window (2026-11-18, スヤさん1本目 21:39〜26:19: 264 sources) passed the 8192 threads a
    macOS process may own: converters then failed to start ("Failed initializing scaling graph
    (Resource temporarily unavailable)") and their frames were silently dropped, so the export
    came out 28 s short with the picture running ahead of the sound. One thread per converter
    made that window about 1.5x slower to render (windows still run in parallel)."""
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return
    if text.lstrip().startswith("sws_flags="):
        return
    path.write_text(_GRAPH_SWS_THREADS + text, encoding="utf-8")


def _ffprobe() -> str:
    candidates = [
        shutil.which("ffprobe"),
        "/opt/homebrew/bin/ffprobe",
        "/usr/local/bin/ffprobe",
        r"C:\Users\Owner\ffmpeg\bin\ffprobe.exe",
        r"C:\ffmpeg\bin\ffprobe.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    raise RuntimeError("ffprobe not found")


def _room_dir(room_id: str) -> Path:
    safe = "".join(ch for ch in room_id if ch.isalnum() or ch in "-_")[:80]
    if not safe:
        raise HTTPException(status_code=400, detail="Invalid room_id")
    path = ASSET_ROOT / safe
    path.mkdir(parents=True, exist_ok=True)
    return path


def _index_path(room_id: str) -> Path:
    return _room_dir(room_id) / "assets.json"


def _contents_path(room_id: str) -> Path:
    return _room_dir(room_id) / "contents.json"


def _jobs_path(room_id: str) -> Path:
    return _room_dir(room_id) / "jobs.json"


def _read_assets(room_id: str) -> list[dict[str, Any]]:
    path = _index_path(room_id)
    if not path.exists():
        return []
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    # Windows の頃の行は D:\done\… のまま。Mac ではここで今の場所に読み替える（書き戻す時も新しい形になる）。
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict):
            for key in ("local_path", "proxy_path", "view_path", "thumbnail_path", "original_uri"):
                if isinstance(row.get(key), str):
                    row[key] = local_file(row[key])
    return rows


def _write_assets(room_id: str, assets: list[dict[str, Any]]) -> None:
    # Replace the file whole: a reader that caught it half-written got [] and could save that back.
    path = _index_path(room_id)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(assets, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _merge_asset_meta(room_id: str, stale_rows: list[dict[str, Any]], ids: set[str], keys: tuple[str, ...]) -> None:
    """Save metadata keys a long job computed on a list it read minutes ago. Writing that old list back
    dropped every asset registered meanwhile (2026-11-28): read the list again and change only these keys."""
    want: dict[str, dict[str, Any]] = {}
    for r in stale_rows:
        rid = str(r.get("id") or "")
        meta = r.get("metadata") if isinstance(r.get("metadata"), dict) else {}
        if rid in ids:
            want[rid] = {k: meta[k] for k in keys if k in meta}
    if not want:
        return
    rows = _read_assets(room_id)
    for row in rows:
        upd = want.get(str(row.get("id") or ""))
        if upd:
            row["metadata"] = {**(row.get("metadata") if isinstance(row.get("metadata"), dict) else {}), **upd}
    _write_assets(room_id, rows)


def _read_json_list(path: Path) -> list[dict[str, Any]]:
    # 書いている途中の一覧を「空」と読むと、作品が無いと判断されて別の作品に付け替わる（2026-11-21 台本のサムネ1枚目が
    # 部品の作品から1枚絵の作品へ入れ替わった）。書き込みは丸ごと置き換えにし、読めなかった時は少し待って読み直す。
    for attempt in range(4):
        if not path.exists():
            return []
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            if attempt == 3:
                return []
            time.sleep(0.05 * (attempt + 1))
    return []


def _write_json_list(path: Path, items: list[dict[str, Any]]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_contents(room_id: str) -> list[dict[str, Any]]:
    contents = _read_json_list(_contents_path(room_id))
    changed = False
    for content in contents:
        timeline = content.get("timeline") if isinstance(content.get("timeline"), dict) else {}
        source_asset_ids = timeline.get("source_asset_ids") if isinstance(timeline, dict) else None
        if not content.get("asset_ids") and isinstance(source_asset_ids, list) and source_asset_ids:
            content["asset_ids"] = [str(asset_id) for asset_id in source_asset_ids]
            changed = True
    if changed:
        _write_json_list(_contents_path(room_id), contents)
    return contents


_TIMELINE_FPS_CHOICES = (23.976, 24.0, 25.0, 29.97, 30.0, 50.0, 59.94, 60.0)


def _timeline_frame_rate(value: Any) -> float:
    """Return a supported sequence rate; old projects intentionally remain 30fps."""
    try:
        requested = float(value)
    except (TypeError, ValueError):
        return 30.0
    if not 1.0 < requested <= 120.0:
        return 30.0
    nearest = min(_TIMELINE_FPS_CHOICES, key=lambda candidate: abs(candidate - requested))
    return nearest if abs(nearest - requested) <= 1.0 else 30.0


def _sequence_frame_rate(sequence: dict[str, Any] | None) -> float:
    return _timeline_frame_rate(sequence.get("frame_rate") if isinstance(sequence, dict) else None)


def _room_frame_rate(room_id: str) -> float:
    """Use the first content's persisted sequence setting while an asset proxy is made."""
    for content in _read_contents(room_id):
        timeline = content.get("timeline") if isinstance(content.get("timeline"), dict) else None
        sequence = timeline.get("sequence") if isinstance(timeline, dict) else None
        if isinstance(sequence, dict) and sequence.get("frame_rate") is not None:
            return _sequence_frame_rate(sequence)
    return 30.0


def _write_contents(room_id: str, contents: list[dict[str, Any]]) -> None:
    _write_json_list(_contents_path(room_id), contents)


def _read_jobs(room_id: str) -> list[dict[str, Any]]:
    return _read_json_list(_jobs_path(room_id))


def _write_jobs(room_id: str, jobs: list[dict[str, Any]]) -> None:
    _write_json_list(_jobs_path(room_id), jobs)


def _update_job(room_id: str, job_id: str, patch: dict[str, Any]) -> None:
    from app.services.timeline_draft import ContentsLock
    with ContentsLock(room_id):
        jobs = _read_jobs(room_id)
        now = datetime.now(timezone.utc).isoformat()
        for job in jobs:
            if job.get("id") == job_id:
                job.update(patch)
                job["updated_at"] = now
                break
        _write_jobs(room_id, jobs)
        if patch.get('status') in {'done', 'failed', 'canceled'}:
            contents = _read_contents(room_id)
            changed = False
            for content in contents:
                for work in content.get('editor_work', []):
                    if work.get('job_id') == job_id:
                        work['status'] = {'done': 'done', 'failed': 'blocked', 'canceled': 'canceled'}[patch['status']]
                        work['updated_at'] = now
                        changed = True
            if changed:
                _write_contents(room_id, contents)


def _update_content(room_id: str, content_id: str, patch: dict[str, Any]) -> None:
    from app.services.timeline_draft import ContentsLock
    with ContentsLock(room_id):
        contents = _read_contents(room_id)
        now = datetime.now(timezone.utc).isoformat()
        for content in contents:
            if content.get("id") == content_id:
                content.update(patch)
                content["updated_at"] = now
                break
        _write_contents(room_id, contents)

def _update_asset(room_id: str, asset_id: str, patch: dict[str, Any]) -> None:
    # Same lock as every registration: a view copy finishing while another asset was being added
    # must not write back the list without that asset.
    from app.services.timeline_draft import ContentsLock
    with ContentsLock(room_id):
        assets = _read_assets(room_id)
        now = datetime.now(timezone.utc).isoformat()
        for asset in assets:
            if asset.get("id") == asset_id:
                asset.update(patch)
                asset["updated_at"] = now
                break
        _write_assets(room_id, assets)


def _add_generated_video_asset(
    room_id: str,
    path: Path,
    *,
    filename: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    asset_id = str(uuid.uuid4())
    thumb = path.with_name(f"{path.stem}_thumb.jpg")
    try:
        creationflags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        subprocess.run(
            [
                _ffmpeg(),
                "-y",
                "-ss",
                "1",
                "-i",
                str(path),
                "-vframes",
                "1",
                "-vf",
                "scale=-2:360",
                str(thumb),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            check=False,
        )
    except Exception:
        pass

    asset = ProductionAsset(
        id=asset_id,
        room_id=room_id,
        kind="video",
        source_type="generated",
        original_uri=str(path),
        local_path=str(path),
        proxy_path=str(path),
        proxy_url=f"/api/v1/production-assets/media?room_id={room_id}&asset_id={asset_id}&variant=proxy",
        thumbnail_path=str(thumb) if thumb.exists() else None,
        thumbnail_url=f"/api/v1/production-assets/media?room_id={room_id}&asset_id={asset_id}&variant=thumbnail"
        if thumb.exists()
        else None,
        filename=filename,
        status="proxy_ready",
        metadata=metadata or _probe_video(path),
        created_at=now,
        updated_at=now,
    ).model_dump()
    assets = _read_assets(room_id)
    assets.append(asset)
    _write_assets(room_id, assets)
    return asset


def _remove_asset_files(asset: dict[str, Any]) -> None:
    for key in ("local_path", "proxy_path", "view_path", "thumbnail_path"):
        value = asset.get(key)
        if not value:
            continue
        try:
            path = Path(str(value)).resolve()
            if path.exists() and path.is_file() and UPLOADS_DIR.resolve() in path.parents:
                path.unlink()
            if key == "proxy_path":
                # proxy sidecar (frame PTS index) — orphaned forever if left behind
                sidecar = path.with_suffix(".pts.json")
                if sidecar.exists() and sidecar.is_file() and UPLOADS_DIR.resolve() in sidecar.parents:
                    sidecar.unlink()
        except Exception:
            pass


def _source_asset_for_job(room_id: str, asset_ids: list[Any]) -> dict[str, Any] | None:
    assets = _read_assets(room_id)
    id_set = {str(asset_id) for asset_id in asset_ids}
    for asset in assets:
        if asset.get("id") in id_set and asset.get("kind") == "video":
            return asset
    return None


def _assets_by_id(room_id: str) -> dict[str, dict[str, Any]]:
    return {str(asset.get("id")): asset for asset in _read_assets(room_id) if asset.get("id")}


def _output_size(format_value: str | None) -> tuple[int, int]:
    # Draft renders are intentionally lighter than final platform exports.
    if format_value == "16:9":
        return 1280, 720
    if format_value == "1:1":
        return 1080, 1080
    if format_value == "4:5":
        return 864, 1080
    return 720, 1280


def _clip_transform(clip: dict[str, Any]) -> tuple[float, float, float]:
    """Non-destructive source placement (scale, pan x, pan y). Default (1,0,0) = identity:
    the renderer takes the exact current cover path so unstyled output is byte-identical."""
    t = clip.get("transform") if isinstance(clip.get("transform"), dict) else None
    if not t:
        return 1.0, 0.0, 0.0
    try:
        return float(t.get("scale") or 1.0), float(t.get("x") or 0.0), float(t.get("y") or 0.0)
    except Exception:
        return 1.0, 0.0, 0.0


def _is_identity_transform(scale: float, tx: float, ty: float) -> bool:
    return abs(scale - 1.0) < 1e-4 and abs(tx) < 1e-4 and abs(ty) < 1e-4


def _clip_video_enabled(clip: dict[str, Any]) -> bool:
    return clip.get("video_enabled") is not False


_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def _asset_is_image_kind(asset: dict[str, Any]) -> bool:
    if not isinstance(asset, dict):
        return False
    if asset.get("kind") == "image":
        return True
    p = str(asset.get("local_path") or asset.get("filename") or "")
    return Path(p).suffix.lower() in _IMAGE_EXTS


def _sequence_video_clips(
    sequence: dict[str, Any] | None, *, include_video_disabled: bool = False
) -> list[dict[str, Any]]:
    if not isinstance(sequence, dict):
        return []
    clips: list[dict[str, Any]] = []
    for track in sequence.get("tracks") or []:
        if not isinstance(track, dict) or track.get("type") != "video" or track.get("hidden"):
            continue
        for clip in track.get("clips") or []:
            if isinstance(clip, dict) and (include_video_disabled or _clip_video_enabled(clip)):
                clips.append(clip)
    return sorted(clips, key=lambda item: float(item.get("timeline_start") or 0))


def _sequence_caption_clips(sequence: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Designed captions from EVERY visual lane — lanes have no roles, so a text clip
    is a caption wherever it sits (a caption-type lane is not required)."""
    if not isinstance(sequence, dict):
        return []
    clips: list[dict[str, Any]] = []
    for track in sequence.get("tracks") or []:
        if not isinstance(track, dict) or track.get("type") == "audio" or track.get("hidden"):
            continue
        for clip in track.get("clips") or []:
            if (
                isinstance(clip, dict)
                and str(clip.get("text") or "").strip()
                and not clip.get("asset_id")
                and not isinstance(clip.get("region"), dict)
            ):
                clips.append(clip)
    return sorted(clips, key=lambda item: float(item.get("timeline_start") or 0))


def _ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    sec = seconds % 60
    return f"{hours}:{minutes:02d}:{sec:05.2f}"


def _ass_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N")


def _hex_to_ass_color(hex_color: str) -> str:
    """#RRGGBB -> ASS &HAABBGGRR (alpha 00 = opaque, byte order reversed)."""
    h = str(hex_color or "").lstrip("#")
    if len(h) != 6:
        return "&H00FFFFFF"
    try:
        r, g, b = h[0:2], h[2:4], h[4:6]
        return f"&H00{b}{g}{r}".upper()
    except Exception:
        return "&H00FFFFFF"


def _char_width(ch: str) -> float:
    """Rough advance width in em: full-width CJK ~1.0, half-width ~0.5."""
    o = ord(ch)
    if (0x3000 <= o <= 0x9FFF) or (0xFF00 <= o <= 0xFFEF) or (0x3040 <= o <= 0x30FF):
        return 1.0
    return 0.5


def _wrap_caption_ass(text: str, font_px: float, max_px: float) -> str:
    """Insert ASS \\N line breaks so each line fits max_px. CJK-aware (wraps per char;
    keeps ASCII words intact). Input may already be ASS-escaped; existing \\N are treated
    as hard breaks. Returns text with \\N between lines."""
    if font_px <= 0 or max_px <= 0:
        return text
    hard_text = text.replace("\\N", "\n")  # treat existing \N as hard breaks
    out_lines: list[str] = []
    for hard in hard_text.split("\n"):
        line = ""
        line_w = 0.0
        i = 0
        while i < len(hard):
            ch = hard[i]
            # keep an ASCII word together
            if ch.isascii() and not ch.isspace():
                j = i
                word = ""
                while j < len(hard) and hard[j].isascii() and not hard[j].isspace():
                    word += hard[j]; j += 1
                ww = sum(_char_width(c) for c in word) * font_px
                if line_w + ww > max_px and line:
                    out_lines.append(line); line = word; line_w = ww
                else:
                    line += word; line_w += ww
                i = j
                continue
            cw = _char_width(ch) * font_px
            if line_w + cw > max_px and line.strip():
                out_lines.append(line); line = ch if not ch.isspace() else ""; line_w = cw if not ch.isspace() else 0.0
            else:
                line += ch; line_w += cw
            i += 1
        out_lines.append(line)
    return "\\N".join(s.rstrip() for s in out_lines)


def _caption_style_override(style: dict[str, Any] | None, base_font: int, width: int = 0, height: int = 0) -> tuple[str, int]:
    """Return (inline ASS override prefix, effective font px) for a styled caption.
    Empty override + base_font when style is None/empty (keeps unstyled output identical)."""
    if not isinstance(style, dict) or not style:
        return "", base_font
    parts: list[str] = []
    font_px = base_font
    try:
        if style.get("fontSize") is not None:
            scale = float(style["fontSize"])
            font_px = max(1, round(base_font * max(0.0, scale)))
            parts.append(f"\\fs{font_px}")
            if scale <= 0:
                parts.append("\\alpha&HFF&")
    except Exception:
        pass
    if style.get("color"):
        parts.append(f"\\c{_hex_to_ass_color(style['color'])}")
    if style.get("outlineColor"):
        parts.append(f"\\3c{_hex_to_ass_color(style['outlineColor'])}")
    try:
        if style.get("outlineWidth") is not None:
            parts.append(f"\\bord{max(0, round(4 * float(style['outlineWidth'])))}")
    except Exception:
        pass
    if style.get("outlineOpacity") is not None and font_px > 0 and "\\alpha&HFF&" not in parts:
        try:
            opacity = max(0.0, min(1.0, float(style["outlineOpacity"])))
            parts.append(f"\\3a&H{round(255 * (1 - opacity)):02X}&")
        except (TypeError, ValueError):
            pass
    if style.get("bold") is False:
        parts.append("\\b0")
    # Anchored bottom-centre (\an2); the user moves it freely with x/y (no top/center/bottom preset).
    try:
        ox = float(style.get("x") or 0)
        oy = float(style.get("y") or 0)
    except Exception:
        ox = oy = 0.0
    if (abs(ox) > 1e-4 or abs(oy) > 1e-4) and width and height:
        ox = max(-0.3, min(0.3, ox))
        # y = fraction UP from the screen bottom (positive = up); ~0.08 is the default lower spot.
        yf = max(0.0, min(0.92, oy)) if abs(oy) > 1e-4 else 0.08
        px = round(width / 2 + ox * width)
        py = round(height - yf * height)
        parts.append(f"\\an2\\pos({px},{py})")
    else:
        parts.append("\\an2")
    return ("{" + "".join(parts) + "}" if parts else ""), font_px


def _write_caption_ass(path: Path, captions: list[dict[str, Any]], width: int, height: int) -> None:
    font_size = max(28, round(height * 0.04))
    margin_v = max(54, round(height * 0.08))
    max_px = width * 0.92
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,Yu Gothic,{font_size},&H00FFFFFF,&H000000FF,&H00111111,&HAA000000,"
        f"1,0,0,0,100,100,0,0,1,4,1,2,54,54,{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for caption in captions:
        start = float(caption.get("timeline_start") or 0)
        end = max(start + 0.2, float(caption.get("timeline_end") or start + 2))
        override, font_px = _caption_style_override(caption.get("style"), font_size, width, height)
        # escape first (turns literal newlines into \N and protects braces), THEN wrap —
        # _wrap_caption_ass only inserts additional \N which must survive as-is.
        escaped = _ass_escape(str(caption.get("text") or "").strip())
        style = caption.get("style") if isinstance(caption.get("style"), dict) else {}
        try:
            caption_max_px = width * max(0.05, min(2.0, float(style.get("maxWidth", max_px / width))))
        except (TypeError, ValueError):
            caption_max_px = max_px
        wrapped = _wrap_caption_ass(escaped, font_px, caption_max_px)
        text = override + wrapped if override else wrapped
        lines.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Default,,0,0,0,,{text}")
    path.write_text("\n".join(lines), encoding="utf-8")


_ANIMATED_CAPTIONS = {"pop", "fade", "slide", "typewriter", "karaoke"}
_CAPTION_ANIM_FPS = float(os.environ.get("DAN_CAPTION_ANIM_FPS", "20"))


def _render_caption_overlays(
    captions: list[dict[str, Any]], output_width: int, output_height: int, job_dir: Path,
    fps: float = 30.0, *, batch_fonts: bool = False,
) -> list[dict[str, Any]]:
    """Render designed captions by screenshotting the Next.js /caption-frame route (same
    <CaptionLayer> as the live preview => pixel parity). A STATIC caption -> one transparent PNG;
    an ANIMATED caption -> a PNG sequence sampled over its duration. Returns a list of overlay
    specs ({kind:'static'|'anim', ...}). Raises on any failure so the caller can fall back to .ass."""
    web_base = os.environ.get("DAN_CAPTION_RENDER_BASE", "http://127.0.0.1:3000")
    items: list[dict[str, Any]] = []
    specs: list[dict[str, Any]] = []
    for i, cap in enumerate(captions):
        text = str(cap.get("text") or "").strip()
        if _is_scene_clip(cap):
            # every output frame, sampled at the frame's own time (like the HyperFrames renderer)
            start = max(0.0, float(cap.get("timeline_start") or 0))
            end = max(start + 1 / fps, float(cap.get("timeline_end") or start + 1))
            seq_dir = job_dir / f"caption_{i:03d}_seq"
            items.append({"seq_dir": str(seq_dir), "scene": cap["scene"], "clip_id": str(cap.get("id") or i),
                          "placement": ({k: cap[k] for k in ("motion_keys", "transform", "crop", "opacity") if k in cap}
                                        if cap["scene"].get("ae_title") else {}),
                          "placement_offset": float(cap.get("_placement_offset") or 0),
                          "scene_t0": float(cap.get("scene_offset") or 0), "frames": max(1, round((end - start) * fps)),
                          "fps": fps})
            specs.append({"kind": "anim", "seq_dir": seq_dir, "fps": fps, "start": start, "end": end, "frame_start": True})
            continue
        if not text:
            continue
        start = max(0.0, float(cap.get("timeline_start") or 0))
        end = max(start + 1 / fps, float(cap.get("timeline_end") or start + 2))
        style = cap.get("style") or {}
        words = cap.get("words") if isinstance(cap.get("words"), list) else []
        animated = str(style.get("animation") or "") in _ANIMATED_CAPTIONS
        if animated:
            seq_dir = job_dir / f"caption_{i:03d}_seq"
            item = {"seq_dir": str(seq_dir), "text": text, "start": start, "end": end,
                    "fps": _CAPTION_ANIM_FPS, "design": style, "words": words}
            if isinstance(cap.get("_caption_span"), list):
                # a caption cut by a window (sequence_window): animate on its own span, draw
                # only the part inside the window; the first drawing may start before the window
                item["start"], item["end"] = cap["_caption_span"]
                item["sample_start"], item["sample_end"] = cap["_caption_sample"]
                start = float(cap["_caption_at"])
            items.append(item)
            specs.append({"kind": "anim", "seq_dir": seq_dir, "fps": _CAPTION_ANIM_FPS, "start": start, "end": end})
        else:
            png = job_dir / f"caption_{i:03d}.png"
            items.append({"png": str(png), "text": text, "time": 0.0, "design": style, "words": words})
            specs.append({"kind": "static", "png": png, "start": start, "end": end})
    if not items:
        return []
    spec_path = job_dir / "captions_spec.json"
    spec_path.write_text(
        json.dumps({"outW": output_width, "outH": output_height, "web_base": web_base,
                    "items": items, "batch_fonts": batch_fonts},
                   ensure_ascii=False),
        encoding="utf-8",
    )
    script = PROJECT_ROOT / "scripts" / "render_caption_pngs.py"
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # Allow a second per sampled frame plus page setup for each caption. A short
    # export keeps its old ceiling; a dense or animated one gets time to finish.
    budget = 0.0
    for item in items:
        start = item.get("sample_start", item.get("start", 0))
        end = item.get("sample_end", item.get("end", 0))
        frames = item.get("frames") or max(1, math.ceil((end - start) * item.get("fps", 0)))
        budget += 2 + frames
    # A Chromium helper can outlive its parent with a copy of the log pipe.
    # Wait for the screenshot process itself, not for EOF on inherited fds.
    with tempfile.TemporaryFile() as report:
        result = subprocess.run(
            [sys.executable, str(script), str(spec_path)],
            stdout=report, stderr=subprocess.STDOUT, timeout=max(600, budget), creationflags=cflags,
        )
        if result.returncode != 0:
            report.seek(max(0, report.tell()-1200))
            raise RuntimeError(f"caption png render failed: {report.read().decode(errors='replace')}")
    for spec in specs:
        if spec["kind"] == "static" and not spec["png"].exists():
            raise RuntimeError(f"caption PNG missing: {spec['png']}")
        if spec["kind"] == "anim" and not any(spec["seq_dir"].glob("*.png")):
            raise RuntimeError(f"caption sequence empty: {spec['seq_dir']}")
    return specs


def _asset_source_path(asset: dict[str, Any]) -> Path:
    # a transparent video's proxy has no alpha: the export reads the original
    source_value = (asset.get("local_path") if asset.get("local_path") and _asset_has_alpha(asset) else None) \
        or asset.get("proxy_path") or asset.get("local_path")
    if not source_value:
        raise RuntimeError(f"Video asset has no local path: {asset.get('id')}")
    path = Path(source_value)
    if not path.exists() and source_value == asset.get("local_path"):
        # 高画質の写しを持たない長い録画は元から読む。NAS が閉じていたら開き直す（drop_export_proxy）
        path = _original_file(asset) or path
    path = path.resolve()
    if not path.exists():
        raise RuntimeError(f"Video file not found: {path}")
    return path


def _asset_hires_path(asset: dict[str, Any]) -> Path:
    """Prefer the ORIGINAL (full-res) source over the proxy — used for pop-out matting so the
    cutout edges stay clean (the proxy can be ~406x720; matting on it looks coarse). Falls back
    to the proxy if the original is missing."""
    for key in ("local_path", "proxy_path"):
        v = asset.get(key)
        if v and Path(v).exists():
            return Path(v).resolve()
    return _asset_source_path(asset)


def _attach_output_asset(
    room_id: str,
    content_id: str,
    job_id: str,
    output_asset: dict[str, Any],
    out_path: Path,
    *,
    kind: str,
) -> None:
    contents = _read_contents(room_id)
    for content in contents:
        if content.get("id") == content_id:
            outputs = list(content.get("outputs") or [])
            outputs.insert(
                0,
                {
                    "job_id": job_id,
                    "asset_id": output_asset["id"],
                    "path": str(out_path),
                    "url": output_asset.get("proxy_url"),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "kind": kind,
                },
            )
            content["outputs"] = outputs
            content["updated_at"] = datetime.now(timezone.utc).isoformat()
            break
    _write_contents(room_id, contents)


def _blur_annotations(instruction: dict[str, Any]) -> list[dict[str, Any]]:
    """Manual STATIC blur rectangles (ffmpeg/_blur_chain). Tracked (data.track) and KEYFRAMED
    (data.keyframes) ones are excluded here — they're followed per-frame in a post-pass instead
    (see _apply_tracked_blur)."""
    annotations = ((instruction.get("timeline") or {}).get("annotations") or [])
    return [
        annotation
        for annotation in annotations
        if annotation.get("intent") == "blur" and annotation.get("kind") == "rect"
        and isinstance(annotation.get("data"), dict)
        and not annotation["data"].get("track")
        and not (isinstance(annotation["data"].get("keyframes"), list) and annotation["data"]["keyframes"])
    ]


# clip.blend -> ffmpeg blend mode (same names the preview maps to canvas composite operations)
_BLEND_MODES = {"screen": "screen", "add": "addition", "lighten": "lighten", "multiply": "multiply",
                "overlay": "overlay", "softlight": "softlight"}


def visual_lane(track: dict[str, Any], clip: dict[str, Any], visual_index: int) -> float:
    """The lane (stacking layer) a visual clip shows on in the editor; higher = in front.
    Mirrors frontend lane-order.ts visualLane(). visual_index = the track's place among the
    non-audio tracks (hidden ones included)."""
    own = clip.get("layer")
    if isinstance(own, (int, float)) and not isinstance(own, bool) and math.isfinite(own):
        return float(own)
    ttype = track.get("type")
    if ttype == "caption" or clip.get("track") == "caption":
        return float(max(2, visual_index))
    if ttype == "effect":
        return 3.0
    if ttype == "overlay" or _is_overlay_clip(clip):
        return 1.0
    return float(visual_index)


def _is_overlay_clip(clip: dict[str, Any]) -> bool:
    return str(clip.get("composition") or "") in ("pip", "overlay")


def _sequence_z_items(
    sequence: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[tuple[str, dict[str, Any]]]]:
    """Role-free z decomposition of the timeline. Lane ARRAY order = stacking (0 =
    backmost) and the ONLY lane distinction is audio vs visual — a video, a designed
    caption or a region effect may sit on ANY visual lane and upper lanes draw in
    front (the same rule the native preview composes with).

    Returns (base_clips, z_items): base = the non-overlay asset clips of the FIRST
    visual lane that has any (the storyline spine, concat'd full-frame), z_items =
    every other visual item in draw order as ("overlay" | "fx" | "cap", clip)."""
    if not isinstance(sequence, dict):
        return [], []
    from app.services.lane_switches import drop_switched_off
    sequence = drop_switched_off(sequence)  # 本人が段の頭で非表示にした段は描かない
    visual_all = [t for t in (sequence.get("tracks") or []) if isinstance(t, dict) and t.get("type") != "audio"]
    tracks = [t for t in visual_all if not t.get("hidden")]
    # Every visual item's stacking layer = the lane the editor shows it on (higher = in front).
    # The same rule as the editor's computeClipLanes / lane-order.ts — keep the three identical.
    lane_index = {id(t): i for i, t in enumerate(visual_all)}

    def _pic_layer(track: dict[str, Any], clip: dict[str, Any]) -> float:
        return visual_lane(track, clip, lane_index.get(id(track), 0))

    base_ti: int | None = None
    base_clips: list[dict[str, Any]] = []
    for ti, track in enumerate(tracks):
        spine = [
            c for c in track.get("clips") or []
            if isinstance(c, dict) and c.get("asset_id") and not _is_overlay_clip(c)
        ]
        if spine:
            base_ti = ti
            base_clips = sorted(spine, key=lambda c: float(c.get("timeline_start") or 0))
            break
    z_items: list[tuple[str, dict[str, Any]]] = []
    pic_layers: dict[int, float] = {}
    for ti, track in enumerate(tracks):
        for clip in track.get("clips") or []:
            if not isinstance(clip, dict):
                continue
            if clip.get("asset_id"):
                if ti == base_ti and not _is_overlay_clip(clip):
                    continue  # part of the base concat
                if _clip_video_enabled(clip):
                    z_items.append(("overlay", clip))
                    pic_layers[id(clip)] = _pic_layer(track, clip)
            elif isinstance(clip.get("region"), dict):
                if clip.get("style") != "note":  # 指示クリップ: 画には出さない
                    z_items.append(("fx", clip))
                    pic_layers[id(clip)] = _pic_layer(track, clip)
            elif str(clip.get("text") or "").strip() or _is_scene_clip(clip):
                z_items.append(("cap", clip))
                pic_layers[id(clip)] = _pic_layer(track, clip)
    # ALL visual items (pictures, captions, scenes, effects) stack by the lane the editor shows
    # them on: an upper lane is always in front of a lower one (2026-11-18 本人「上の段が前、
    # 必ず守る仕組みに」). Before, only pictures were sorted and captions kept the order they were
    # added in, so a caption dragged to a lower lane could still sit in front. Ties keep array order.
    z_items.sort(key=lambda it: pic_layers.get(id(it[1]), 0.0))
    return base_clips, z_items


def _is_scene_clip(clip: dict[str, Any]) -> bool:
    """An editable scene (HTML + one GSAP timeline) placed on the timeline. It is drawn by the
    same sandboxed frame as the editor preview (/caption-frame), as a transparent layer."""
    scene = clip.get("scene")
    return isinstance(scene, dict) and isinstance(scene.get("html"), str) and bool(scene["html"].strip())


def _sequence_audio_clips(sequence: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(sequence, dict):
        return []
    from app.services.lane_switches import drop_switched_off
    sequence = drop_switched_off(sequence)  # 本人が段の頭で消音にした段は鳴らさない
    tracks = [t for t in (sequence.get("tracks") or []) if isinstance(t, dict)]
    # link_id -> the visual lane that owns the linked audio (unified A/V rule)
    link_owner: dict[str, dict[str, Any]] = {}
    for t in tracks:
        if t.get("type") == "audio":
            continue
        for cl in t.get("clips") or []:
            if isinstance(cl, dict) and cl.get("link_id") and cl["link_id"] not in link_owner:
                link_owner[cl["link_id"]] = t
    any_solo = any(t.get("solo") for t in tracks)
    clips: list[dict[str, Any]] = []
    for track in tracks:
        if track.get("type") != "audio":
            continue
        for clip in track.get("clips") or []:
            if not (isinstance(clip, dict) and clip.get("asset_id")):
                continue
            gov = link_owner.get(clip.get("link_id") or "", track)
            if gov.get("muted"):
                continue
            if any_solo and not gov.get("solo"):
                continue
            clips.append(clip)
    return sorted(clips, key=lambda c: float(c.get("timeline_start") or 0))


def _clip_speed(clip: dict[str, Any]) -> float:
    """The clip's playback speed (1.08 = the source plays 1.08x: 1 timeline second = 1.08 source
    seconds, voice pitch kept). Missing/invalid = 1. Same rule as the editor preview's clipSpeed."""
    try:
        sp = float(clip.get("speed") or 1.0)
    except Exception:
        return 1.0
    if not (sp > 0) or abs(sp - 1.0) < 1e-4:
        return 1.0
    return max(0.25, min(4.0, sp))


def _setpts0(sp: float) -> str:
    """Reset a video chain to 0 and play it at the clip's speed."""
    return "setpts=PTS-STARTPTS" if sp == 1.0 else f"setpts=(PTS-STARTPTS)/{sp:.6f}"


def _atempo(sp: float) -> str:
    """Audio filter for the clip's speed (pitch kept). '' at 1x; atempo takes 0.5..100 per stage."""
    if sp == 1.0:
        return ""
    parts, r = [], sp
    while r < 0.5:
        parts.append("atempo=0.5")
        r /= 0.5
    parts.append(f"atempo={r:.6f}")
    return "," + ",".join(parts)


def _clip_source_range(clip: dict[str, Any], metadata: dict[str, Any]) -> tuple[float, float, float, float, bool]:
    """Return (source_start, source_end, out_duration, source_duration, is_freeze).

    The clip's TIMELINE duration (timeline_end - timeline_start) is authoritative
    for how long it occupies the output: out_duration = timeline duration. Playback
    is at the clip's own `speed` (1 when absent; the slot then holds out_duration × speed
    source seconds): if the source span is longer than that it is trimmed; if shorter, the
    caller freeze-pads the last frame. source_duration is in SOURCE seconds.
    A clip with source_start >= source_end is a freeze-frame held for out_duration."""
    asset_duration = float(metadata.get("duration") or clip.get("source_duration") or 0)
    source_start = max(0.0, float(clip.get("source_start") or 0))
    source_end = float(clip.get("source_end") or 0)
    tl_start = float(clip.get("timeline_start") or 0)
    tl_end = float(clip.get("timeline_end") or 0)
    tl_dur = tl_end - tl_start if tl_end > tl_start else 0.0
    if source_end > source_start:
        if asset_duration > 0:
            source_end = min(source_end, asset_duration)
        src_dur = max(0.05, source_end - source_start)
        sp = _clip_speed(clip)
        out_dur = tl_dur if tl_dur > 0 else src_dur / sp
        if src_dur > out_dur * sp:  # source longer than slot: trim tail, keep the clip's speed
            source_end = source_start + out_dur * sp
            src_dur = out_dur * sp
        return source_start, source_end, out_dur, src_dur, False
    # freeze-frame: one frame held for the timeline duration
    return source_start, source_start + 0.04, max(0.05, tl_dur or 2.0), 0.0, True


def _blur_style_proc(style: str, w: int, h: int) -> str:
    style = (style or "").lower()
    if "mosaic" in style:
        return f"scale={max(2, w // 12)}:{max(2, h // 12)}:flags=neighbor,scale={w}:{h}:flags=neighbor"
    return "gblur=sigma=20"


def _blur_chain_masked(video_in: str, idx: int, mask_path: Path, bt: dict[str, Any],
                       clip: dict[str, Any], base_clips: list[dict[str, Any]],
                       w: int, h: int, style: str, fps: float = 30.0) -> tuple[str, str] | None:
    """Tracked blur for the EXPORT: blur the full frame, alpha it by the baked SAM mask
    video, overlay back — per base-cut segment so mask time (source-anchored) aligns with
    output time. Mirrors what ps_blur_masked does live in the editor. Returns None when
    no segment of the effect window is covered (caller falls back to the static rect)."""
    ts = float(clip.get("timeline_start") or 0)
    te = float(clip.get("timeline_end") or 0)
    bs = float(bt.get("bake_start") or 0)
    be = float(bt.get("bake_end") or 0) or float("inf")
    baid = str(bt.get("asset_id") or "")
    segs: list[tuple[float, float, float]] = []  # (out t0, out t1, mask m0)
    for bc in base_clips:
        if str(bc.get("asset_id") or "") != baid:
            continue
        bts = float(bc.get("timeline_start") or 0)
        bte = float(bc.get("timeline_end") or 0)
        bss = float(bc.get("source_start") or 0)
        bse = float(bc.get("source_end") or 0)
        if bse <= bss:  # freeze clips: static mask would be wrong more often than right
            continue
        t0, t1 = max(ts, bts), min(te, bte)
        if t1 - t0 < 0.05:
            continue
        s0 = bss + (t0 - bts)
        s1 = bss + (t1 - bts)
        # clamp to the baked window (outside it there is no mask data)
        lo, hi = max(s0, bs), min(s1, be)
        if hi - lo < 0.05:
            continue
        t0 += lo - s0
        t1 -= s1 - hi
        segs.append((round(t0, 3), round(t1, 3), round(lo - bs, 3)))
    if not segs:
        return None
    proc = _blur_style_proc(style, w, h)
    fps_filter = f"{fps:g}"
    n = len(segs)
    fsplit = "".join(f"[tf{idx}_{j}]" for j in range(n))
    parts = [f"[{video_in}]split={n + 1}[tb{idx}]{fsplit}"]
    cur = f"tb{idx}"
    for j, (t0, t1, m0) in enumerate(segs):
        d = t1 - t0
        # blurred picture for this segment (30fps so alphamerge's frame zip matches the mask)
        parts.append(
            f"[tf{idx}_{j}]fps={fps_filter},trim=start={t0:.3f}:end={t1:.3f},setpts=PTS-STARTPTS,{proc}[tfb{idx}_{j}]"
        )
        # mask frames for the same span (mask video timeline = bake window, CFR 30).
        # The mask lives in SOURCE-frame space: run it through the SAME cover-crop the
        # base video gets (plain scale=W:H stretched it and the blur landed offset).
        parts.append(
            f"{_movie_input(mask_path, max(0.0, m0 - 0.6))},fps={fps_filter},"
            f"trim=start={m0:.3f}:end={m0 + d:.3f},setpts=PTS-STARTPTS,"
            f"format=gray,scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h}[tmk{idx}_{j}]"
        )
        parts.append(
            f"[tfb{idx}_{j}][tmk{idx}_{j}]alphamerge,setpts=PTS+{t0:.3f}/TB[tov{idx}_{j}]"
        )
        nxt = f"tc{idx}_{j}"
        parts.append(
            f"[{cur}][tov{idx}_{j}]overlay=0:0:enable='gte(t\\,{t0:.3f})*lt(t\\,{t1:.3f})':eof_action=pass[{nxt}]"
        )
        cur = nxt
    return ";\n".join(parts), cur


def _region_enable(start: float, end: float) -> str:
    # These timestamps are already on the frame grid. Rounding to milliseconds
    # drops the first tick of e.g. a mask starting on frame 2 of a 30 fps video.
    return f"enable='gte(t\\,{start - 1e-7:.9f})*lt(t\\,{end - 1e-7:.9f})'"


def _blur_chain(video_in: str, idx: int, x: int, y: int, w: int, h: int, start: float, end: float, style: str) -> tuple[str, str]:
    """Return (filter_string, out_label) for a time-gated regional blur/mosaic overlay."""
    out = f"vblur{idx}"
    base, crop, blurred = f"bbase{idx}", f"bcrop{idx}", f"bblur{idx}"
    style = (style or "").lower()
    if "mosaic" in style:
        down_w = max(2, w // 12)
        down_h = max(2, h // 12)
        proc = f"crop={w}:{h}:{x}:{y},scale={down_w}:{down_h}:flags=neighbor,scale={w}:{h}:flags=neighbor"
    else:
        # gaussian is the default look (was a boxy boxblur) — soft, content-obscuring.
        proc = f"crop={w}:{h}:{x}:{y},gblur=sigma=20"
    filt = (
        f"[{video_in}]split[{base}][{crop}];"
        f"[{crop}]{proc}[{blurred}];"
        f"[{base}][{blurred}]overlay={x}:{y}:{_region_enable(start, end)}[{out}]"
    )
    return filt, out


def _focus_chain(video_in: str, idx: int | str, x: int, y: int, w: int, h: int,
                 frame_w: int, frame_h: int, start: float, end: float, style: str,
                 fps: float, strength: float | None, opacity: float | None) -> tuple[str, str]:
    """注目演出 (attention effects) — preview parity with the native compositor:
    spotlight = keep the region, dim outside; marker = highlighter wash on the
    region + subtle outside dim; zoom = punch-in toward the region's centre."""
    out = f"vfx{idx}"
    fps_s = f"{fps:g}"
    en = _region_enable(start, end)
    x0, x1, y0, y1 = x, x + w, y, y + h
    if style == "zoom":
        z = max(1.1, min(3.0, float(strength or 1.6)))
        cw = max(2, round(frame_w / z))
        ch = max(2, round(frame_h / z))
        cx = max(0, min(frame_w - cw, round((x + w / 2) * (1 - 1 / z))))
        cy = max(0, min(frame_h - ch, round((y + h / 2) * (1 - 1 / z))))
        filt = (
            f"[{video_in}]split[zb{idx}][zf{idx}];"
            f"[zf{idx}]crop={cw}:{ch}:{cx}:{cy},scale={frame_w}:{frame_h}:flags=bicubic[zz{idx}];"
            f"[zb{idx}][zz{idx}]overlay=0:0:{en}:eof_action=pass[{out}]"
        )
        return filt, out
    op = max(0.0, min(1.0, float(opacity if opacity is not None else 1.0)))
    # Every layer lives only for the effect's span (an endless color source never let the
    # pass finish, 2026-11-18): cut to [start, end), draw, then move back to `start`.
    s0 = max(0.0, float(start))
    span = max(1.0 / fps, float(end) - s0)
    cut = f"trim=start={s0:.4f}:end={s0 + span:.4f},setpts=PTS-STARTPTS"
    back = f"setpts=PTS+round({s0:.9f}/TB)"
    src = f"s={frame_w}x{frame_h}:r={fps_s}:d={span:.4f}"
    if style == "spotlight":
        dim = 1.0 - 0.55 * op
        filt = (
            f"[{video_in}]split[sb{idx}][sd{idx}];"
            f"[sd{idx}]{cut},lutyuv=y=val*{dim:.3f}[sdim{idx}];"
            f"color=c=black:{src},format=gray,"
            f"geq=lum='255*(1-between(X\\,{x0}\\,{x1})*between(Y\\,{y0}\\,{y1}))',"
            f"gblur=sigma=8[smask{idx}];"
            f"[sdim{idx}][smask{idx}]alphamerge,{back}[sov{idx}];"
            f"[sb{idx}][sov{idx}]overlay=0:0:{en}:eof_action=pass[{out}]"
        )
        return filt, out
    # marker: outside dim 0.85 + warm wash (0.30 * strength slider) inside
    wash = 0.30 * op
    filt = (
        f"[{video_in}]split[mb{idx}][md{idx}];"
        f"[md{idx}]{cut},lutyuv=y=val*0.85[mdim{idx}];"
        f"color=c=black:{src},format=gray,"
        f"geq=lum='255*(1-between(X\\,{x0}\\,{x1})*between(Y\\,{y0}\\,{y1}))',"
        f"gblur=sigma=8[mmsk{idx}];"
        f"[mdim{idx}][mmsk{idx}]alphamerge,{back}[mdov{idx}];"
        f"[mb{idx}][mdov{idx}]overlay=0:0:{en}:eof_action=pass[mb2{idx}];"
        f"color=c=0xFFEDA0:{src},format=rgb24[mwc{idx}];"
        f"color=c=black:{src},format=gray,"
        f"geq=lum='{wash * 255:.0f}*between(X\\,{x0}\\,{x1})*between(Y\\,{y0}\\,{y1})',"
        f"gblur=sigma=8[mim{idx}];"
        f"[mwc{idx}][mim{idx}]alphamerge,{back}[mwov{idx}];"
        f"[mb2{idx}][mwov{idx}]overlay=0:0:{en}:eof_action=pass[{out}]"
    )
    return filt, out


def _box_chain(video_in: str, idx: int | str, x: int, y: int, w: int, h: int,
               frame_w: int, frame_h: int, start: float, end: float, style: str,
               clip: dict[str, Any]) -> tuple[str, str]:
    """frame = 範囲の外側に色の線（太さ effect_strength、1080の高さの画素・既定4）、
    solid = 範囲を色で塗る。色は effect_color（frame 既定 #ffe14d・solid 既定 #000000）、
    不透明度 effect_opacity。画面の drawRegionEffect と同じ決まり。"""
    out = f"vbox{idx}"
    en = _region_enable(start, end)
    color = str(clip.get("effect_color") or "").strip()
    if not re.fullmatch(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", color):
        color = "#ffe14d" if style == "frame" else "#000000"
    if len(color) == 4:
        color = "#" + "".join(ch * 2 for ch in color[1:])
    try:
        op = float(clip.get("effect_opacity")) if clip.get("effect_opacity") is not None else 1.0
    except (TypeError, ValueError):
        op = 1.0
    op = max(0.0, min(1.0, op))
    col = f"0x{color[1:]}@{op:.3f}"
    if style == "solid":
        return f"[{video_in}]drawbox=x={x}:y={y}:w={w}:h={h}:color={col}:t=fill:{en}[{out}]", out
    try:
        th_raw = float(clip.get("effect_strength") or 4)
    except (TypeError, ValueError):
        th_raw = 4.0
    th = max(1, round(max(1.0, min(24.0, th_raw)) * frame_h / 1080))
    bx, by = x - th, y - th
    bw, bh = w + 2 * th, h + 2 * th
    return f"[{video_in}]drawbox=x={bx}:y={by}:w={bw}:h={bh}:color={col}:t={th}:{en}[{out}]", out


def _kf_expr(keys: list[tuple[float, float]], scale: int, maxv: int, tvar: str = "t") -> str:
    """Piecewise-linear ffmpeg expression over time variable `tvar` (t for overlay/crop,
    T for geq) from (abs_time, normalized_value) keyframes. Ends clamp to first/last key.
    Balanced if() tree (see _pl_expr) so many keys stay shallow."""
    def px(v: float) -> int:
        return max(0, min(maxv, round(v * scale)))
    if len(keys) == 1:
        return str(px(keys[0][1]))

    def seg(i: int) -> str:
        (t0, v0), (t1, v1) = keys[i], keys[i + 1]
        return f"lerp({px(v0)}\\,{px(v1)}\\,({tvar}-{t0:.3f})/{max(t1 - t0, 1e-6):.3f})"

    def tree(i: int, j: int) -> str:
        if j - i == 1:
            return seg(i)
        m = (i + j) // 2
        return f"if(lt({tvar}\\,{keys[m][0]:.3f})\\,{tree(i, m)}\\,{tree(m, j)})"

    inner = tree(0, len(keys) - 1)
    return (f"if(lt({tvar}\\,{keys[0][0]:.3f})\\,{px(keys[0][1])}\\,"
            f"if(lt({tvar}\\,{keys[-1][0]:.3f})\\,{inner}\\,{px(keys[-1][1])}))")


def _blur_chain_kf_sized(video_in: str, idx: int, kf: list[tuple[float, float, float, float, float]],
                         frame_w: int, frame_h: int, start: float, end: float, style: str,
                         fps: float = 30.0) -> tuple[str, str]:
    """Keyframed regional blur with ANIMATED SIZE: crop/overlay cannot animate w/h, so
    blur the whole frame and alpha-mask it with a per-frame geq box (edges are the
    piecewise-linear x / x+w / y / y+h expressions over geq's T). kf = [(t_abs, x, y, w, h)].

    The mask exists only for the effect's own span [start, end): an endless color source
    kept geq drawing frames after the picture ended, and a one-frame render never finished
    (2026-11-18, faces in スヤさん2本目). Both branches are cut to the span, merged, and moved
    back to `start`; geq's T is span-local, so the keys are shifted by -start. No fps filter
    on the picture: the stream is already on the timeline grid, and fps dropped the only
    frame of a one-frame window (the mosaic vanished from render_frame)."""
    out = f"vblur{idx}"
    base, full, blurred, mask, bm = (
        f"bbase{idx}", f"bfull{idx}", f"bblur{idx}", f"bmsk{idx}", f"bbm{idx}",
    )
    s0 = max(0.0, float(start))
    span = max(1.0 / fps, float(end) - s0)
    loc = [(t - s0, x, y, w, h) for t, x, y, w, h in kf]
    x0 = _kf_expr([(t, x) for t, x, _, _, _ in loc], frame_w, frame_w, tvar="T")
    x1 = _kf_expr([(t, x + w) for t, x, _, w, _ in loc], frame_w, frame_w, tvar="T")
    y0 = _kf_expr([(t, y) for t, _, y, _, _ in loc], frame_h, frame_h, tvar="T")
    y1 = _kf_expr([(t, y + h) for t, _, y, _, h in loc], frame_h, frame_h, tvar="T")
    style = (style or "").lower()
    if "mosaic" in style:
        # mosaic block from the largest keyed width (the block size cannot animate)
        block = max(2, round(max(w for _, _, _, w, _ in kf) * frame_w) // 12)
        proc = f"scale={max(2, frame_w // block)}:{max(2, frame_h // block)}:flags=neighbor,scale={frame_w}:{frame_h}:flags=neighbor"
    else:
        proc = "gblur=sigma=20"
    fps_filter = f"{fps:g}"
    filt = (
        f"[{video_in}]split[{base}][{full}];"
        f"[{full}]trim=start={s0:.4f}:end={s0 + span:.4f},setpts=PTS-STARTPTS,{proc}[{blurred}];"
        # The rectangle is the intersection of two intervals. Evaluate each
        # edge once per column/row instead of repeating the keyframe tree for
        # every pixel. Nearest expansion and min preserve the binary mask.
        f"color=black:s={frame_w}x2:r={fps_filter}:d={span:.4f},format=gray,"
        f"geq=lum='255*between(X\\,{x0}\\,{x1})',scale={frame_w}:{frame_h}:flags=neighbor[{mask}x];"
        f"color=black:s=2x{frame_h}:r={fps_filter}:d={span:.4f},format=gray,"
        f"geq=lum='255*between(Y\\,{y0}\\,{y1})',scale={frame_w}:{frame_h}:flags=neighbor[{mask}y];"
        f"[{mask}x][{mask}y]blend=all_mode=darken,format=gray[{mask}];"
        f"[{blurred}][{mask}]alphamerge,setpts=PTS+round({s0:.9f}/TB)[{bm}];"
        f"[{base}][{bm}]overlay=0:0:{_region_enable(start, end)}:eof_action=pass[{out}]"
    )
    return filt, out


def _blur_chain_kf(video_in: str, idx: int, xe: str, ye: str, w: int, h: int,
                   frame_w: int, frame_h: int, start: float, end: float, style: str) -> tuple[str, str]:
    """Keyframed regional blur: blur the whole frame once, then crop+overlay it at a
    MOVING position (piecewise-linear x/y expressions). Mirrors Clip::region_at live."""
    out = f"vblur{idx}"
    base, full, blurred = f"bbase{idx}", f"bfull{idx}", f"bblur{idx}"
    style = (style or "").lower()
    if "mosaic" in style:
        block = max(2, w // 12)
        proc = f"scale={max(2, frame_w // block)}:{max(2, frame_h // block)}:flags=neighbor,scale={frame_w}:{frame_h}:flags=neighbor"
    else:
        proc = "gblur=sigma=20"
    filt = (
        f"[{video_in}]split[{base}][{full}];"
        f"[{full}]{proc},crop={w}:{h}:x='{xe}':y='{ye}'[{blurred}];"
        f"[{base}][{blurred}]overlay=x='{xe}':y='{ye}':{_region_enable(start, end)}[{out}]"
    )
    return filt, out


def _apply_screen_blur(out_path: Path, spec: dict[str, Any], job_dir: Path) -> bool:
    """Post-pass: blur sensitive on-screen text (credentials etc.) in the FINAL rendered video by
    OCR-detecting it per frame (scripts/screen_blur.py). Runs ON THE OUTPUT, so it follows whatever
    is actually shown (scrolling, PiP, scaling) with no coordinate mapping. Replaces out_path."""
    targets = [str(t).strip() for t in (spec.get("targets") or []) if str(t).strip()]
    patterns = [str(p).strip() for p in (spec.get("patterns") or []) if str(p).strip()]
    regex = str(spec.get("regex") or "").strip()
    if not targets and not patterns and not regex:
        return False
    tmp = job_dir / "screenblur_out.mp4"
    script = PROJECT_ROOT / "scripts" / "screen_blur.py"
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    args = [sys.executable, str(script), str(out_path), str(tmp),
            "--fps", str(spec.get("fps") or 4), "--pad", str(spec.get("pad") or 0.35),
            "--style", str(spec.get("style") or "gaussian"), "--ffmpeg", _ffmpeg()]
    if targets:
        args += ["--targets", ",".join(targets)]
    if patterns:
        args += ["--patterns", ",".join(patterns)]
    if regex:
        args += ["--regex", regex]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=1800, creationflags=cflags)
    except Exception as exc:  # noqa: BLE001
        logger.warning("screen blur post-pass crashed: %s", exc)
        return False
    if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
        shutil.move(str(tmp), str(out_path))
        return True
    logger.warning("screen blur post-pass failed: %s | %s", (r.stdout or "")[-200:], (r.stderr or "")[-200:])
    return False


def _apply_tracked_blur(out_path: Path, annotations: list[dict[str, Any]], job_dir: Path) -> bool:
    """Post-pass: human-drawn TRACKED blur boxes (data.track) bake their PRE-COMPUTED OCR path
    (data.track_boxes, set when the user pressed 解析) onto the FINAL video, gaussian-blurred. The
    boxes are normalized output coords (drawn on the preview) so they map to the final video
    directly. No re-tracking here — the editor already tracked and the user confirmed the range."""
    tracks: list[dict[str, Any]] = []
    for ann in annotations:
        if ann.get("intent") != "blur" or ann.get("kind") != "rect":
            continue
        data = ann.get("data") if isinstance(ann.get("data"), dict) else {}
        style = str(data.get("blur_style") or data.get("style") or "gaussian")
        # Manual keyframes win: densely sample the linear interpolation between them (output coords,
        # timeline time) so the box glides exactly as the editor previewed it.
        kfs = data.get("keyframes")
        if isinstance(kfs, list) and len(kfs) >= 1:
            pts = sorted(
                [{"t": float(k.get("t") or 0), "x": float(k.get("x") or 0), "y": float(k.get("y") or 0),
                  "w": float(k.get("width") or 0), "h": float(k.get("height") or 0)} for k in kfs if isinstance(k, dict)],
                key=lambda p: p["t"],
            )
            if pts:
                boxes: dict[str, list] = {}
                if len(pts) == 1:
                    p = pts[0]
                    boxes[f"{p['t']:.3f}"] = [p["x"], p["y"], p["w"], p["h"]]
                else:
                    t = pts[0]["t"]
                    step = 1.0 / 30.0  # 30 fps sampling so the baked box tracks per-frame (no peeking)
                    while t <= pts[-1]["t"] + 1e-6:
                        k0, k1 = pts[0], pts[-1]
                        for i in range(len(pts) - 1):
                            if pts[i]["t"] <= t <= pts[i + 1]["t"]:
                                k0, k1 = pts[i], pts[i + 1]
                                break
                        span = (k1["t"] - k0["t"]) or 1.0
                        f = (t - k0["t"]) / span
                        boxes[f"{t:.3f}"] = [
                            k0["x"] + (k1["x"] - k0["x"]) * f, k0["y"] + (k1["y"] - k0["y"]) * f,
                            k0["w"] + (k1["w"] - k0["w"]) * f, k0["h"] + (k1["h"] - k0["h"]) * f,
                        ]
                        t += step
                tracks.append({"boxes": boxes, "style": style})
            continue
        if not data.get("track"):
            continue
        boxes = data.get("track_boxes")
        if isinstance(boxes, dict) and boxes:
            tracks.append({"boxes": boxes, "style": style})
    if not tracks:
        return False
    spec_path = job_dir / "trackblur_spec.json"
    spec_path.write_text(json.dumps({"tracks": tracks}), encoding="utf-8")
    tmp = job_dir / "trackblur_out.mp4"
    script = PROJECT_ROOT / "scripts" / "screen_blur.py"
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r = subprocess.run(
            [sys.executable, str(script), str(out_path), str(tmp), "--render-spec", str(spec_path), "--ffmpeg", _ffmpeg()],
            capture_output=True, text=True, timeout=1800, creationflags=cflags,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("tracked blur post-pass crashed: %s", exc)
        return False
    if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
        shutil.move(str(tmp), str(out_path))
        return True
    logger.warning("tracked blur post-pass failed: %s | %s", (r.stdout or "")[-200:], (r.stderr or "")[-200:])
    return False


def _shape_cut_filter(shape: str | None, w: int, h: int, alpha: bool) -> str:
    """ffmpeg filter that cuts a clip to a circle / rounded 'photo' frame. alpha=True -> transparent
    outside (overlays); alpha=False -> BLACK outside (base layer, keeps yuv420p for the concat).
    Matches the canvas clip in the preview. '' for rect/None."""
    s = str(shape or "rect")
    if s == "circle":
        cond = f"lte(((X-{w}/2)/({w}/2))^2+((Y-{h}/2)/({h}/2))^2\\,1)"
    elif s == "rounded":
        rr = max(2, round(min(w, h) * 0.12))
        cond = (
            f"clip(gte(X\\,{rr})*lte(X\\,{w - 1 - rr})+gte(Y\\,{rr})*lte(Y\\,{h - 1 - rr})"
            f"+lte(hypot(X-{rr}\\,Y-{rr})\\,{rr})+lte(hypot(X-{w - 1 - rr}\\,Y-{rr})\\,{rr})"
            f"+lte(hypot(X-{rr}\\,Y-{h - 1 - rr})\\,{rr})+lte(hypot(X-{w - 1 - rr}\\,Y-{h - 1 - rr})\\,{rr})\\,0\\,1)"
        )
    else:
        return ""
    if alpha:
        return f",format=yuva420p,geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='255*{cond}'"
    return f",geq=lum='if({cond}\\,lum(X,Y)\\,16)':cb='if({cond}\\,cb(X,Y)\\,128)':cr='if({cond}\\,cr(X,Y)\\,128)'"


_MOVIE_DEC_THREADS = 2


def _movie_input(path: Any, seek: float, *, audio: bool = False, streams: str | None = None, fmt: str | None = None) -> str:
    """movie=/amovie= source for the filtergraph SCRIPT — replaces a command-line -i input.

    With hundreds of clips the per-clip "-i path" args alone blow Windows' 32K argv limit
    (WinError 206); the script file has no such cap. seek_point additionally avoids decoding
    every source from t=0 (a bare -i + trim= drops frames only AFTER decoding them).
    """
    # two-level parse: the graph parser strips the quotes, then the OPTION parser still
    # splits on ':' — so the drive colon must be escaped even inside quotes ('C\:/...')
    p = str(path).replace("\\", "/").replace("'", "\\'").replace(":", "\\:")
    out = ("amovie" if audio else "movie") + f"=filename='{p}'"
    # a few decoder threads per source: hundreds of sources × a CPU-sized pool each exceed the
    # per-process thread limit (see _cap_graph_threads)
    out += f":dec_threads={_MOVIE_DEC_THREADS}"
    if seek > 0.001:
        out += f":seek_point={seek:.3f}"
    if streams:
        out += f":streams={streams}"
    if fmt:
        out += f":format_name={fmt}"
    return out


# --- Native-compositor export -------------------------------------------------------
# The editor preview and the export MUST be the same renderer. The native app's
# compose() (D3D/GPU) draws captions, blur, mosaic, tracked masks and pop-outs for the
# preview; `--export-preview-video` runs that same compose() headless per frame and
# hands ffmpeg ONLY compression. The FFmpeg filtergraph re-creation below
# (_render_sequence_job) stays as a fallback for machines without the native exe —
# it is known NOT to match the preview. (formats: the native canvas follows the
# content format now, so every aspect ratio uses the native path)

def _native_export_canvas(format_value: str | None) -> tuple[int, int]:
    """コンテンツの形式に応じた書き出しキャンバス。native側 canvas_for_format と
    同一マッピングを保つこと（テロップキャッシュキーの w/h パリティ条件）。"""
    return {
        "16:9": (1920, 1080),
        "1:1": (1080, 1080),
        "4:5": (1080, 1350),
    }.get(str(format_value or "9:16"), (1080, 1920))


def _native_export_exe() -> str | None:
    candidates = [
        os.environ.get("DAN_NATIVE_UI_EXE") or "",
        r"C:\Users\Owner\.done\bin\native_ui_headless.exe",
        r"C:\Users\Owner\.done\bin\native_ui_export.exe",
        r"C:\Users\Owner\.done\bin\native_ui.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


def _native_caption_items(sequence: dict[str, Any], canvas: tuple[int, int]) -> list[dict[str, Any]]:
    """Every designed caption in the sequence with the exact cache key the native
    compositor computes: sha1(json of {w,h,t,d,words}) with design = style minus x/y.
    Text is hashed UNTRIMMED (parity with Rust's caption_cache_key)."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for track in sequence.get("tracks") or []:
        if not isinstance(track, dict) or track.get("kind") == "audio" or track.get("hidden"):
            continue
        for clip in track.get("clips") or []:
            if not isinstance(clip, dict) or clip.get("asset_id") or clip.get("region"):
                continue
            text = str(clip.get("text") or "")
            if not text.strip():
                continue
            style = clip.get("style") if isinstance(clip.get("style"), dict) else {}
            design = {k: v for k, v in style.items() if k not in ("x", "y")}
            words = clip.get("words") if isinstance(clip.get("words"), list) else []
            key_src = json.dumps(
                {"w": canvas[0], "h": canvas[1],
                 "t": text, "d": design, "words": words},
                ensure_ascii=False, sort_keys=True,
            )
            key = hashlib.sha1(key_src.encode()).hexdigest()[:16]
            if key in seen:
                continue
            seen.add(key)
            items.append({"key": key, "text": text, "design": design, "words": words})
    return items


def _ensure_native_caption_cache(room_id: str, sequence: dict[str, Any], canvas: tuple[int, int], *, asset_dir: str | None = None) -> list[str]:
    """Render any caption PNG the native exporter will need (synchronously — the export
    hard-fails on missing captions rather than dropping them). Returns keys still
    missing after the render attempt."""
    cache_dir = (Path(asset_dir) if asset_dir is not None else _room_dir(room_id)) / "caption-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    def _ready(key: str) -> bool:
        png = cache_dir / f"{key}.png"
        return png.exists() and png.stat().st_size > 0

    items = _native_caption_items(sequence, canvas)
    missing = [it for it in items if not _ready(it["key"])]
    if not missing:
        return []
    spec_path = cache_dir / f"_export_spec_{missing[0]['key']}.json"
    spec_path.write_text(
        json.dumps({
            "outW": canvas[0], "outH": canvas[1],
            "web_base": os.environ.get("DAN_CAPTION_RENDER_BASE", "http://127.0.0.1:3000"),
            "items": [
                {"png": str(cache_dir / f"{it['key']}.png"), "text": it["text"],
                 "time": 0.0, "design": it["design"], "words": it["words"]}
                for it in missing
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    try:
        script = PROJECT_ROOT / "scripts" / "render_caption_pngs.py"
        cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        env=dict(os.environ,RENDER_CAPTION_DEBUG_LOG=str(cache_dir/'export-caption.log'))
        subprocess.run([sys.executable, str(script), str(spec_path)], stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=120, creationflags=cflags, env=env)
    except Exception as exc:  # noqa: BLE001
        logger.warning("native export caption render failed: %s", exc)
    finally:
        try:
            spec_path.unlink()
        except Exception:  # noqa: BLE001
            pass
    return [it["key"] for it in missing if not _ready(it["key"])]


def _box_form_instruction(room_id: str, instruction: dict[str, Any]) -> dict[str, Any]:
    """The instruction with its timeline's picture clips in the box form every exporter draws
    (clip_placement: the stored one form — サイズ・左右・上下・キーフレーム — turned back into
    the box that covers the picture). Idempotent: box-form clips pass through."""
    timeline = instruction.get("timeline") if isinstance(instruction.get("timeline"), dict) else None
    sequence = timeline.get("sequence") if isinstance(timeline, dict) else None
    if not isinstance(sequence, dict):
        return instruction
    from app.services.clip_placement import render_sequence
    fmt = str(sequence.get("format") or timeline.get("format") or "9:16")
    return {**instruction, "timeline": {**timeline, "sequence": render_sequence(sequence, _assets_by_id(room_id), fmt)}}


def _native_export_job(room_id: str, job_id: str, content_id: str, instruction: dict[str, Any], job_dir: Path) -> dict[str, Any] | None:
    """Preview-parity export through the native GPU compositor. Returns None only when
    the native path is NOT APPLICABLE (no exe / non-9:16 / no sequence) so the caller
    falls back to the FFmpeg re-creation; a real export failure raises instead — the
    FFmpeg path does not match the preview and must not silently replace it."""
    instruction = _box_form_instruction(room_id, instruction)
    timeline = instruction.get("timeline") if isinstance(instruction.get("timeline"), dict) else {}
    sequence = timeline.get("sequence") if isinstance(timeline, dict) else None
    if not isinstance(sequence, dict):
        return None
    if any(c.get('scene') for tr in sequence.get('tracks',[]) for c in tr.get('clips',[])):
        if os.environ.get('DAN_EXPORT_DISABLE_NATIVE') or not _native_export_exe():
            raise RuntimeError('編集可能な場面の書き出しにはネイティブ合成器が必要です')
        from app.services.editor_scene_export import materialize
        fmt=str(sequence.get('format') or timeline.get('format') or '16:9')
        sequence=materialize(room_id,sequence,_native_export_canvas(fmt),_sequence_frame_rate(sequence),_ffmpeg())
        timeline={**timeline,'sequence':sequence}
    tracks = [t for t in (sequence.get("tracks") or []) if isinstance(t, dict)]
    if not any(t.get("clips") for t in tracks):
        return None
    fmt = str(sequence.get("format") or timeline.get("format") or "9:16")
    canvas = _native_export_canvas(fmt)  # native側は形式追従キャンバス（全形式対応）
    if os.environ.get("DAN_EXPORT_DISABLE_NATIVE"):
        return None
    exe = _native_export_exe()
    if not exe:
        return None

    _append_job_event(room_id, job_id, {"type": "status", "text": "プレビューと同じ合成器で書き出しています…"})
    still_missing = _ensure_native_caption_cache(room_id, sequence, canvas)
    if still_missing:
        raise RuntimeError("テロップ画像の生成に失敗しました: " + ", ".join(still_missing[:5]))

    room_dir = _room_dir(room_id)
    contents_path = job_dir / f"{job_id}_native_contents.json"
    contents_path.write_text(
        json.dumps([{"id": content_id, "timeline": {"format": fmt, "sequence": sequence}}], ensure_ascii=False),
        encoding="utf-8",
    )
    out_path = job_dir / f"{job_id}_sequence.mp4"

    duration = 0.0
    for track in tracks:
        for clip in track.get("clips") or []:
            try:
                duration = max(duration, float(clip.get("timeline_end") or 0))
            except (TypeError, ValueError):
                continue

    cmd = [
        exe,
        str(contents_path).replace("\\", "/"),
        str(room_dir).replace("\\", "/"),
        "--export-preview-video",
        str(out_path).replace("\\", "/"),
    ]
    # 選択クリップ書き出し（飛び飛び複数区間を1本に結合）: [[a,b],...] を
    # --export-ranges "a-b,c-d" として native へ転送。指定があれば単一 export_range
    # より優先。
    rngs = instruction.get("export_ranges")
    multi_spec: list[str] = []
    if isinstance(rngs, list) and rngs:
        total = 0.0
        for r in rngs:
            try:
                r0, r1 = float(r[0]), float(r[1])
            except (TypeError, ValueError, IndexError, KeyError):
                continue
            if 0 <= r0 < r1:
                multi_spec.append(f"{r0:.3f}-{r1:.3f}")
                total += r1 - r0
        if multi_spec:
            cmd += ["--export-ranges", ",".join(multi_spec)]
            duration = total
            _append_job_event(room_id, job_id, {
                "type": "status",
                "text": f"選択範囲書き出し: {len(multi_spec)}区間 計{total:.1f}s",
            })
    # DaVinci-style render range from the editor (in/out seconds): forwarded as the
    # CLI's start/end args. Invalid or missing -> whole content.
    rng = instruction.get("export_range")
    if not multi_spec and (isinstance(rng, list) and len(rng) == 2):
        try:
            r0, r1 = float(rng[0]), float(rng[1])
            if 0 <= r0 < r1:
                cmd += [f"{r0:.3f}", f"{r1:.3f}"]
                duration = r1 - r0
                _append_job_event(room_id, job_id, {"type": "status", "text": f"範囲書き出し: {r0:.1f}s〜{r1:.1f}s"})
        except (TypeError, ValueError):
            pass
    timeout = max(1800.0, duration * 10.0 + 600.0)
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # stderr carries the native app's chatty diagnostics (JUMPSEEK etc.) — send it to a
    # file, NOT a pipe nobody drains (a full 64KB pipe buffer deadlocks the export).
    err_path = job_dir / f"{job_id}_native_export.stderr.log"
    with open(err_path, "w", encoding="utf-8", errors="replace") as err_file:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=err_file,
            text=True, encoding="utf-8", errors="replace", creationflags=cflags,
        )
        tail: list[str] = []
        deadline = time.monotonic() + timeout
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                tail.append(line)
                del tail[:-40]
                if line.startswith("EXPORT_PROGRESS"):
                    _append_job_event(room_id, job_id, {"type": "status", "text": f"書き出し中… {line.removeprefix('EXPORT_PROGRESS').strip()}"})
                if time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(cmd, timeout)
            proc.wait(timeout=max(10.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            raise RuntimeError(f"ネイティブ書き出しがタイムアウトしました ({int(timeout)}s)")
        finally:
            if proc.poll() is None:
                proc.kill()
    if proc.returncode != 0:
        err = ""
        try:
            err = err_path.read_text(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(
            "ネイティブ書き出しに失敗しました: "
            + "; ".join([*tail[-3:], err.strip()[-500:]]).strip("; ")
        )
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError("ネイティブ書き出しの出力ファイルがありません")

    # Same privacy post-passes as the ffmpeg path (screen-recording blur spec / legacy
    # tracked annotation blur) — they only ADD privacy blur the preview doesn't show.
    try:
        _content = next((c for c in _read_contents(room_id) if c.get("id") == content_id), None)
        _tl = (_content or {}).get("timeline") or {}
        _sb = _tl.get("screen_blur") or (_tl.get("sequence") or {}).get("screen_blur")
        if isinstance(_sb, dict) and _sb.get("enabled"):
            _append_job_event(room_id, job_id, {"type": "status", "text": "映像は完成。個人情報の自動ぼかし確認中…（動画の長さにより10〜30分。この間は進捗表示なし）"})
            _apply_screen_blur(out_path, _sb, job_dir)
        _anns = _tl.get("annotations") or []
        if any(isinstance(a, dict) and a.get("intent") == "blur" and (a.get("data") or {}).get("track") for a in _anns):
            _apply_tracked_blur(out_path, _anns, job_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("screen blur post-pass skipped: %s", exc)

    if instruction.get('no_register'):
        return {'output_path': str(out_path), 'render_engine': 'native_compositor',
                'render_size': f'{canvas[0]}x{canvas[1]}'}
    output_asset = _add_generated_video_asset(
        room_id,
        out_path,
        filename=f"draft_{content_id[:8]}_{job_id[:8]}.mp4",
    )
    _attach_output_asset(room_id, content_id, job_id, output_asset, out_path, kind="sequence_render")
    # User-chosen destination from the export dialog: copy the finished file there
    # (never overwrite — append _2, _3 on collision). Registration above is unchanged.
    user_copy: str | None = None
    dest = instruction.get("output_copy_path")
    if isinstance(dest, str) and dest.strip().lower().endswith(".mp4"):
        try:
            dest_p = Path(dest.strip())
            dest_p.parent.mkdir(parents=True, exist_ok=True)
            final = dest_p
            n = 2
            while final.exists():
                final = dest_p.with_name(f"{dest_p.stem}_{n}{dest_p.suffix}")
                n += 1
            shutil.copy2(out_path, final)
            user_copy = str(final)
            _append_job_event(room_id, job_id, {"type": "status", "text": f"保存先へコピーしました: {final}"})
        except Exception as exc:  # noqa: BLE001
            _append_job_event(room_id, job_id, {"type": "status", "text": f"指定の保存先へコピーできませんでした（動画は制作タブに残っています）: {exc}"})
    return {
        "output_asset_id": output_asset["id"],
        "output_path": str(out_path),
        "user_output_path": user_copy or str(out_path),
        "output_url": output_asset.get("proxy_url"),
        "render_engine": "native_compositor",
        "render_size": f"{canvas[0]}x{canvas[1]}",
    }


def _frame_index(t: float, fps: float) -> int:
    """First frame whose centre (k+0.5)/fps is at or after t."""
    return math.ceil(t * fps - 0.5 - 1e-6)


def _clip_frame_count(clip: dict[str, Any], fps: float) -> int:
    a = float(clip.get("timeline_start") or 0)
    b = float(clip.get("timeline_end") or 0)
    return max(1, _frame_index(b, fps) - _frame_index(a, fps))


def _key_box_at(keys: list[dict[str, Any]], rel: float) -> dict[str, float]:
    """Same interpolation as the editor preview (boxKeyAt)."""
    if rel <= float(keys[0]["t"]):
        return {k: float(keys[0][k]) for k in "xywh"}
    for a, b in zip(keys, keys[1:]):
        if rel < float(b["t"]):
            f = (rel - float(a["t"])) / max(1e-6, float(b["t"]) - float(a["t"]))
            return {k: float(a[k]) + (float(b[k]) - float(a[k])) * f for k in "xywh"}
    return {k: float(keys[-1][k]) for k in "xywh"}


# --- colour grade (clip.grade) — the native compositor's apply_grade() for the plain mode:
# c = clamp(c * 2^ev); c = (c - pivot) * contrast + pivot; c = mix(luma(c), c, sat);
# c *= (1 + .22 temp + .10 tint, 1 - .12 tint, 1 - .22 temp + .10 tint); clamp.
_GRADE_LUMA = (0.2126, 0.7152, 0.0722)
_GRADE_PIVOT = 0.4135


def _grade_values(clip: dict[str, Any]) -> tuple[float, float, float, float, float] | None:
    """(ev, contrast, sat, temp, tint), or None when the clip has no (non-neutral) grade."""
    g = clip.get("grade")
    if not isinstance(g, dict):
        return None

    def f(k: str, d: float) -> float:
        try:
            v = float(g[k]) if g.get(k) is not None else d
        except (TypeError, ValueError):
            return d
        return v if math.isfinite(v) else d

    vals = (f("ev", 0.0), f("contrast", 1.0), f("sat", 1.0), f("temp", 0.0), f("tint", 0.0))
    if all(abs(v - n) < 1e-4 for v, n in zip(vals, (0.0, 1.0, 1.0, 0.0, 0.0))):
        return None
    return vals


def _grade_filter(clip: dict[str, Any]) -> str:
    """',format=rgba,...' that applies clip.grade (output stays rgba, alpha kept), or ''.
    Exposure above 1x is a clamped per-channel LUT; contrast, saturation and the warm/tint
    gains fold into one 3x3 colour matrix whose constant term rides on the alpha column
    (alpha = 1 for video frames, so ra*A is the contrast pivot offset)."""
    vals = _grade_values(clip)
    if vals is None:
        return ""
    ev, ct, sat, temp, tint = vals
    ct = max(0.0, ct)
    sat = max(0.0, sat)
    k = 2.0 ** max(-8.0, min(8.0, ev))
    gains = (1 + 0.22 * temp + 0.10 * tint, 1 - 0.12 * tint, 1 - 0.22 * temp + 0.10 * tint)
    out = ",format=rgba"
    pre = 1.0
    if k > 1 + 1e-6:
        lut = f"'clip(val*{k:.6f}\\,0\\,maxval)'"
        out += f",lutrgb=r={lut}:g={lut}:b={lut}"
    else:
        pre = k  # <= 1x never leaves 0..1, so it folds into the matrix

    def mixer(rows: list[list[float]]) -> str:
        names = ("r", "g", "b")
        parts = []
        for i, row in enumerate(rows):
            for j, n in enumerate((*names, "a")):
                v = max(-2.0, min(2.0, row[j]))  # the filter's coefficient range
                parts.append(f"{names[i]}{n}={v:.6f}")
        return ",colorchannelmixer=" + ":".join(parts)

    def sat_row(i: int) -> list[float]:
        return [(1 - sat) * _GRADE_LUMA[j] + (sat if i == j else 0.0) for j in range(3)]

    one = [[gains[i] * ct * pre * c for c in sat_row(i)] + [gains[i] * _GRADE_PIVOT * (1 - ct)] for i in range(3)]
    peak = max(abs(v) for row in one for v in row)
    if peak <= 2.0:
        return out + mixer(one)
    # Beyond the mixer's coefficient range (strong contrast × saturation): the same matrix
    # divided down, then multiplied back up — in float, so nothing clamps in between.
    out += ",format=gbrapf32le" + mixer([[v * 2.0 / peak for v in row] for row in one])
    n = peak / 2.0
    while n > 1 + 1e-9:
        step = min(2.0, n)
        out += mixer([[step if i == j else 0.0 for j in range(3)] + [0.0] for i in range(3)])
        n /= step
    return out + ",format=rgba"


def _pos_box(pos: dict[str, Any] | None) -> tuple[float, float, float, float]:
    """A clip's static box (canvas fractions); no box = the whole canvas."""
    if not isinstance(pos, dict):
        return 0.0, 0.0, 1.0, 1.0
    def f(k: str, d: float) -> float:
        try:
            return float(pos[k]) if pos.get(k) is not None else d
        except (TypeError, ValueError):
            return d
    return f("x", 0.0), f("y", 0.0), f("width", 1.0), f("height", 1.0)


def _is_full_box(pos: dict[str, Any] | None) -> bool:
    """The box is (about) exactly the canvas — not larger, not smaller, not shifted."""
    x, y, w, h = _pos_box(pos)
    return abs(x) <= 0.001 and abs(y) <= 0.001 and abs(w - 1) <= 0.001 and abs(h - 1) <= 0.001


def _clip_box_keys(clip: dict[str, Any]) -> list[dict[str, float]] | None:
    """transform_keys sorted by t, each {t,x,y,w,h} relative to the clip's box (the editor
    preview's boxKeyAt: x/y move by box fractions, w/h scale it). Missing x/y = 0, w/h = 1."""
    raw = clip.get("transform_keys")
    if not isinstance(raw, list):
        return None
    keys = []
    for x in raw:
        if not isinstance(x, dict):
            continue
        try:
            k = {"t": float(x["t"]), "x": float(x.get("x") or 0.0), "y": float(x.get("y") or 0.0),
                 "w": float(x["w"]) if x.get("w") is not None else 1.0,
                 "h": float(x["h"]) if x.get("h") is not None else 1.0}
        except (KeyError, TypeError, ValueError):
            continue
        if all(math.isfinite(v) for v in k.values()) and k["w"] > 0 and k["h"] > 0:
            keys.append(k)
    keys.sort(key=lambda k: k["t"])
    return keys or None


def _keys_move(keys: list[dict[str, float]]) -> bool:
    """True when the keys change the box over time (more than one distinct key)."""
    return any(abs(a[n] - b[n]) > 1e-6 for a, b in zip(keys, keys[1:]) for n in "xywh")


def _keyed_box(box: tuple[float, float, float, float], k: dict[str, float]) -> tuple[float, float, float, float]:
    bx, by, bw, bh = box
    return bx + k["x"] * bw, by + k["y"] * bh, bw * k["w"], bh * k["h"]


def _pl_expr(points: list[tuple[float, float]], tv: str) -> str:
    """Piecewise-linear float expression of `tv` through (t, v) points, ends held. Commas are
    escaped for a quoted filter option. The segments are picked by a balanced tree of if()s,
    so a smooth (eased) move with hundreds of keys stays a shallow expression (a linear chain
    of if()s failed to build the filter at ~100+ keys)."""
    def num(v: float) -> str:
        return f"{v:.4f}"
    if len(points) == 1 or all(abs(v - points[0][1]) < 1e-9 for _, v in points):
        return num(points[0][1])

    def seg(i: int) -> str:
        (t0, v0), (t1, v1) = points[i], points[i + 1]
        dt = max(t1 - t0, 1e-6)
        return f"{num(v0)}+({num(v1 - v0)})*({tv}-{t0:.4f})/{dt:.4f}"

    def tree(i: int, j: int) -> str:  # segments i..j-1
        if j - i == 1:
            return seg(i)
        m = (i + j) // 2
        return f"if(lt({tv}\\,{points[m][0]:.4f})\\,{tree(i, m)}\\,{tree(m, j)})"

    n = len(points) - 1
    inner = tree(0, n)
    return (f"if(lt({tv}\\,{points[0][0]:.4f})\\,{num(points[0][1])}\\,"
            f"if(lt({tv}\\,{points[-1][0]:.4f})\\,{inner}\\,{num(points[-1][1])}))")


def _moving_video_layer(src: str, idx: int | str, keys: list[dict[str, float]],
                        box: tuple[float, float, float, float], sw: float, sh: float,
                        out_w: int, out_h: int, fps_filter: str, dur: float, rel0: float,
                        *, tf: tuple[float, float, float] = (1.0, 0.0, 0.0),
                        crop: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0),
                        stretch: bool = False) -> tuple[list[str], str]:
    """A video clip whose box moves (transform_keys): `src` is a filter chain whose frames run
    from t=0 (layer time); the result is a full-canvas RGBA layer of `dur` seconds at the
    timeline rate, transparent outside the box — drawn like the preview's drawSource at clip
    time t + rel0: the source covers the keyed box (scaled by transform), panned, clipped to
    the box and masked by crop. Returns (filter lines, layer label)."""
    tv = f"(t+{rel0:.5f})" if abs(rel0) > 1e-7 else "t"
    pts = [(k["t"], _keyed_box(box, k)) for k in keys]
    bx = _pl_expr([(t, b[0]) for t, b in pts], tv)
    by = _pl_expr([(t, b[1]) for t, b in pts], tv)
    bw = _pl_expr([(t, b[2]) for t, b in pts], tv)
    bh = _pl_expr([(t, b[3]) for t, b in pts], tv)
    s, tx, ty = tf
    if stretch:
        dw, dh = f"({bw})", f"({bh})"
    else:
        cov = f"max(({bw})/{sw:.4f}\\,({bh})/{sh:.4f})"
        dw, dh = f"({sw * s:.4f}*{cov})", f"({sh * s:.4f}*{cov})"
    # where the scaled picture sits (overlay's w/h = the size scale actually produced)
    dx = f"({bx})+(({bw})-w)/2+{tx * out_w:.4f}" if not stretch else f"({bx})"
    dy = f"({by})+(({bh})-h)/2+{ty * out_h:.4f}" if not stretch else f"({by})"
    d = f"{dur + 2 / float(fps_filter):.6f}"
    lines = [
        f"{src},scale=w='max(2\\,round({dw}))':h='max(2\\,round({dh}))':eval=frame,setsar=1[mvs{idx}]",
        f"color=c=black@0.0:s={out_w}x{out_h}:r={fps_filter}:d={d},format=rgba[mvc{idx}]",
        f"[mvc{idx}][mvs{idx}]overlay=x='round({dx})':y='round({dy})':eval=frame:eof_action=repeat:format=rgb,format=rgba[mvl{idx}]",
    ]
    cl, ct_, cr, cb = crop
    aspect_differs = (not stretch) and any(
        abs(b[2] / max(b[3], 1e-9) - sw / sh) > 0.005 * (sw / sh) for _, b in pts)
    needs_clip = aspect_differs or (cl + ct_ + cr + cb) > 1e-4 or (not stretch and not _is_identity_transform(s, tx, ty))
    if not needs_clip:
        return lines, f"mvl{idx}"
    # visible = box ∩ the crop-kept part of the placed picture, as a white-on-black alpha mask
    px = f"(({bx})+(({bw})-{dw})/2+{tx * out_w:.4f})" if not stretch else f"({bx})"
    py = f"(({by})+(({bh})-{dh})/2+{ty * out_h:.4f})" if not stretch else f"({by})"
    x0 = f"max(0\\,max({bx}\\,{px}+{dw}*{cl:.4f}))"
    x1 = f"min({out_w}\\,min(({bx})+({bw})\\,{px}+{dw}*{1 - cr:.4f}))"
    y0 = f"max(0\\,max({by}\\,{py}+{dh}*{ct_:.4f}))"
    y1 = f"min({out_h}\\,min(({by})+({bh})\\,{py}+{dh}*{1 - cb:.4f}))"
    lines += [
        f"color=c=white:s=16x16:r={fps_filter}:d={d},format=gray,"
        f"scale=w='max(2\\,round({x1}-{x0}))':h='max(2\\,round({y1}-{y0}))':eval=frame[mvw{idx}]",
        f"color=c=black:s={out_w}x{out_h}:r={fps_filter}:d={d},format=gray[mvb{idx}]",
        f"[mvb{idx}][mvw{idx}]overlay=x='round({x0})':y='round({y0})':eval=frame:eof_action=repeat,format=gray[mvm{idx}]",
        f"[mvl{idx}][mvm{idx}]alphamerge[mva{idx}]",
    ]
    return lines, f"mva{idx}"


def _opacity_filter(clip: dict[str, Any], *, alpha: bool = True) -> str:
    """不透明度: an overlay's alpha scaled (alpha=True), or a bottom-lane picture darkened toward
    the black under it (alpha=False) — the preview's ctx.globalAlpha. '' at full opacity."""
    try:
        op = max(0.0, min(1.0, float(clip.get("opacity")))) if clip.get("opacity") is not None else 1.0
    except (TypeError, ValueError):
        op = 1.0
    if op >= 0.999:
        return ""
    if alpha:
        return f",format=rgba,colorchannelmixer=aa={op:.4f}"
    return f",format=gbrp,colorchannelmixer=rr={op:.4f}:gg={op:.4f}:bb={op:.4f}"


def _image_crop(clip: dict[str, Any]) -> tuple[float, float, float, float]:
    """left, top, right, bottom of a picture clip's crop mask (fractions of the picture)."""
    c = clip.get("crop") if isinstance(clip.get("crop"), dict) else {}
    def f(k: str) -> float:
        try:
            return max(0.0, min(0.9, float(c.get(k) or 0)))
        except (TypeError, ValueError):
            return 0.0
    return f("left"), f("top"), f("right"), f("bottom")


def _image_key_frames(clip: dict[str, Any], img_path: Any, its: float, ite: float, fps: float,
                      out_w: int, out_h: int, kdir: Path):
    """Full-canvas PNGs for the frames of an image clip whose box is still moving.
    Returns (dir, first_frame_index, frame_count, last_key_box) or None (no motion)."""
    raw = clip.get("transform_keys")
    if not isinstance(raw, list):
        return None
    try:
        keys = sorted(({k: float(x[k]) for k in ("t", "x", "y", "w", "h")} for x in raw if isinstance(x, dict)),
                      key=lambda x: x["t"])
    except (KeyError, TypeError, ValueError):
        return None
    if not keys:
        return None
    last = keys[-1]
    moving = len(keys) > 1 or any(abs(last[k] - v) > 1e-6 for k, v in (("x", 0), ("y", 0), ("w", 1), ("h", 1)))
    if not moving:
        return None
    k_first, k_end = _frame_index(its, fps), _frame_index(ite, fps)
    frames = [k for k in range(k_first, k_end) if k / fps - its < last["t"]]
    if not frames:
        return (kdir, k_first, 0, last) if len(keys) == 1 else None
    from PIL import Image
    kdir.mkdir(parents=True, exist_ok=True)
    cl, ct, cr, cb = _image_crop(clip)
    src = Image.open(str(img_path)).convert("RGBA")
    pos = clip.get("position") if isinstance(clip.get("position"), dict) else {}
    bx0 = _box_num(pos, "x", 0.05) * out_w
    by0 = _box_num(pos, "y", 0.05) * out_h
    bw0 = _box_num(pos, "width", 0.3) * out_w
    bh0 = _box_num(pos, "height", 0.15) * out_h
    for n, k in enumerate(frames):
        b = _key_box_at(keys, k / fps - its)
        bx, by, bw, bh = bx0 + b["x"] * bw0, by0 + b["y"] * bh0, bw0 * b["w"], bh0 * b["h"]
        r = min(bw / src.width, bh / src.height)  # contain, centred — the still path's fit
        nw, nh = max(1, round(src.width * r)), max(1, round(src.height * r))
        im = src if (nw, nh) == src.size else src.resize((nw, nh), Image.BILINEAR)
        ox, oy = round(bx + (bw - nw) / 2), round(by + (bh - nh) / 2)
        if cl + ct + cr + cb > 1e-4:  # crop = a mask on the placed picture
            x0, y0 = round(nw * cl), round(nh * ct)
            im = im.crop((x0, y0, max(x0 + 1, round(nw * (1 - cr))), max(y0 + 1, round(nh * (1 - cb)))))
            ox, oy = ox + x0, oy + y0
        canvas = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
        canvas.paste(im, (ox, oy))  # empty canvas: a plain copy
        canvas.save(kdir / f"{n:05d}.png", compress_level=1)
    return kdir, k_first, len(frames), last


def _meta_has_audio(metadata: dict[str, Any], source_path: Any) -> bool:
    """Asset metadata comes in two shapes (probe: audio_codec; editor import: has_audio /
    streams). Only when neither says anything is the file probed."""
    if metadata.get("audio_codec"):
        return True
    if "has_audio" in metadata:
        return bool(metadata.get("has_audio"))
    streams = metadata.get("streams")
    if isinstance(streams, list) and streams:
        return any(isinstance(st, dict) and st.get("codec_type") == "audio" for st in streams)
    try:
        return bool(_probe_video(Path(source_path)).get("audio_codec"))
    except Exception:  # noqa: BLE001
        return False


# 片側だけの音（モノラル）を左右に広げる時、ffmpeg の標準（-ac 2・aformat=stereo）は左右それぞれを
# 1/√2（-3dB）に下げる。エディターの再生（Web Audio）は左右に同じ大きさで鳴らすので、書き出すと声だけ
# 3dB 小さく、BGM・効果音（ステレオ）が相対的に大きくなっていた（2026-12-03 本人「エディターでちょうど
# 良かった音量が書き出すとデカくなる」。中村さんの声の録音はモノラル）。モノラルは同じ大きさで左右へ写す。
_AUDIO_CHANNELS: dict[tuple[str, int, int], int] = {}
MONO_TO_STEREO = "pan=stereo|c0=c0|c1=c0"


def _audio_channels(path: Any) -> int:
    """最初の音の流れのチャンネル数（読めない時は 2）。ファイルの大きさ・更新時刻ごとに覚える。"""
    p = Path(str(path))
    try:
        st = p.stat()
    except OSError:
        return 2
    key = (str(p), st.st_size, st.st_mtime_ns)
    if key in _AUDIO_CHANNELS:
        return _AUDIO_CHANNELS[key]
    n = 2
    try:
        r = subprocess.run([_ffprobe(), "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels",
                            "-of", "csv=p=0", str(p)], capture_output=True, text=True, timeout=60, check=False,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        n = int((r.stdout or "").strip().splitlines()[0])
    except Exception:  # noqa: BLE001
        n = 2
    _AUDIO_CHANNELS[key] = n
    return n


def _to_stereo_filter(path: Any) -> str:
    """音を左右2つにする filter。モノラルは左右とも元の大きさ（エディターの再生と同じ）。"""
    return MONO_TO_STEREO if _audio_channels(path) == 1 else "aformat=channel_layouts=stereo"


# Keep the number of simultaneous decoders bounded. Long logos and captions can
# cross a boundary: trim_sequence carries their source and animation clocks on.
_EXPORT_CHUNK_MIN_CLIPS = 150
_EXPORT_WINDOW_SEC = 12.0


def _base_frames(base: list[dict[str, Any]], fps: float) -> tuple[list[int], list[int], bool]:
    starts = [_frame_index(float(c.get("timeline_start") or 0), fps) for c in base]
    ends = [_frame_index(float(c["timeline_end"]), fps) for c in base]
    continuous = starts == [0, *ends[:-1]] and all(a < b for a, b in zip(starts, ends))
    return starts, ends, continuous


def _export_windows(sequence: dict[str, Any], instruction: dict[str, Any]) -> list[tuple[float, float]]:
    tracks = [t for t in sequence.get("tracks", []) if isinstance(t, dict)]
    base, layers = _sequence_z_items(sequence)
    if not base:
        return [(0.0, 0.0)]
    end = max(float(c["timeline_end"]) for c in base)
    single = [(0.0, end)]
    fps = _sequence_frame_rate(sequence)
    if os.environ.get("DAN_EXPORT_SINGLE_PASS"):
        return single
    starts, ends, continuous = _base_frames(base, fps)
    if continuous and sum(len(t.get("clips") or []) for t in tracks) < _EXPORT_CHUNK_MIN_CLIPS and end <= 120:
        return single
    # Find a cut near the target, snapping the *shared* audio/video boundary
    # to a frame. A discontinuous spine is conformed on a private video copy.
    import bisect
    end_frame = _frame_index(end, fps)
    step = max(1, round(_EXPORT_WINDOW_SEC * fps))
    # A one/two-frame edit gap belongs to the preceding picture, even if
    # an otherwise convenient boundary would fall right inside it.
    skip = {}
    covered = 0
    for a, b in zip(starts, ends):
        if covered and 0 < a - covered <= 2:
            skip.update({k: a for k in range(covered, a)})
        covered = max(covered, b)
    # Limit the number of new masks and sources in dense sections.
    cuts = starts
    # Restarting a retimed or animated source may shift its sample phase.
    # Keep such a shot intact when its whole span fits the decoder budget.
    motion = [(_frame_index(c["timeline_start"], fps), _frame_index(c["timeline_end"], fps))
              for kind, c in layers if kind == "overlay"
              and (c.get("transform_keys") or _clip_speed(c) != 1)]
    fx = sorted(_frame_index(float(c.get("timeline_start") or 0), fps)
                for kind, c in layers if kind == "fx")
    sources = sorted(starts + [_frame_index(float(c.get("timeline_start") or 0), fps)
                               for _, c in layers])
    windows = []
    start = 0
    while start < end_frame:
        target = start + step
        i = bisect.bisect_left(cuts, target)
        if end_frame - start <= step * 1.25:
            stop = end_frame
        elif i < len(cuts) and cuts[i] <= target + step // 2 and cuts[i] < end_frame:
            stop = cuts[i]
        elif i and cuts[i-1] >= start + max(1, step // 2):
            stop = cuts[i-1]
        else:
            stop = target
        limit = min(end_frame, target + step // 2)
        for events, budget in ((fx, 12), (sources, 64)):
            j = bisect.bisect_left(events, start) + budget
            if j < len(events):
                limit = min(limit, max(start + 1, events[j]))
        stop = min(stop, limit)
        for a, b in motion:
            if a < stop < b and b-a <= step + step // 2:
                if start < a and (b > limit or stop-a <= b-stop):
                    stop = a
                elif b <= limit:
                    stop = b
        stop = min(end_frame, skip.get(stop, stop))
        windows.append((start / fps, stop / fps))
        start = stop
    return windows


def _export_audio_clips(sequence: dict[str, Any], assets: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """What is heard: the audio lanes, or — when there are none — the base clips' own sound."""
    clips = _sequence_audio_clips(sequence)
    if clips:
        return clips
    base, _ = _sequence_z_items(sequence)
    out = []
    for c in base:
        asset = assets.get(str(c.get("asset_id") or ""))
        if asset and asset.get("kind") == "video" and not c.get("muted"):
            out.append(c)
    return out


# 大きい元の録画（NAS の上の70分の録画は37GB）は、音を全部取り出すとファイルを丸ごと読むことになり、
# 12秒の書き出しに3分かかった（2026-11-18）。大きいファイルは、使う所の前後だけを区切って取り出す。
# 取り出した区切りの WAV の頭が元の何秒かを覚えておき、_render_audio_window がその分ずらして読む。
_DECODE_WHOLE_MAX_BYTES = 1_000_000_000
_DECODED_SPANS: dict[str, list[tuple[float, float, Path]]] = {}   # 元の住所 → [(頭の秒, 終わりの秒, WAV)]
_DECODED_OFFSET: dict[str, float] = {}                             # WAV の住所 → その頭が元の何秒か


def _audio_spans(clips: list[dict[str, Any]], assets: dict[str, dict[str, Any]], src: str) -> list[tuple[float, float]]:
    """src の音のうち、書き出しで使う区間（前後1秒の余白つき・20秒より近い区間はまとめる）。"""
    ranges: list[tuple[float, float]] = []
    for clip in clips:
        asset = assets.get(str(clip.get("asset_id") or ""))
        if not asset or str(_asset_source_path(asset)) != src:
            continue
        meta = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else {}
        s0, s1, _o, _d, freeze = _clip_source_range(clip, meta)
        if freeze:
            continue
        ranges.append((max(0.0, s0 - 1.0), s1 + 1.0))
    ranges.sort()
    merged: list[list[float]] = []
    for a, b in ranges:
        if merged and a - merged[-1][1] < 20.0:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def _decoded_audio_sources(clips: list[dict[str, Any]], assets: dict[str, dict[str, Any]], folder: Path) -> dict[str, Path]:
    """Each sound source decoded once to 48 kHz WAV. Seeking inside a compressed file
    (movie=seek_point on mp4/AAC) can land on the wrong samples; in a WAV it is exact.
    Big sources are decoded only around the parts the export uses (_audio_spans)."""
    from concurrent.futures import ThreadPoolExecutor
    paths: dict[str, Path] = {}
    for clip in clips:
        asset = assets.get(str(clip.get("asset_id") or ""))
        if not asset:
            continue
        src = str(_asset_source_path(asset))
        paths.setdefault(src, folder / f"src_{hashlib.sha1(src.encode()).hexdigest()[:12]}.wav")
    exe = _ffmpeg()
    jobs: list[tuple[str, Path, float | None, float | None]] = []
    for src, dest in paths.items():
        try:
            big = Path(src).stat().st_size > _DECODE_WHOLE_MAX_BYTES
        except OSError:
            big = False
        if not big:
            jobs.append((src, dest, None, None))
            continue
        for i, (a, b) in enumerate(_audio_spans(clips, assets, src)):
            jobs.append((src, dest.with_name(f"{dest.stem}_{i:03d}.wav"), a, b))

    def decode(item):
        src, dest, a, b = item
        seek = ["-ss", f"{a:.6f}", "-t", f"{b - a:.6f}"] if a is not None else []
        updown = ["-af", MONO_TO_STEREO] if _audio_channels(src) == 1 else ["-ac", "2"]
        r = subprocess.run([exe, "-y", "-v", "error", *seek, "-i", src, "-vn", *updown, "-ar", "48000",
                            "-c:a", "pcm_f32le", str(dest)], capture_output=True, text=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return item if r.returncode == 0 and dest.exists() else None

    with ThreadPoolExecutor(max_workers=4) as pool:
        done = [j for j in pool.map(decode, jobs) if j]
    out: dict[str, Path] = {}
    for src, dest, a, b in done:
        if a is None:
            out[src] = dest
        else:
            _DECODED_SPANS.setdefault(src, []).append((a, b, dest))
            _DECODED_OFFSET[str(dest)] = a
            out.setdefault(src, dest)
    for spans in _DECODED_SPANS.values():
        spans.sort(key=lambda x: x[0])
    return out


def _decoded_for(decoded: dict[str, Path], source_path: Path, t0: float, t1: float) -> tuple[Path, float]:
    """書き出しで読む音の住所と、その頭が元の何秒か。区切って取り出した物があれば、t0〜t1 を含む区切り。"""
    key = str(source_path)
    for a, b, dest in _DECODED_SPANS.get(key, ()):
        if a <= t0 and t1 <= b and str(decoded.get(key, "")) and dest.exists():
            return dest, a
    hit = decoded.get(key)
    if hit is not None and str(hit) not in _DECODED_OFFSET:
        return hit, 0.0
    return source_path, 0.0


def _render_audio_window(room_id: str, sequence: dict[str, Any], w0: float, w1: float, out_wav: Path,
                         decoded: dict[str, Path] | None = None) -> None:
    """What is heard over [w0, w1): the same mix as the single pass (1x, volume, summed), each
    clip trimmed to the window, sample-exact. Exactly round(w1*SR)-round(w0*SR) samples."""
    sr = 48000
    n_samples = round(w1 * sr) - round(w0 * sr)
    assets = _assets_by_id(room_id)
    decoded = decoded or {}
    filters: list[str] = []
    labels: list[str] = []
    for clip in _export_audio_clips(sequence, assets):
        a, b = float(clip.get("timeline_start") or 0), float(clip.get("timeline_end") or 0)
        if b <= w0 or a >= w1:
            continue
        asset = assets.get(str(clip.get("asset_id") or ""))
        if not asset or asset.get("kind") not in {"video", "audio"}:
            continue
        source_path = _asset_source_path(asset)
        metadata = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else _probe_video(source_path)
        if not _meta_has_audio(metadata, source_path):
            continue
        source_start, source_end, _dur, _src, au_freeze = _clip_source_range(clip, metadata)
        if au_freeze:
            continue
        sp = _clip_speed(clip)
        ts, te = max(a, w0), min(b, w1)
        s0 = round((source_start + (ts - a) * sp) * sr)
        # n = samples heard on the timeline; the source span it takes is n × sp
        n = min(round((te - ts) * sr), round((round(source_end * sr) - s0) / sp))
        if n <= 0:
            continue
        source_path, off = _decoded_for(decoded, source_path, s0 / sr, (s0 + n * sp) / sr)
        s0 -= round(off * sr)
        delay = max(0, round(ts * sr) - round(w0 * sr))
        try:
            vol = float(clip.get("volume")) if clip.get("volume") is not None else 1.0
        except Exception:
            vol = 1.0
        vol_filt = f",volume={vol:.3f}" if abs(vol - 1.0) > 1e-3 else ""
        label = f"au{len(labels)}"
        filters.append(
            # atrim start_sample counts samples from wherever the seek landed; seconds follow the
            # timestamps. So: cut by time, reset to 0, then trim to the exact sample count.
            _movie_input(source_path, max(0.0, s0 / sr - 0.5), audio=True) + f",aresample={sr},"
            f"atrim=start={s0 / sr:.7f},asetpts=PTS-STARTPTS"
            + (f",atrim=end_sample={round(n * sp) + 64}{_atempo(sp)},aresample={sr},asetpts=PTS-STARTPTS" if sp != 1.0 else "")
            + f",atrim=end_sample={n},"
            f"{_to_stereo_filter(source_path)},aformat=channel_layouts=stereo{vol_filt},"
            f"adelay=delays={delay}S:all=1[{label}]"
        )
        labels.append(label)
    tail = f"apad,atrim=end_sample={n_samples},aformat=sample_fmts=flt:channel_layouts=stereo"
    if not labels:
        filters.append(f"anullsrc=r={sr}:cl=stereo,{tail}[aout]")
    elif len(labels) == 1:
        filters.append(f"[{labels[0]}]{tail}[aout]")
    else:
        filters.append("".join(f"[{l}]" for l in labels)
                       + f"amix=inputs={len(labels)}:duration=longest:normalize=0,{tail}[aout]")
    fg = out_wav.with_suffix(".filtergraph.txt")
    fg.write_text(";".join(filters), encoding="utf-8")
    exe = _ffmpeg()
    subprocess.run([exe, "-y", "-v", "error", *_filter_script_args(exe, fg), "-map", "[aout]",
                    "-c:a", "pcm_f32le", str(out_wav)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


_VT_H264 = ("-c:v", "h264_videotoolbox", "-allow_sw", "0", "-q:v", "65",
            "-profile:v", "high", "-bf", "0")
_CPU_H264 = ("-c:v", "libx264", "-preset", "veryfast", "-crf", "22")
_EXPORT_STALL_SECONDS = 180


def _run_picture_export(cmd: list[str], output: Path, flags: int, timeout: float) -> None:
    """Drain stderr even on large graphs and stop only this child if output stalls."""
    started = changed = time.monotonic()
    size = 0
    with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          text=True, creationflags=flags) as proc:
        try:
            while True:
                try:
                    _, err = proc.communicate(timeout=10)
                    break
                except subprocess.TimeoutExpired:
                    now = time.monotonic()
                    current = output.stat().st_size if output.exists() else 0
                    if current > size:
                        changed, size = now, current
                    if now - changed >= _EXPORT_STALL_SECONDS or now - started >= timeout:
                        proc.kill()
                        _, err = proc.communicate()
                        raise subprocess.TimeoutExpired(cmd, now - started, stderr=err)
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, cmd, stderr=err)
        finally:
            if proc.poll() is None:
                proc.kill()


def _use_videotoolbox(width: int, height: int) -> bool:
    if sys.platform != "darwin" or min(width, height) < 128:
        return False
    # An installed encoder can still lack a hardware session on this host.
    try:
        result = subprocess.run([_ffmpeg(), "-v", "error", "-f", "lavfi", "-i",
                                 f"color=s={width}x{height}:r=30", "-frames:v", "2",
                                 *_VT_H264, "-pix_fmt", "yuv420p", "-f", "null", "-"],
                                capture_output=True, timeout=15)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _render_sequence_chunked(room_id: str, job_id: str, instruction: dict[str, Any], job_dir: Path,
                             out_path: Path, windows: list[tuple[float, float]]) -> tuple[int, int, int] | None:
    from concurrent.futures import ThreadPoolExecutor, as_completed, wait
    from app.services.sequence_window import continuous_base, trim_sequence
    timeline = instruction.get("timeline") if isinstance(instruction.get("timeline"), dict) else {}
    sequence = timeline["sequence"]
    assets = _assets_by_id(room_id)
    sound = _export_audio_clips(sequence, assets)
    parts = job_dir / f"{job_id}_parts"
    parts.mkdir(parents=True, exist_ok=True)
    _append_job_event(room_id, job_id, {"type": "status", "text": f"{len(windows)}区間に分けて書き出しています…"})

    fps = _sequence_frame_rate(sequence)

    picture = continuous_base(sequence, assets, fps)
    canvas = _native_export_canvas(sequence.get("format") or timeline.get("format"))
    hardware = _use_videotoolbox(*canvas)

    def video(i: int):
        w0, w1 = windows[i]
        shift = _frame_index(w0, fps) / fps
        anns = []
        for a in ((timeline.get("annotations") or []) if isinstance(timeline, dict) else []):
            if not isinstance(a, dict):
                continue
            st = float(a.get("start") or 0)
            en = float(a.get("end") or (st + 0.5))
            if en > w0 and st < w1:
                anns.append({**a, "start": st - shift, "end": en - shift})
        window = trim_sequence(picture, assets, _frame_index(w0, fps), _frame_index(w1, fps), fps)
        sub = {**instruction, "timeline": {**timeline, "sequence": window, "annotations": anns}}
        # each window draws its captions into its own folder (the names are per-pass indices)
        scratch = parts / f"w{i:03d}"
        scratch.mkdir(parents=True, exist_ok=True)
        return _render_sequence_pass(room_id, job_id, sub, scratch, parts / f"v{i:03d}.mp4",
                                     video_only=True, segment=True, hardware=hardware)

    decoded: dict[str, Path] = {}

    def audio(i: int):
        _render_audio_window(room_id, sequence, *windows[i], parts / f"a{i:03d}.wav", decoded)

    workers = max(1, min(4, (os.cpu_count() or 4) // 3))
    if sound:
        decoded.update(_decoded_audio_sources(sound, assets, parts))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # Keep a single H.264 configuration across the joined stream. If a
        # hardware session cannot open under load, redo all parts in software.
        def draw():
            futures = [pool.submit(video, i) for i in range(len(windows))]
            try:
                for future in as_completed(futures):
                    future.result()  # surface failures before later sections start
                return [future.result() for future in futures]
            except BaseException:
                for future in futures:
                    future.cancel()
                wait(futures)
                raise

        try:
            results = draw()
        except subprocess.CalledProcessError as exc:
            if not hardware or "h264_videotoolbox" not in exc.cmd:
                raise
            hardware = False
            logger.warning("VideoToolbox failed, retrying all windows with libx264")
            results = draw()
        if sound:
            list(pool.map(audio, range(len(windows))))
    if any(r is None for r in results):
        raise RuntimeError("区間の書き出しで描く物が見つかりませんでした")
    exe = _ffmpeg()
    vlist = parts / "video.txt"
    # MP4 container durations round up to milliseconds. Give the concat demuxer
    # the frame-clock duration so rounding cannot accumulate across windows.
    listing = []
    for i, (w0, w1) in enumerate(windows):
        frames = _frame_index(w1, fps) - _frame_index(w0, fps)
        listing.append(f"file '{parts / f'v{i:03d}.mp4'}'\nduration {frames / fps:.9f}\n")
    vlist.write_text("".join(listing), encoding="utf-8")
    cmd = [exe, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(vlist)]
    if sound:
        alist = parts / "audio.txt"
        alist.write_text("".join(f"file '{parts / f'a{i:03d}.wav'}'\n" for i in range(len(windows))), encoding="utf-8")
        cmd += ["-f", "concat", "-safe", "0", "-i", str(alist), "-map", "0:v", "-map", "1:a",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-c", "copy"]
    cmd += ["-movflags", "+faststart", str(out_path)]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    shutil.rmtree(parts, ignore_errors=True)
    _, w, h = results[0]
    return sum(r[0] for r in results), w, h


def _caption_source(ov, ci, half):
    cs = float(ov["start"])
    if ov["kind"] == "anim":
        # PNG sequence -> a moving overlay. Read at the sampling fps, then shift
        # its PTS so frame 0 lands at the caption's start time. Floor to
        # the preceding AVTB tick so frame-centre ties never slip a frame
        # when the local origin changes at a window boundary. image2 defaults
        # to 25fps — retime from the frame INDEX so the sampling fps is exact.
        fps = float(ov["fps"])
        pattern = str(ov["seq_dir"] / "%05d.png")
        return (
            _movie_input(pattern, 0.0, fmt="image2")
            + f",format=rgba,settb=AVTB,setpts=floor((N/{fps:g}+{cs - half:.9f}-0.000001)/TB)[capsrc{ci}]"
        )
    else:
        # single frame: overlay's default eof_action=repeat holds it, enable= gates it
        return (_movie_input(ov["png"], 0.0) + f",format=rgba[capsrc{ci}]")


def _render_sequence_pass(room_id: str, job_id: str, instruction: dict[str, Any], job_dir: Path,
                          out_path: Path, *, video_only: bool = False,
                          segment: bool = False, still: bool = False,
                          hardware: bool | None = None, metal=None) -> tuple[int, int, int] | None:
    """One FFmpeg filtergraph over the given timeline -> out_path. Returns
    (rendered_base_clips, width, height), or None when there is nothing to draw.
    still: out_path is a PNG of the first frame (video_only)."""
    instruction = _box_form_instruction(room_id, instruction)
    timeline = instruction.get("timeline") if isinstance(instruction.get("timeline"), dict) else {}
    sequence = timeline.get("sequence") if isinstance(timeline, dict) else None
    if not isinstance(sequence, dict):
        return None
    timeline_fps = _sequence_frame_rate(sequence)
    fps_filter = f"{timeline_fps:g}"
    # Frame k belongs to the clip whose span holds the CENTRE of the frame, (k+0.5)/fps, and
    # shows source frame round(source time * fps) — the editor preview's rule. Overlay gates and
    # offsets are moved half a frame earlier so frame starts k/fps follow the same rule.
    half = 0.5 / timeline_fps
    norm_tail = lambda n: f",tpad=stop_mode=clone:stop=-1,trim=end_frame={n},setpts=N/({fps_filter}*TB)"

    # Role-free lanes: base = the first visual lane's spine; EVERYTHING else (videos,
    # region effects, designed captions — whatever lane they sit on) composites in
    # lane array order, upper lanes in front. Same rule as the native preview.
    base_clips, z_items = _sequence_z_items(sequence)
    if not base_clips:
        return None

    audio_clips = [] if video_only else _sequence_audio_clips(sequence)
    # video_only: picture only (the audio is mixed separately); never fall back to base audio
    has_audio_track = video_only or len(audio_clips) > 0

    assets = _assets_by_id(room_id)
    # The export is the delivered file: same full size as the native compositor (16:9 = 1920x1080).
    output_width, output_height = _native_export_canvas(str(sequence.get("format") or timeline.get("format") or "9:16"))

    command = [_ffmpeg(), "-y"]
    filters: list[str] = []

    # --- base video: concat the full-frame clips (pip/overlay clips excluded) ---
    concat_parts: list[str] = []
    rendered_count = 0
    for clip in base_clips:
        if metal is not None:
            metal.begin_base(filters, clip, rendered_count)
        if video_only and clip.get("_black_canvas"):
            nfr = _clip_frame_count(clip, timeline_fps)
            filters.append(f"color=black:s={output_width}x{output_height}:r={fps_filter},"
                           f"trim=end_frame={nfr},setsar=1,format=yuv420p[v{rendered_count}]")
            concat_parts.append(f"[v{rendered_count}]")
            rendered_count += 1
            continue
        asset = assets.get(str(clip.get("asset_id") or ""))
        if asset and _asset_is_image_kind(asset):
            # STILL IMAGE base clip (generated CTA art etc.): loop the picture for the
            # clip's duration, cover-cropped to the canvas — parity with the preview.
            img_path = _asset_source_path(asset)
            nfr = _clip_frame_count(clip, timeline_fps)
            out_dur = nfr / timeline_fps
            _ibox = clip.get("position") if isinstance(clip.get("position"), dict) else None
            _icl, _ict, _icr, _icb = _image_crop(clip)
            _ikeys = _clip_box_keys(clip)
            _imd = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else {}
            _isw, _ish = float(_imd.get("width") or 0), float(_imd.get("height") or 0)
            if _ikeys and _keys_move(_ikeys) and _isw > 0 and _ish > 0:
                # a MOVING still on the bottom lane (push-in on a picture): the same per-frame
                # placement as a moving video, over black
                _ts_clip = float(clip.get("timeline_start") or 0)
                _bx0, _by0, _bw0, _bh0 = _pos_box(_ibox)
                layer_lines, layer = _moving_video_layer(
                    f"{_movie_input(img_path, 0.0)},loop=loop=-1:size=1,trim=duration={out_dur + 2 / timeline_fps:.6f},"
                    f"setpts=PTS-STARTPTS,fps={fps_filter},format=rgba{_grade_filter(clip)}",
                    rendered_count, _ikeys,
                    (_bx0 * output_width, _by0 * output_height, _bw0 * output_width, _bh0 * output_height),
                    _isw, _ish, output_width, output_height, fps_filter, out_dur,
                    _frame_index(_ts_clip, timeline_fps) / timeline_fps - _ts_clip,
                    crop=(_icl, _ict, _icr, _icb))
                filters.extend(layer_lines)
                filters.append(f"color=c=black:s={output_width}x{output_height}:r={fps_filter}:d={out_dur + 1 / timeline_fps:.6f}[bg{rendered_count}]")
                filters.append(
                    f"[bg{rendered_count}][{layer}]overlay=0:0:eof_action=repeat{_opacity_filter(clip, alpha=False)},format=yuv420p{norm_tail(nfr)}[v{rendered_count}]"
                )
            elif (_ibox is None or _is_full_box(_ibox)) and _icl + _ict + _icr + _icb <= 1e-4:
                filters.append(
                    f"{_movie_input(img_path, 0.0)},loop=loop=-1:size=1,trim=duration={out_dur:.6f},"
                    f"setpts=PTS-STARTPTS,fps={fps_filter},"
                    f"scale={output_width}:{output_height}:force_original_aspect_ratio=increase,"
                    f"crop={output_width}:{output_height},setsar=1{_grade_filter(clip)}{_opacity_filter(clip, alpha=False)},format=yuv420p{norm_tail(nfr)}[v{rendered_count}]"
                )
            else:
                # a placed still on the bottom lane (scaled / moved / cropped): the picture covers
                # its box, the crop mask and the canvas window it, black around — the preview's drawSource
                _bx, _by, _bw, _bh = _pos_box(_ibox)
                _cw, _ch = max(2, round(_bw * output_width)), max(2, round(_bh * output_height))
                _ox, _oy = round(_bx * output_width), round(_by * output_height)
                _kx0 = max(round(_cw * _icl), -_ox, 0)
                _kx1 = min(_cw - round(_cw * _icr), output_width - _ox, _cw)
                _ky0 = max(round(_ch * _ict), -_oy, 0)
                _ky1 = min(_ch - round(_ch * _icb), output_height - _oy, _ch)
                filters.append(f"color=c=black:s={output_width}x{output_height}:r={fps_filter}:d={out_dur + 1 / timeline_fps:.6f}[bg{rendered_count}]")
                if _kx1 - _kx0 < 2 or _ky1 - _ky0 < 2:
                    filters.append(f"[bg{rendered_count}]format=yuv420p{norm_tail(nfr)}[v{rendered_count}]")
                else:
                    filters.append(
                        f"{_movie_input(img_path, 0.0)},loop=loop=-1:size=1,trim=duration={out_dur:.6f},"
                        f"setpts=PTS-STARTPTS,fps={fps_filter},format=rgba,"
                        f"scale={_cw}:{_ch}:force_original_aspect_ratio=increase,crop={_cw}:{_ch},"
                        f"crop={_kx1 - _kx0}:{_ky1 - _ky0}:{_kx0}:{_ky0}:exact=1,setsar=1{_grade_filter(clip)}{_opacity_filter(clip)}[src{rendered_count}]"
                    )
                    filters.append(
                        f"[bg{rendered_count}][src{rendered_count}]overlay={_ox + _kx0}:{_oy + _ky0}:eof_action=repeat,format=yuv420p{norm_tail(nfr)}[v{rendered_count}]"
                    )
            if has_audio_track:
                concat_parts.append(f"[v{rendered_count}]")
            else:
                filters.append(
                    f"anullsrc=r=48000:cl=stereo,atrim=duration={out_dur:.6f},asetpts=PTS-STARTPTS"
                    f"[a{rendered_count}]"
                )
                concat_parts.extend([f"[v{rendered_count}]", f"[a{rendered_count}]"])
            rendered_count += 1
            continue
        if not asset or asset.get("kind") != "video":
            continue
        source_path = _asset_source_path(asset)
        metadata = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else _probe_video(source_path)
        source_start, source_end, out_dur, src_dur, is_freeze = _clip_source_range(clip, metadata)
        a_ss, a_se = source_start, source_end  # the clip's own sound keeps its source seconds
        nfr = _clip_frame_count(clip, timeline_fps)
        out_dur = nfr / timeline_fps
        sp = 1.0 if is_freeze else _clip_speed(clip)
        # Restarting fps at the new seek point can change which source sample
        # wins (e.g. 59.94 -> 30). Drop the prefix *after* rate conversion.
        prefix = int(clip.get("_preroll_frames", 0)) if segment and not is_freeze and sp == 1 else 0
        drop = f",trim=start_frame={prefix},setpts=PTS-STARTPTS" if prefix else ""
        if prefix:
            source_start = float(clip["_preroll_start"])
        if not is_freeze and sp == 1.0:
            first = _frame_index(float(clip.get("timeline_start") or 0), timeline_fps)
            sframe = round((source_start + first / timeline_fps - float(clip.get("timeline_start") or 0)) * timeline_fps)
            source_start = max(0.0, (sframe - 0.5) / timeline_fps)
            source_end = (sframe + nfr + prefix - 0.5) / timeline_fps
        elif not is_freeze:
            # speed ≠ 1: the first output frame shows the source at s_first; nfr frames take nfr/fps × sp
            first = _frame_index(float(clip.get("timeline_start") or 0), timeline_fps)
            s_first = source_start + (first / timeline_fps - float(clip.get("timeline_start") or 0)) * sp
            source_start = max(0.0, s_first - 0.5 / timeline_fps * sp)
            source_end = s_first + (nfr - 0.5) / timeline_fps * sp
        pad_needed = 0.0  # every base chain ends padded/trimmed to exactly nfr frames (norm_tail)
        bpos = clip.get("position") if isinstance(clip.get("position"), dict) else None
        bkeys = _clip_box_keys(clip)
        b_moving = bool(bkeys) and _keys_move(bkeys)
        if bkeys and not b_moving:
            # one box for the whole clip: fold the (single) key into the static box
            fx, fy, fw, fh = _keyed_box(_pos_box(bpos), bkeys[0])
            bpos = {"x": fx, "y": fy, "width": fw, "height": fh}
        # Only the exact canvas box is "full": a box that covers the canvas with overflow
        # (negative x/y, width > 1) is a punch-in and goes through the placement path.
        is_full_pos = _is_full_box(bpos)
        b_scale, b_tx, b_ty = _clip_transform(clip)
        sw = float(metadata.get("width") or 0)
        sh = float(metadata.get("height") or 0)
        # crop: trim edges of the source (0-1). Non-zero crop forces the non-identity path.
        bcrop = clip.get("crop") if isinstance(clip.get("crop"), dict) else None
        c_l = max(0.0, min(0.9, float(bcrop.get("left") or 0))) if bcrop else 0.0
        c_r = max(0.0, min(0.9, float(bcrop.get("right") or 0))) if bcrop else 0.0
        c_t = max(0.0, min(0.9, float(bcrop.get("top") or 0))) if bcrop else 0.0
        c_b = max(0.0, min(0.9, float(bcrop.get("bottom") or 0))) if bcrop else 0.0
        has_crop = (c_l + c_r + c_t + c_b) > 0.001
        identity = is_full_pos and _is_identity_transform(b_scale, b_tx, b_ty) and not has_crop
        # Wipe shape on a BASE clip: black outside the cutout (this layer has no alpha).
        base_shape = _shape_cut_filter(clip.get("shape"), output_width, output_height, alpha=False)
        grade = _grade_filter(clip)
        if not _clip_video_enabled(clip):
            # Picture is disabled but the slot and its linked audio remain on the timeline.
            filters.append(
                f"color=c=black:s={output_width}x{output_height}:r={fps_filter}:d={out_dur + 1 / timeline_fps:.6f}{norm_tail(nfr)}[v{rendered_count}]"
            )
        elif b_moving and sw > 0 and sh > 0:
            # MOVING box (transform_keys): the placement below, recomputed every frame.
            tpad = f",tpad=stop_mode=clone:stop_duration={out_dur:.3f}" if is_freeze else ""
            ts_clip = float(clip.get("timeline_start") or 0)
            bx0, by0, bw0, bh0 = _pos_box(bpos)
            layer_lines, layer = _moving_video_layer(
                _movie_input(source_path, source_start) + ","
                f"trim=start={source_start:.4f}:end={source_end:.4f},"
                f"{_setpts0(sp)},fps={fps_filter}{tpad}{grade}",
                rendered_count, bkeys,
                (bx0 * output_width, by0 * output_height, bw0 * output_width, bh0 * output_height),
                sw, sh, output_width, output_height, fps_filter, out_dur,
                _frame_index(ts_clip, timeline_fps) / timeline_fps - ts_clip,
                tf=(b_scale, b_tx, b_ty), crop=(c_l, c_t, c_r, c_b))
            filters.extend(layer_lines)
            filters.append(f"color=c=black:s={output_width}x{output_height}:r={fps_filter}:d={out_dur + 1 / timeline_fps:.6f}[bg{rendered_count}]")
            filters.append(
                f"[bg{rendered_count}][{layer}]overlay=0:0:eof_action=repeat{_opacity_filter(clip, alpha=False)},format=yuv420p{base_shape}{norm_tail(nfr)}[v{rendered_count}]"
            )
        elif identity or sw <= 0 or sh <= 0:
            if metal is not None and not is_freeze and sw == output_width and sh == output_height:
                metal.camera_source(clip, source_path, source_start, source_end, output_width, output_height, 0, 0)
            # IDENTITY (or unknown source dims): exact current cover-crop string (byte-identical).
            _scale = f"scale={output_width}:{output_height}:force_original_aspect_ratio=increase,crop={output_width}:{output_height},setsar=1,fps={fps_filter}"
            if is_freeze:
                setpts = f"setpts=PTS-STARTPTS,{_scale},tpad=stop_mode=clone:stop_duration={out_dur:.3f}"
            else:
                _pad = f",tpad=stop_mode=clone:stop_duration={pad_needed:.3f}" if pad_needed > 0.02 else ""
                setpts = f"{_setpts0(sp)},{_scale}{drop}{_pad}"
            filters.append(
                _movie_input(source_path, source_start) + ","
                f"trim=start={source_start:.4f}:end={source_end:.4f},"
                f"{setpts}{grade}{_opacity_filter(clip, alpha=False)},format=yuv420p{base_shape}{norm_tail(nfr)}"
                f"[v{rendered_count}]"
            )
        else:
            # PLACEMENT (the preview's drawSource): scale the FULL source aspect-preserved to
            # cover the box × transform.scale, centre it on the box, pan by transform — then
            # keep only what lies inside the box (the preview clips to it), inside the crop
            # mask and on the canvas, and overlay that onto a black W×H canvas. A box larger
            # than the canvas (negative x/y) is a punch-in: the canvas windows its middle.
            # Placement (transform) uses the FULL source — crop does NOT change cover/scale.
            bxf, byf, bwf, bhf = _pos_box(bpos)
            bw = output_width if is_full_pos else max(2, round(bwf * output_width))
            bh = output_height if is_full_pos else max(2, round(bhf * output_height))
            bx = 0 if is_full_pos else round(bxf * output_width)
            by = 0 if is_full_pos else round(byf * output_height)
            cover = max(bw / sw, bh / sh)
            cw = max(2, round(sw * cover * b_scale))
            ch = max(2, round(sh * cover * b_scale))
            ox = round(bx + (bw - cw) / 2 + b_tx * output_width)
            oy = round(by + (bh - ch) / 2 + b_ty * output_height)
            # kept part of the scaled source, in its own pixels: crop ∩ box ∩ canvas
            kx0 = max(round(cw * c_l), bx - ox, -ox, 0)
            kx1 = min(cw - round(cw * c_r), bx + bw - ox, output_width - ox, cw)
            ky0 = max(round(ch * c_t), by - oy, -oy, 0)
            ky1 = min(ch - round(ch * c_b), by + bh - oy, output_height - oy, ch)
            tpad = ""
            if is_freeze:
                tpad = f",tpad=stop_mode=clone:stop_duration={out_dur:.3f}"
            elif pad_needed > 0.02:
                tpad = f",tpad=stop_mode=clone:stop_duration={pad_needed:.3f}"
            filters.append(f"color=c=black:s={output_width}x{output_height}:r={fps_filter}:d={out_dur + 1 / timeline_fps:.6f}[bg{rendered_count}]")
            if kx1 - kx0 < 2 or ky1 - ky0 < 2:
                # nothing of the picture is on the canvas
                filters.append(f"[bg{rendered_count}]format=yuv420p{base_shape}{norm_tail(nfr)}[v{rendered_count}]")
            else:
                if (metal is not None and not is_freeze and ox+kx0 == oy+ky0 == 0
                        and kx1-kx0 == output_width and ky1-ky0 == output_height):
                    metal.camera_source(clip, source_path, source_start, source_end, cw, ch, kx0, ky0)
                # 4:4:4 until the overlay: an odd crop / offset would otherwise shift the chroma a pixel
                crop_filt = "" if (kx0, ky0, kx1, ky1) == (0, 0, cw, ch) else f"format=yuv444p,crop={kx1 - kx0}:{ky1 - ky0}:{kx0}:{ky0}:exact=1,"
                filters.append(
                    _movie_input(source_path, source_start) + ","
                    f"trim=start={source_start:.4f}:end={source_end:.4f},"
                    f"{_setpts0(sp)},scale={cw}:{ch}:force_original_aspect_ratio=disable,setsar=1,fps={fps_filter}{drop},{crop_filt}setsar=1{tpad}{grade},format=yuv444p"
                    f"[src{rendered_count}]"
                )
                filters.append(
                    f"[bg{rendered_count}][src{rendered_count}]overlay={ox + kx0}:{oy + ky0}:eof_action=repeat:format=yuv444{_opacity_filter(clip, alpha=False)},format=yuv420p{base_shape}{norm_tail(nfr)}[v{rendered_count}]"
                )
        if not has_audio_track:
            if _meta_has_audio(metadata, source_path) and not clip.get("muted") and not is_freeze:
                try:
                    vol = float(clip.get("volume")) if clip.get("volume") is not None else 1.0
                except Exception:
                    vol = 1.0
                vol_filt = f",volume={vol:.3f}" if abs(vol - 1.0) > 1e-3 else ""
                filters.append(
                    _movie_input(source_path, a_ss, audio=True) + ","
                    f"atrim=start={a_ss:.4f}:end={a_se:.4f},"
                    f"asetpts=PTS-STARTPTS{_atempo(_clip_speed(clip))},aresample=48000,apad,atrim=duration={out_dur:.6f},{_to_stereo_filter(source_path)},aformat=channel_layouts=stereo{vol_filt}"
                    f"[a{rendered_count}]"
                )
            else:
                filters.append(
                    f"anullsrc=r=48000:cl=stereo,atrim=duration={out_dur:.6f},asetpts=PTS-STARTPTS"
                    f"[a{rendered_count}]"
                )
            concat_parts.extend([f"[v{rendered_count}]", f"[a{rendered_count}]"])
        else:
            concat_parts.append(f"[v{rendered_count}]")
        rendered_count += 1

    if rendered_count == 0:
        return None
    if metal is not None:
        metal.end_base(filters)

    if has_audio_track:
        # concat gives a one-frame clip no length (the next clip reuses its stamp), so every
        # overlay after it drifted a frame: the base is restamped on the frame grid right here.
        filters.append("".join(concat_parts) + f"concat=n={rendered_count}:v=1:a=0,settb=1/{fps_filter},setpts=N[vcat]")
        base_audio_out: str | None = None
    else:
        filters.append("".join(concat_parts) + f"concat=n={rendered_count}:v=1:a=1[vcat0][acat]")
        filters.append(f"[vcat0]settb=1/{fps_filter},setpts=N[vcat]")
        base_audio_out = "acat"
    video_out = "vcat"

    # --- regional blur / mosaic (one item), used by the z pass and the AI annotations ---
    def _apply_region_spec(bi: int | str, spec: dict[str, Any]) -> None:
        nonlocal video_out
        # SAM-tracked clip: blur follows the baked mask video (what the preview shows);
        # the static rectangle below stays the fallback when no mask covers the window
        eclip = spec.get("clip") if isinstance(spec.get("clip"), dict) else None
        bt = (eclip or {}).get("blur_track") if isinstance((eclip or {}).get("blur_track"), dict) else None
        if bt and bt.get("key"):
            mask_path = _blur_cache_dir(room_id) / f"{re.sub(r'[^0-9a-f]', '', str(bt['key']))[:16]}.mask.mp4"
            if mask_path.exists() and mask_path.stat().st_size > 0:
                masked = _blur_chain_masked(
                    video_out, bi, mask_path, bt, eclip, base_clips,
                    output_width, output_height, str(spec.get("style") or ""), timeline_fps)
                if masked:
                    filt, video_out = masked
                    filters.append(filt)
                    return
        x = max(0, min(output_width - 2, round(float(spec.get("x") or 0) * output_width)))
        y = max(0, min(output_height - 2, round(float(spec.get("y") or 0) * output_height)))
        w = max(2, min(output_width - x, round(float(spec.get("width") or 0) * output_width)))
        h = max(2, min(output_height - y, round(float(spec.get("height") or 0) * output_height)))
        start = max(0.0, float(spec.get("start") or 0))
        end = max(start + 0.01, float(spec.get("end") or (start + 0.5)))
        # 注目演出（マーカー/スポットライト/ズーム）: 静的矩形で適用（プレビュー同等）。
        # キーフレームは v1 では基準矩形にフォールバック。
        style_s = str(spec.get("style") or "").lower()
        if style_s in ("frame", "solid"):
            # 枠（強調の線）と塗り: 画面（region-effect.ts）と同じ形で描く。以前はここに来ず
            # ぼかしとして書き出され、画面で見た赤い枠・下線が書き出しでぼけていた（2026-12-13）
            filt, video_out = _box_chain(video_out, bi, x, y, w, h, output_width, output_height,
                                         start, end, style_s, eclip or {})
            filters.append(filt)
            return
        if style_s in ("marker", "spotlight", "zoom"):
            filt, video_out = _focus_chain(
                video_out, bi, x, y, w, h, output_width, output_height, start, end,
                style_s, timeline_fps,
                (eclip or {}).get("effect_strength"), (eclip or {}).get("effect_opacity"))
            filters.append(filt)
            return
        # キーフレーム（手動追従）: 位置＋サイズを区分線形で動かす。キーにw/hが
        # 無い旧形式は基準矩形のサイズで補完（region_at と同じ規則）
        kf: list[tuple[float, float, float, float, float]] = []
        if eclip and isinstance(eclip.get("region_keys"), list):
            ts0 = float(eclip.get("timeline_start") or 0)
            bw = float(spec.get("width") or 0.1)
            bh = float(spec.get("height") or 0.1)
            for k in eclip["region_keys"]:
                try:
                    kf.append((ts0 + float(k["t"]), float(k["x"]), float(k["y"]),
                               float(k.get("w", bw)), float(k.get("h", bh))))
                except (KeyError, TypeError, ValueError):
                    continue
            kf.sort(key=lambda p: p[0])
        if kf:
            ws = [k[3] for k in kf]
            hs = [k[4] for k in kf]
            if max(ws) - min(ws) < 1e-4 and max(hs) - min(hs) < 1e-4:
                # 固定サイズ: 従来の crop/overlay（軽い）。サイズはキーの値を優先
                kw = max(2, min(output_width, round(ws[0] * output_width)))
                kh = max(2, min(output_height, round(hs[0] * output_height)))
                xe = _kf_expr([(t, vx) for t, vx, _, _, _ in kf], output_width, output_width - kw)
                ye = _kf_expr([(t, vy) for t, _, vy, _, _ in kf], output_height, output_height - kh)
                filt, video_out = _blur_chain_kf(video_out, bi, xe, ye, kw, kh,
                                                 output_width, output_height, start, end,
                                                 str(spec.get("style") or ""))
            else:
                filt, video_out = _blur_chain_kf_sized(video_out, bi, kf,
                                                       output_width, output_height, start, end,
                                                       str(spec.get("style") or ""), timeline_fps)
        else:
            filt, video_out = _blur_chain(video_out, bi, x, y, w, h, start, end, str(spec.get("style") or ""))
        filters.append(filt)

    # Designed captions: burn the SAME HTML/CSS render the editor preview shows (via the
    # /caption-frame route, screenshotted to transparent PNGs) so preview == export.
    # Falls back to the libass .ass path — burned on top at the very end — if the
    # caption renderer is unavailable.
    cap_clips = [c for _zk, c in z_items if _zk == "cap"]
    cap_overlays: dict[int, dict[str, Any]] = {}
    cap_ass_fallback = False
    if cap_clips:
        try:
            render_caps = metal.captions if metal is not None else _render_caption_overlays
            _cap_rendered = render_caps(cap_clips, output_width, output_height, job_dir, timeline_fps)
            cap_overlays = {id(c): ov for c, ov in zip(cap_clips, _cap_rendered)}
        except Exception as exc:  # noqa: BLE001
            if metal is not None:
                raise
            logger.warning("designed caption overlay failed, falling back to .ass: %s", exc)
            cap_ass_fallback = True

    # --- the z pass: every non-base visual item in lane order (upper lane = in front).
    # A region effect processes exactly the composite BELOW its lane; a caption above
    # the topmost video keeps sitting above it — because that is its lane position. ---
    zn = 0
    for _zkind, clip in z_items:
        zn += 1
        layer_start = len(filters)
        if metal is not None and _zkind == "fx":
            metal.effect(clip)
            continue
        if _zkind == "fx":
            region = clip.get("region") if isinstance(clip.get("region"), dict) else {}
            _apply_region_spec(zn, {
                "x": region.get("x"), "y": region.get("y"),
                "width": region.get("width"), "height": region.get("height"),
                "start": clip.get("timeline_start"), "end": clip.get("timeline_end"),
                "style": clip.get("style"),
                "clip": clip,  # carries blur_track for the SAM-tracked export path
            })
            continue
        if _zkind == "cap":
            ov = cap_overlays.get(id(clip))
            if ov is None:
                continue  # renderer down — the .ass fallback burns it at the end
            ci = zn
            if metal is not None:
                metal.caption(clip, ov, ci)
                continue
            cs = float(ov["start"])
            ce = float(ov["end"])
            filters.append(_caption_source(ov, ci, half))
            filters.append(
                f"[{video_out}][capsrc{ci}]overlay=0:0:{_region_enable(cs - half, ce - half)}[vcap{ci}]"
            )
            video_out = f"vcap{ci}"
            continue
        oi = zn
        asset = assets.get(str(clip.get("asset_id") or ""))
        if asset and _asset_is_image_kind(asset):
            # STILL IMAGE overlay (logo etc.): loop the picture, CONTAIN-fit inside the
            # position box (aspect preserved, centered), alpha kept — preview parity.
            img_path = _asset_source_path(asset)
            pos = clip.get("position") if isinstance(clip.get("position"), dict) else {}
            iow = max(2, round(_box_num(pos, "width", 0.3) * output_width))
            ioh = max(2, round(_box_num(pos, "height", 0.15) * output_height))
            ipx = round(_box_num(pos, "x", 0.05) * output_width)
            ipy = round(_box_num(pos, "y", 0.05) * output_height)
            its = max(0.0, float(clip.get("timeline_start") or 0))
            ite = max(its + 0.05, float(clip.get("timeline_end") or (its + 3.0)))
            # Motion keys (pop-in etc.): the moving frames are drawn as a full-canvas PNG
            # sequence, the rest of the clip is the still at the last key's box.
            image_keys = metal.image_keys if metal is not None else _image_key_frames
            moving = image_keys(clip, img_path, its, ite, timeline_fps, output_width, output_height,
                                out_path.with_name(f"{out_path.stem}_keys{oi}"))
            if moving and moving[2] == 0:
                ipx, ipy = round(ipx + moving[3]["x"] * iow), round(ipy + moving[3]["y"] * ioh)
                iow, ioh = max(2, round(iow * moving[3]["w"])), max(2, round(ioh * moving[3]["h"]))
            elif moving:
                kdir, k_first, k_count, last = moving
                filters.append(
                    _movie_input(str(kdir / "%05d.png"), 0.0, fmt="image2")
                    + f",format=rgba{_grade_filter(clip)}{_opacity_filter(clip)},settb=AVTB,setpts=(N+{k_first}-0.5)/({fps_filter}*TB)[kimg{oi}]"
                )
                if metal is not None:
                    metal.layer(clip, filters[layer_start:], f"kimg{oi}", span=(k_first, k_first+k_count))
                filters.append(
                    f"[{video_out}][kimg{oi}]overlay=0:0:enable='gte(t\\,{(k_first - 0.5) / timeline_fps:.5f})"
                    f"*lt(t\\,{(k_first + k_count - 0.5) / timeline_fps:.5f})':eof_action=repeat[vkimg{oi}]"
                )
                video_out = f"vkimg{oi}"
                its = (k_first + k_count) / timeline_fps
                if k_first + k_count >= _frame_index(ite, timeline_fps):
                    continue
                ipx = round(ipx + last["x"] * iow)
                ipy = round(ipy + last["y"] * ioh)
                iow = max(2, round(iow * last["w"]))
                ioh = max(2, round(ioh * last["h"]))
            # One picture per output frame on the exact frame grid (half a frame early, like
            # every overlay here); the gate decides the first and last frame.
            k_a, k_b = _frame_index(its, timeline_fps), _frame_index(ite, timeline_fps)
            # crop = a mask on the placed picture (fractions of it), like the preview's drawSource
            _icl, _ict, _icr, _icb = _image_crop(clip)
            _icrop, _ix, _iy = "", f"{ipx}+({iow}-w)/2", f"{ipy}+({ioh}-h)/2"
            if _icl + _ict + _icr + _icb > 1e-4:
                _fw, _fh = 1.0 / (1 - _icl - _icr), 1.0 / (1 - _ict - _icb)
                _icrop = (f",crop=w='max(2\\,iw*{1 - _icl - _icr:.5f})':h='max(2\\,ih*{1 - _ict - _icb:.5f})'"
                          f":x='iw*{_icl:.5f}':y='ih*{_ict:.5f}'")
                _ix = f"{ipx}+({iow}-w*{_fw:.5f})/2+w*{_fw * _icl:.5f}"
                _iy = f"{ipy}+({ioh}-h*{_fh:.5f})/2+h*{_fh * _ict:.5f}"
            filters.append(
                f"{_movie_input(img_path, 0.0)},loop=loop=-1:size=1,trim=end_frame={max(1, k_b - k_a)},"
                f"settb=AVTB,setpts=(N+{k_a}-0.5)/({fps_filter}*TB),format=rgba,"
                f"scale=w={iow}:h={ioh}:force_original_aspect_ratio=decrease{_icrop}{_grade_filter(clip)}{_opacity_filter(clip)}[img{oi}]"
            )
            if metal is not None:
                metal.layer(clip, filters[-1:], f"img{oi}", span=(k_a, k_b), x=ipx, y=ipy,
                            boxW=iow, boxH=ioh, still=True)
            filters.append(
                f"[{video_out}][img{oi}]overlay=x={_ix}:y={_iy}"
                f":enable='gte(t\\,{(k_a - 0.5) / timeline_fps:.5f})*lt(t\\,{(k_b - 0.5) / timeline_fps:.5f})':eof_action=repeat[vimg{oi}]"
            )
            video_out = f"vimg{oi}"
            continue
        if not asset or asset.get("kind") != "video":
            continue
        source_path = _asset_source_path(asset)
        metadata = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else _probe_video(source_path)
        source_start, source_end, ov_dur, ov_src, ov_freeze = _clip_source_range(clip, metadata)
        # No box = the whole picture, as the editor preview draws it.
        pos = clip.get("position") if isinstance(clip.get("position"), dict) else {"x": 0, "y": 0, "width": 1, "height": 1}
        okeys = _clip_box_keys(clip)
        o_moving = bool(okeys) and _keys_move(okeys)
        if okeys and not o_moving:
            fx, fy, fw, fh = _keyed_box(_pos_box(pos), okeys[0])
            pos = {"x": fx, "y": fy, "width": fw, "height": fh}
        ow = max(2, round(float(pos.get("width") or 0.46) * output_width))
        oh = max(2, round(float(pos.get("height") or 0.145) * output_height))
        # No clamp: a wipe may sit partly/fully off-screen; ffmpeg overlay accepts negative
        # offsets and windows the overflow against the frame.
        px = round(float(pos.get("x") or 0) * output_width)
        py = round(float(pos.get("y") or 0) * output_height)
        # Manual per-edge crop = MASK: the wipe stays at its box size/position; we only cut the
        # trimmed strips away (cut edges reveal the main video behind). The picture does NOT move or
        # resize. Computed here (in box pixels), applied after the cover scale below. Mirrors the
        # native engine so the desktop preview and the export frame the wipe identically.
        _crop = clip.get("crop") if isinstance(clip.get("crop"), dict) else None
        _mask = None
        if _crop:
            _cl = max(0.0, min(0.9, float(_crop.get("left") or 0)))
            _cr = max(0.0, min(0.9, float(_crop.get("right") or 0)))
            _ct = max(0.0, min(0.9, float(_crop.get("top") or 0)))
            _cb = max(0.0, min(0.9, float(_crop.get("bottom") or 0)))
            if (_cl + _cr + _ct + _cb) > 1e-4:
                _ml = round(ow * _cl)
                _mt = round(oh * _ct)
                _mkw = max(2, ow - _ml - round(ow * _cr))
                _mkh = max(2, oh - _mt - round(oh * _cb))
                _mask = (_ml, _mt, _mkw, _mkh)
        ts = max(0.0, float(clip.get("timeline_start") or 0))
        te = max(ts + 0.05, float(clip.get("timeline_end") or (ts + ov_dur)))
        # --- pop-out effect (v4): composite the SAME cached bake the preview uses
        # (popout-cache/{key}.pv.mp4 = color track + alpha track) — alphamerge, apply the clip's
        # display transform, overlay. No re-matting at export; bakes on demand only if the cache
        # is missing (cleaned disk / legacy clip). Falls back to a plain wipe if the bake fails
        # (e.g. no person / no GPU). ---
        _popout = next((e for e in (clip.get("effects") or [])
                        if isinstance(e, dict) and e.get("type") == "popout"), None)
        if _popout:
            _pp = _popout.get("params") if isinstance(_popout.get("params"), dict) else {}
            # bake geometry = the CARD box captured at apply (params.box), NOT the display position
            _box_px = _popout_box_px(_pp.get("box") or clip.get("position"), output_width, output_height)
            if isinstance(_pp.get("bake_start"), (int, float)) and isinstance(_pp.get("bake_end"), (int, float)):
                _bs, _be = float(_pp["bake_start"]), float(_pp["bake_end"])
            else:
                _bs, _be = _popout_bake_range(asset, source_start, source_end)
            _intensity = str(_pp.get("intensity") or "mid")
            _shadow = _pp.get("shadow") is True  # default OFF (parity with the live look)
            _key = _popout_key(str(clip.get("asset_id") or ""), _bs, _be, _box_px,
                               output_width, output_height, _intensity, _shadow)
            _pv = _popout_cache_dir(room_id) / f"{_key}.pv.mp4"
            # >4KB, not >0: an interrupted bake leaves a tiny headerless stub (moov atom
            # missing) that movie= can't open — treat it as missing and re-bake over it
            if not (_pv.exists() and _pv.stat().st_size > 4096):
                try:
                    _popout_bake_sync(_asset_hires_path(asset), _pv, _box_px,
                                      output_width, output_height, _bs, _be,
                                      _intensity, _shadow, None)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("popout overlay failed for clip %s: %s — using plain wipe",
                                   clip.get("id"), exc)
                    _popout = None
            if _popout and _pv.exists() and _pv.stat().st_size > 4096:
                _off = max(0.0, source_start - _bs)
                _pdur = max(0.1, source_end - source_start)
                # the pv bake has 2 video tracks (color + alpha) — pull both from one movie=
                # source, trim each to the clip window, and alphamerge the pair. Index specs
                # (0+1), NOT "v:0+v:1": the option parser splits on ':' even when escaped.
                filters.append(
                    _movie_input(_pv, _off, streams="0+1") + f"[pvc{oi}][pva{oi}]"
                )
                filters.append(
                    f"[pvc{oi}]trim=start={_off:.3f}:end={_off + _pdur:.3f},setpts=PTS-STARTPTS[pvct{oi}]"
                )
                filters.append(
                    f"[pva{oi}]trim=start={_off:.3f}:end={_off + _pdur:.3f},setpts=PTS-STARTPTS[pvat{oi}]"
                )
                # display transform: the bake is full-canvas, so scale to the clip's box, cut the
                # per-edge crop strips in place (parity with the native videocrop), overlay at x/y
                _dis = clip.get("position") if isinstance(clip.get("position"), dict) else {}
                _dx = round(float(_dis.get("x") or 0) * output_width)
                _dy = round(float(_dis.get("y") or 0) * output_height)
                _dw = max(2, round(float(_dis.get("width") or 1) * output_width))
                _dh = max(2, round(float(_dis.get("height") or 1) * output_height))
                _chain = [f"[pvct{oi}][pvat{oi}]alphamerge"]
                if (_dw, _dh) != (output_width, output_height):
                    _chain.append(f"scale={_dw}:{_dh}")
                if _mask is not None:
                    _pl, _pt, _pkw, _pkh = (round(_dw * _cl), round(_dh * _ct),
                                            max(2, _dw - round(_dw * _cl) - round(_dw * _cr)),
                                            max(2, _dh - round(_dh * _ct) - round(_dh * _cb)))
                    _chain.append(f"crop={_pkw}:{_pkh}:{_pl}:{_pt}")
                    _dx, _dy = _dx + _pl, _dy + _pt
                _chain.append(f"setpts=PTS-STARTPTS+{ts - half:.5f}/TB")
                filters.append(",".join(_chain) + f"[pov{oi}]")
                filters.append(
                    f"[{video_out}][pov{oi}]overlay={_dx}:{_dy}:format=auto:"
                    f"enable='gte(t\\,{ts - half:.5f})*lt(t\\,{te - half:.5f})'[vov{oi}]"
                )
                video_out = f"vov{oi}"
                continue
        ov_sp = 1.0 if ov_freeze else _clip_speed(clip)
        ov_pad = 0.0 if ov_freeze else max(0.0, ov_dur - ov_src / ov_sp)
        if ov_freeze:
            ov_pre = f"setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={ov_dur:.3f},"
        else:
            ov_pre = _setpts0(ov_sp) + "," + (f"tpad=stop_mode=clone:stop_duration={ov_pad:.3f}," if ov_pad > 0.02 else "")
        # Wipe shape: clip the PiP to a circle / rounded frame via a transparent alpha mask.
        # the cut sits on what shows: the box after the crop mask (the preview's rule)
        shape_filt = _shape_cut_filter(clip.get("shape"), _mask[2] if _mask else ow, _mask[3] if _mask else oh, alpha=True)
        # COVER by default: keep the source's aspect ratio (fill the box, crop the overflow) instead
        # of stretching it to the box's width AND height independently — the latter squished a 9:16
        # wipe into a 0.4×0.3 box (the "潰れ" bug). fit=="stretch" opts back into free-deform.
        if str(clip.get("fit") or "cover") == "stretch":
            _scale = f"scale={ow}:{oh}"
        else:
            _scale = f"scale={ow}:{oh}:force_original_aspect_ratio=increase,crop={ow}:{oh}"
        # MASK: cut the trimmed strips off the covered (and shaped) box; the kept pixels keep their
        # place, and the overlay origin shifts by the trimmed left/top so nothing moves or resizes.
        if _mask:
            _ml, _mt, _mkw, _mkh = _mask
            _maskcrop = f",crop={_mkw}:{_mkh}:{_ml}:{_mt}"
            _mx, _my = px + _ml, py + _mt
        else:
            _maskcrop = ""
            _mx, _my = px, py
        # Frame k shows source frame round((source_start + k/fps - ts) * fps): keep frames from the
        # first one needed and place each half a frame early (overlay takes the latest frame <= t).
        ov_offset = ts - half
        if not ov_freeze:
            s_first = max(0, round((source_start + _frame_index(ts, timeline_fps) / timeline_fps - ts) * timeline_fps))
            ov_offset = ts + s_first / timeline_fps - source_start - half
            source_start = max(0.0, (s_first - 0.5) / timeline_fps)
        sw_o = float(metadata.get("width") or 0)
        sh_o = float(metadata.get("height") or 0)
        if o_moving and sw_o > 0 and sh_o > 0:
            # MOVING box (transform_keys): a full-canvas layer drawn in its own time (frame j =
            # timeline frame k_a + j), moved onto the timeline and gated like any overlay.
            # (A circle/rounded shape is not drawn on a moving box.)
            k_a, k_b = _frame_index(ts, timeline_fps), _frame_index(te, timeline_fps)
            t0 = (k_a - 0.5) / timeline_fps
            # Layer frame j is drawn at layer time j/F and stands for timeline frame k_a + j, so a
            # source frame placed at timeline time P sits at P - k_a/F in layer time (the same
            # "latest frame <= t" rule as the plain overlay). Shifting by t0 instead put every frame
            # half a frame late: when the source's frames are off the timeline grid (a 25/24 fps
            # clip, or a start between frames) frame 0 of the layer had nothing yet and the lane
            # beneath flashed through (2026-11-16, found swapping Envato originals into X固定ポスト).
            layer_lines, layer = _moving_video_layer(
                _movie_input(source_path, source_start) + ","
                f"trim=start={source_start:.4f}:end={source_end:.4f},"
                f"{ov_pre.rstrip(',')}{_grade_filter(clip)},setpts=PTS-STARTPTS{ov_offset - k_a / timeline_fps:+.5f}/TB",
                f"o{oi}", okeys, (_pos_box(pos)[0] * output_width, _pos_box(pos)[1] * output_height,
                                  _pos_box(pos)[2] * output_width, _pos_box(pos)[3] * output_height),
                sw_o, sh_o, output_width, output_height, fps_filter, max(1, k_b - k_a) / timeline_fps,
                k_a / timeline_fps - ts,
                crop=(_cl, _ct, _cr, _cb) if _mask else (0.0, 0.0, 0.0, 0.0),
                stretch=str(clip.get("fit") or "cover") == "stretch")
            filters.extend(layer_lines)
            filters.append(f"[{layer}]setpts=PTS{t0:+.5f}/TB{_opacity_filter(clip)}[ovm{oi}]")
            if metal is not None:
                metal.layer(clip, filters[layer_start:], f"ovm{oi}")
            filters.append(
                f"[{video_out}][ovm{oi}]overlay=0:0:enable='gte(t\\,{ts - half:.5f})*lt(t\\,{te - half:.5f})'[vov{oi}]"
            )
            video_out = f"vov{oi}"
            continue
        # An odd x/y (a box hanging off the left/top edge, a punch-in) would be rounded to an
        # even pixel by a 4:2:0 overlay, moving the picture a pixel: place it in 4:4:4 then.
        _odd = (_mx % 2 or _my % 2) and not shape_filt
        _ov_fmt = "yuv444p" if _odd else "yuv420p"
        if _asset_has_alpha(asset):
            # a transparent video (text / diagram over nothing): keep its alpha to the overlay
            _ov_fmt = "yuva444p" if _odd else "yuva420p"
        _ov_mode, _ov_back = (":format=yuv444", ",format=yuv420p") if _odd else ("", "")
        filters.append(
            _movie_input(source_path, source_start) + ","
            f"trim=start={source_start:.4f}:end={source_end:.4f},"
            f"{ov_pre}"
            f"{_scale},setsar=1,setpts=PTS-STARTPTS+{ov_offset:.5f}/TB{_grade_filter(clip)},format={_ov_fmt}"
            f"{_maskcrop}"
            f"{shape_filt}"
            f"{_opacity_filter(clip) if not _BLEND_MODES.get(str(clip.get('blend') or '')) else ''}"
            f"[ov{oi}]"
        )
        _bm = _BLEND_MODES.get(str(clip.get("blend") or ""))
        if _bm and not shape_filt:
            # Blend mode (light leaks, film burns, particles on black): the clip becomes a
            # full-canvas layer (black — or white for multiply — outside its box and before it
            # starts) and is mixed with what is below in RGB, like the preview's
            # globalCompositeOperation.
            _bg = "white" if _bm in ("multiply",) else "black"
            _pl, _pt = max(0, _mx), max(0, _my)
            filters.append(
                f"[ov{oi}]format=gbrp,crop=w='min(iw\\,{output_width}-{_pl})':h='min(ih\\,{output_height}-{_pt})':x=0:y=0,"
                f"pad={output_width}:{output_height}:{_pl}:{_pt}:color={_bg},setpts=PTS-STARTPTS,"
                # whole frames of padding up to the clip's first frame, then half a frame early
                # (the rule every layer here follows: a frame shows the latest picture <= t)
                f"tpad=start={max(0, math.ceil(ov_offset * timeline_fps - 1e-6))}:start_mode=add:color={_bg},"
                f"setpts=PTS-{half:.5f}/TB[ovb{oi}]"
            )
            filters.append(f"[{video_out}]format=gbrp[ovm{oi}]")
            filters.append(
                f"[ovm{oi}][ovb{oi}]blend=all_mode={_bm}:shortest=0:repeatlast=1:"
                f"enable='gte(t\\,{ts - half:.5f})*lt(t\\,{te - half:.5f})',format=yuv420p[vov{oi}]"
            )
            video_out = f"vov{oi}"
            continue
        if metal is not None:
            metal.layer(clip, filters[layer_start:], f"ov{oi}", x=_mx, y=_my, odd=bool(_odd))
        filters.append(
            f"[{video_out}][ov{oi}]overlay={_mx}:{_my}{_ov_mode}:enable='gte(t\\,{ts - half:.5f})*lt(t\\,{te - half:.5f})'{_ov_back}[vov{oi}]"
        )
        video_out = f"vov{oi}"

    if metal is not None:
        return rendered_count, output_width, output_height
    if cap_clips and not cap_ass_fallback:
        # rgba caption overlays intermix with yuv layers — settle the final pix_fmt once
        filters.append(f"[{video_out}]format=yuv420p[vcapf]")
        video_out = "vcapf"

    # legacy AI blur annotations carry no lane — they keep applying ON TOP of everything
    # (privacy masks must cover whatever composites above the base, too)
    for _ai, annotation in enumerate(_blur_annotations(instruction), start=1):
        data = annotation.get("data") or {}
        _apply_region_spec(f"an{_ai}", {
            "x": data.get("x"), "y": data.get("y"), "width": data.get("width"), "height": data.get("height"),
            "start": annotation.get("start"), "end": annotation.get("end"),
            "style": data.get("blur_style") or data.get("style"),
        })

    if cap_clips and cap_ass_fallback:
        ass_path = job_dir / f"{job_id}_captions.ass"
        _write_caption_ass(
            ass_path,
            sorted(cap_clips, key=lambda c: float(c.get("timeline_start") or 0)),
            output_width,
            output_height,
        )
        escaped_ass = str(ass_path).replace("\\", "/").replace(":", "\\:")
        filters.append(f"[{video_out}]subtitles='{escaped_ass}'[vcap]")
        video_out = "vcap"

    # --- audio: when an audio track exists, mix its clips (replaces base clip audio) ---
    audio_out = base_audio_out
    if has_audio_track:
        audio_labels: list[str] = []
        for clip in audio_clips:
            asset = assets.get(str(clip.get("asset_id") or ""))
            if not asset or asset.get("kind") not in {"video", "audio"}:
                continue
            source_path = _asset_source_path(asset)
            metadata = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else _probe_video(source_path)
            if not _meta_has_audio(metadata, source_path):
                continue
            source_start, source_end, _dur, _src, au_freeze = _clip_source_range(clip, metadata)
            if au_freeze:
                continue
            ts_ms = max(0, round(float(clip.get("timeline_start") or 0) * 1000))
            label = f"au{len(audio_labels)}"
            try:
                avol = float(clip.get("volume")) if clip.get("volume") is not None else 1.0
            except Exception:
                avol = 1.0
            avol_filt = f",volume={avol:.3f}" if abs(avol - 1.0) > 1e-3 else ""
            filters.append(
                _movie_input(source_path, source_start, audio=True) + ","
                f"atrim=start={source_start:.3f}:end={source_end:.3f},"
                f"asetpts=PTS-STARTPTS{_atempo(_clip_speed(clip))},aresample=48000,{_to_stereo_filter(source_path)},aformat=channel_layouts=stereo{avol_filt},adelay={ts_ms}|{ts_ms}"
                f"[{label}]"
            )
            audio_labels.append(label)
        if len(audio_labels) == 1:
            audio_out = audio_labels[0]
        elif len(audio_labels) > 1:
            filters.append("".join(f"[{l}]" for l in audio_labels) + f"amix=inputs={len(audio_labels)}:duration=longest:normalize=0[aout]")
            audio_out = "aout"
        else:
            audio_out = None

    creationflags = 0
    if hasattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS"):
        creationflags = subprocess.BELOW_NORMAL_PRIORITY_CLASS  # type: ignore[attr-defined]
    elif hasattr(subprocess, "CREATE_NO_WINDOW"):
        creationflags = subprocess.CREATE_NO_WINDOW

    # Output frame n is timeline frame n: restamp on the exact grid so the muxer's constant-rate
    # conversion has nothing to drop or repeat (a stamp a hair early or late moved a cut by a frame).
    # One output format whatever the layers were (an RGBA overlay otherwise turns a window into
    # full-range yuvj420p, and joined windows of both kinds play back with the wrong brightness).
    # An overlay extending to the boundary can repeat the final base frame.
    # Each joined segment owns exactly its window's number of frames.
    segment_trim = ""
    if segment:
        frames = _frame_index(float(sequence["duration"]), timeline_fps)
        segment_trim = f"tpad=stop_mode=clone:stop=-1,trim=end_frame={frames},"
    filters.append(f"[{video_out}]{segment_trim}scale=out_range=tv,format=yuv420p,settb=1/{fps_filter},setpts=N[vgrid]")
    video_out = "vgrid"
    # Cover tiny edit gaps with the previous *composited* frame. Extending
    # the raw camera clip can reveal pixels beyond a privacy mask's end.
    if segment:
        for i, clip in enumerate(base_clips):
            if clip.get("_hold_previous"):
                first = _frame_index(clip["timeline_start"], timeline_fps)
                last = _frame_index(clip["timeline_end"], timeline_fps) - 1
                if first > 0:
                    filters.append(f"[{video_out}]split[main{i}][ref{i}];"
                                   f"[main{i}][ref{i}]freezeframes=first={first}:last={last}:replace={first-1}[held{i}]")
                    video_out = f"held{i}"
    maps = ["-map", f"[{video_out}]"]
    audio_args = ["-an"]
    if audio_out:
        maps += ["-map", f"[{audio_out}]"]
        audio_args = ["-c:a", "aac", "-b:a", "128k"]

    # Pass the filtergraph via a SCRIPT FILE, not the command line: with hundreds of clips the
    # graph is tens of KB and a single -filter_complex arg blows past Windows' command-line limit
    # (surfaces as WinError 206 "filename or extension too long").
    fg_path = out_path.with_suffix(".filtergraph.txt")
    fg_path.write_text(";".join(filters), encoding="utf-8")
    if segment:
        command += ["-filter_complex_threads", str(max(1, min(3, (os.cpu_count() or 4) // 4)))]
    command += [*_filter_script_args(command[0], fg_path), *maps]
    if still:
        subprocess.run([*command, "-frames:v", "1", "-update", "1", str(out_path)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                       creationflags=creationflags, check=True, timeout=_PASS_STILL_TIMEOUT)
    else:
        # Range parts keep one configuration; whole exports choose once per job.
        auto = hardware is None and not segment
        if auto:
            hardware = _use_videotoolbox(output_width, output_height)
        tail = ["-pix_fmt", "yuv420p", *audio_args,
                *([] if segment else ["-movflags", "+faststart"]), str(out_path)]
        timeout = max(900.0, 40.0 * _sequence_span(sequence))
        try:
            codec = _VT_H264 if hardware else _CPU_H264
            _run_picture_export([*command, *codec, *tail], out_path, creationflags, timeout)
        except subprocess.CalledProcessError:
            if not (auto and hardware):
                raise
            _run_picture_export([*command, *_CPU_H264, *tail], out_path, creationflags, timeout)
    return rendered_count, output_width, output_height


_PASS_STILL_TIMEOUT = 120.0


def _sequence_span(sequence: dict[str, Any]) -> float:
    """Seconds the sequence lasts (its duration, else its latest clip end)."""
    try:
        dur = float(sequence.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    for track in sequence.get("tracks") or []:
        for clip in (track.get("clips") or []) if isinstance(track, dict) else []:
            try:
                dur = max(dur, float(clip.get("timeline_end") or 0))
            except (TypeError, ValueError, AttributeError):
                continue
    return dur


def _requested_ranges(instruction: dict[str, Any]) -> list[tuple[float, float]]:
    """Timeline ranges to export instead of the whole sequence: export_ranges [[a,b],...]
    (selected clips) or the editor's in/out export_range [a,b]. Same reading as the native path."""
    out: list[tuple[float, float]] = []
    rngs = instruction.get("export_ranges")
    if not (isinstance(rngs, list) and rngs):
        rng = instruction.get("export_range")
        rngs = [rng] if isinstance(rng, list) and len(rng) == 2 else []
    for r in rngs:
        try:
            r0, r1 = float(r[0]), float(r[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if 0 <= r0 < r1:
            out.append((r0, r1))
    return out


def _render_sequence_job(room_id: str, job_id: str, content_id: str, instruction: dict[str, Any], job_dir: Path) -> dict[str, Any] | None:
    # HARD GUARD: every caller lands on the preview-parity native exporter whenever it
    # is applicable — Dan once imported this function directly (bypassing the jobs API
    # and the skill rule) and spent hours on the legacy filtergraph producing a
    # preview-mismatched video. The legacy renderer below survives ONLY as the
    # fallback for non-9:16 timelines or machines without the native exe.
    instruction = _box_form_instruction(room_id, instruction)
    native = _native_export_job(room_id, job_id, content_id, instruction, job_dir)
    if native:
        return native
    timeline = instruction.get("timeline") if isinstance(instruction.get("timeline"), dict) else {}
    sequence = timeline.get("sequence") if isinstance(timeline, dict) else None
    if not isinstance(sequence, dict):
        return None
    out_path = job_dir / f"{job_id}_sequence.mp4"
    ranges = _requested_ranges(instruction)
    engine = "ffmpeg"
    passed = None
    if not ranges and sys.platform == "darwin":
        from app.services.metal_export import try_render
        passed = try_render(room_id, job_id, instruction, job_dir, out_path)
        if passed:
            engine = "metal"
    if ranges:
        from app.services.sequence_window import render_ranges
        passed = render_ranges(room_id, job_id, instruction, job_dir, out_path, ranges)
    elif not passed:
        windows = _export_windows(sequence, instruction)
        base, _ = _sequence_z_items(sequence)
        fps = _sequence_frame_rate(sequence)
        _, _, continuous = _base_frames(base, fps)
        if len(windows) > 1 or (base and windows and not continuous and not os.environ.get("DAN_EXPORT_SINGLE_PASS")):
            passed = _render_sequence_chunked(room_id, job_id, instruction, job_dir, out_path, windows)
        else:
            passed = _render_sequence_pass(room_id, job_id, instruction, job_dir, out_path)
    if not passed:
        return None
    rendered_count, output_width, output_height = passed

    # Privacy: bake in screen-recording blur (credentials/sensitive text) as a post-pass on the
    # final video, if the content has it enabled. Reads the authoritative stored spec.
    # Its times are whole-timeline times, so a range export (cut and moved to 0) skips it.
    try:
        _content = None if ranges else next((c for c in _read_contents(room_id) if c.get("id") == content_id), None)
        _tl = (_content or {}).get("timeline") or {}
        # spec can live on the timeline (set directly) OR on the assembled sequence (Dan-driven).
        _sb = _tl.get("screen_blur") or (_tl.get("sequence") or {}).get("screen_blur")
        if isinstance(_sb, dict) and _sb.get("enabled"):
            _apply_screen_blur(out_path, _sb, job_dir)
        # manual TRACKED blur boxes the human drew on the timeline (follow the region per-frame).
        _anns = _tl.get("annotations") or []
        if any(isinstance(a, dict) and a.get("intent") == "blur" and (a.get("data") or {}).get("track") for a in _anns):
            _apply_tracked_blur(out_path, _anns, job_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("screen blur post-pass skipped: %s", exc)

    if instruction.get("no_register"):
        return {"output_path": str(out_path), "render_engine": engine,
                "render_size": f"{output_width}x{output_height}"}
    output_asset = _add_generated_video_asset(
        room_id,
        out_path,
        filename=f"draft_{content_id[:8]}_{job_id[:8]}.mp4",
    )
    _attach_output_asset(room_id, content_id, job_id, output_asset, out_path, kind="sequence_render")
    return {
        "output_asset_id": output_asset["id"],
        "output_path": str(out_path),
        "output_url": output_asset.get("proxy_url"),
        "rendered_clip_count": rendered_count,
        "render_engine": engine,
        "render_size": f"{output_width}x{output_height}",
    }


def _render_blur_job(room_id: str, job_id: str, content_id: str, instruction: dict[str, Any], job_dir: Path) -> dict[str, Any] | None:
    blur_items = _blur_annotations(instruction)
    if not blur_items:
        return None

    source_asset = _source_asset_for_job(room_id, instruction.get("asset_ids") or [])
    if not source_asset:
        raise RuntimeError("No source video asset found for blur render")

    source_value = source_asset.get("proxy_path") or source_asset.get("local_path")
    if not source_value:
        raise RuntimeError("Source video asset has no local path")
    source_path = Path(source_value).resolve()
    if not source_path.exists():
        raise RuntimeError(f"Source video not found: {source_path}")

    metadata = _probe_video(source_path)
    width = int(metadata.get("width") or 0)
    height = int(metadata.get("height") or 0)
    if width <= 0 or height <= 0:
        probed = _probe_video(source_path)
        width = int(probed.get("width") or 0)
        height = int(probed.get("height") or 0)
        metadata = probed
    if width <= 0 or height <= 0:
        raise RuntimeError("Could not determine source video dimensions")

    out_path = job_dir / f"{job_id}_blur.mp4"
    filters: list[str] = ["[0:v]format=yuv420p[v0]"]
    last = "v0"
    for index, annotation in enumerate(blur_items, start=1):
        data = annotation.get("data") or {}
        x = max(0, min(width - 2, round(float(data.get("x") or 0) * width)))
        y = max(0, min(height - 2, round(float(data.get("y") or 0) * height)))
        w = max(2, min(width - x, round(float(data.get("width") or 0) * width)))
        h = max(2, min(height - y, round(float(data.get("height") or 0) * height)))
        start = max(0.0, float(annotation.get("start") or 0))
        end = max(start + 0.01, float(annotation.get("end") or (start + 0.5)))
        filters.append(
            f"[{last}]split[base{index}][crop{index}src];"
            f"[crop{index}src]crop={w}:{h}:{x}:{y},boxblur=18:2[blur{index}];"
            f"[base{index}][blur{index}]overlay={x}:{y}:enable='gte(t\\,{start:.3f})*lt(t\\,{end:.3f})'[v{index}]"
        )
        last = f"v{index}"

    filter_complex = ";".join(filters)
    creationflags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    subprocess.run(
        [
            _ffmpeg(),
            "-y",
            "-i",
            str(source_path),
            "-filter_complex",
            filter_complex,
            "-map",
            f"[{last}]",
            "-map",
            "0:a?",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(out_path),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=creationflags,
        check=True,
    )

    output_asset = _add_generated_video_asset(
        room_id,
        out_path,
        filename=f"{Path(source_path).stem}_blur_{job_id[:8]}.mp4",
    )
    _attach_output_asset(room_id, content_id, job_id, output_asset, out_path, kind="blur_render")
    return {
        "output_asset_id": output_asset["id"],
        "output_path": str(out_path),
        "output_url": output_asset.get("proxy_url"),
        "rendered_blur_count": len(blur_items),
    }


def _extract_json_object(text: str) -> dict[str, Any] | None:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        value = json.loads(cleaned)
        return value if isinstance(value, dict) else None
    except Exception:
        pass

    start = cleaned.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(cleaned)):
        ch = cleaned[index]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    value = json.loads(cleaned[start:index + 1])
                    return value if isinstance(value, dict) else None
                except Exception:
                    return None
    return None


def _job_events_path(room_id: str, job_id: str) -> Path:
    return _room_dir(room_id) / "jobs" / job_id / "events.jsonl"


def _append_job_event(room_id: str, job_id: str, event: dict[str, Any]) -> None:
    try:
        path = _job_events_path(room_id, job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            **event,
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except Exception:
        pass


PRODUCTION_ANALYSIS_PROMPT = (
    "この動画を、動画編集者が使うための『編集用メモ』として分析してください。\n"
    "必ず mm:ss のタイムスタンプ付きで、以下を出力してください:\n\n"
    "1. シーン分割（タイムスタンプ範囲つき）: 各区間が『人物が喋る(トーキングヘッド)』か"
    "『画面操作/デモ』か『その他』かを明記。どこで切り替わるかが分かるように。\n"
    "2. 発話の書き起こし（タイムスタンプつき）: 実際に喋っている言葉をそのまま。言い直し・"
    "フィラー(えー/あの等)・不要な無音/間は [無音] のように明示。\n"
    "3. 画面操作の手順（操作デモ区間）: 何の画面で何を操作しているかを時系列で。\n"
    "4. 画面に映る固有名詞・個人情報・入力値など、ぼかすべき可能性がある要素の位置と時刻。\n"
    "推測は推測と明記。日本語で、簡潔かつ具体的に。"
)

# Cap per-asset analysis injected into the edit prompt (full text is cached on the asset).
_EDIT_ANALYSIS_INJECT_LIMIT = 4500


async def _analyze_assets_for_edit(room_id: str, source_assets: list[dict[str, Any]]) -> dict[str, str]:
    """Give Dan 'eyes': run Gemini multimodal analysis on each video asset and return
    {asset_id: analysis_text}. Results are cached on the asset metadata so repeat jobs
    on the same footage do not re-pay the upload+analysis cost. Analyzes the proxy
    (light) rather than the original (often multi-GB)."""
    from app.services.video_analyzer import analyze_video

    assets = _read_assets(room_id)
    by_id = {str(a.get("id")): a for a in assets if a.get("id")}
    results: dict[str, str] = {}
    dirty = False
    touched: set[str] = set()
    for asset in source_assets:
        if not isinstance(asset, dict) or asset.get("kind") != "video":
            continue
        aid = str(asset.get("id") or "")
        if not aid:
            continue
        src = asset.get("proxy_path") or asset.get("local_path")
        if not src or not Path(src).exists():
            continue
        live = by_id.get(aid)
        meta = (live.get("metadata") if live and isinstance(live.get("metadata"), dict) else {}) or {}
        if meta.get("edit_analysis") and meta.get("edit_analysis_src") == str(src):
            results[aid] = meta["edit_analysis"]
            continue
        text = await analyze_video(str(src), prompt=PRODUCTION_ANALYSIS_PROMPT)
        if text:
            results[aid] = text
            if live is not None:
                meta = dict(meta)
                meta["edit_analysis"] = text
                meta["edit_analysis_src"] = str(src)
                live["metadata"] = meta
                dirty = True
                touched.add(aid)
    if dirty:
        _merge_asset_meta(room_id, assets, touched, ("edit_analysis", "edit_analysis_src"))
    return results


def _build_dan_timeline(
    room_id: str,
    user_id: str,
    job_id: str,
    instruction: dict[str, Any],
    instruction_path: Path,
    output_path: Path,
    render_path: Path,
) -> dict[str, Any] | None:
    source_assets = [
        {
            "id": asset.get("id"),
            "kind": asset.get("kind"),
            "filename": asset.get("filename"),
            "local_path": asset.get("local_path"),
            "proxy_path": asset.get("proxy_path"),
            "source_type": asset.get("source_type"),
            "metadata": asset.get("metadata"),
        }
        for asset in (instruction.get("source_assets") or [])
        if isinstance(asset, dict)
    ]
    timeline = instruction.get("timeline") if isinstance(instruction.get("timeline"), dict) else {}

    # Give Dan "eyes": Gemini multimodal read of each clip (timestamped transcript,
    # talking-head vs screen-operation segmentation, blur candidates). This is the
    # semantic layer that chat-Dan gets and the production tab previously lacked.
    analyses: dict[str, str] = {}
    try:
        analyses = asyncio.run(_analyze_assets_for_edit(room_id, source_assets))
    except Exception:
        analyses = {}
    if analyses:
        _append_job_event(room_id, job_id, {"type": "status", "text": f"映像分析(Gemini)完了: {len(analyses)}本"})
    analysis_parts = []
    for asset in source_assets:
        aid = str(asset.get("id") or "")
        if aid in analyses:
            text = analyses[aid]
            if len(text) > _EDIT_ANALYSIS_INJECT_LIMIT:
                text = text[:_EDIT_ANALYSIS_INJECT_LIMIT] + "\n...(以下略・全文はアセットにキャッシュ済)"
            analysis_parts.append(f"### asset {aid} ({asset.get('filename') or ''})\n{text}")
    analysis_block = "\n\n".join(analysis_parts) if analysis_parts else "(映像分析なし。ffprobe/フレーム抽出で自分で把握すること)"
    audio_check = PROJECT_ROOT / "scripts" / "dan_audio_check.py"
    try:
        edit_policy = (PROJECT_ROOT / ".claude" / "skills" / "post-production" / "edit_policy.md").read_text(encoding="utf-8")
    except Exception:
        edit_policy = ""

    prompt = f"""
You are DAN, the editor inside the production workspace. Your deliverable is a FINISHED, RENDERED video — not a plan.

Do not treat this as a template-filling task. Inspect the selected assets, reason about the footage, and use your video / post-production skills and the command line (ffmpeg) to actually cut, composite, caption, blur, and finish the video yourself — exactly as you would when a user asks you to make a video in normal chat. The same quality bar applies. A JSON plan without a rendered video is a FAILURE.

Read the full job instruction (brief, blur annotations, audio policy, format) here:
{instruction_path}

PRIMARY DELIVERABLE — render the finished video to this exact path:
{render_path}

RENDER EXECUTION (critical): Run ffmpeg in the FOREGROUND and wait for each call to finish. Do NOT start the render as a background/detached process and then poll for it (do not background it and wait via Monitor) — when your turn ends, detached child processes are killed and the output is lost. If you build the video in segments, run each ffmpeg call in the foreground, then concat to {render_path} as the final foreground step. Keep each ffmpeg call reasonably fast: prefer the proxy files, and if you need ranges deep inside a long source, cut those ranges to short intermediates first instead of re-seeking the full file repeatedly. Before you finish, confirm with ffprobe that {render_path} exists and has the expected duration.

EDITING POLICY (必読 — これに従って編集する。合格基準は「短さ」や clean=true ではなく、人間が手で詰めた時の自然さ):
{edit_policy}

How to work:
1. A Gemini analysis of each clip (timestamped transcript, scene segmentation = talking-head vs screen-operation, and blur candidates) is provided below under "映像分析(Gemini)". Use it as your PRIMARY source for what is said, what happens, and when — this is how you decide caption wording, which 言い直し takes to drop, and when to switch to the wipe/screen composition. Follow the EDITING POLICY: cut ONLY restatements, keep full sentences with a 0.3-0.5s breath, never clip sentence ends, keep filler. Gemini's timestamps are only mm:ss-coarse, so for FRAME-ACCURATE cut points run the audio analysis tool on the talking-head source clip:
   python "{audio_check}" "<clip path>"
   It writes a word-timestamped transcript plus `dead_air` and `restatements`. Use the word timestamps to set out-points at SENTENCE boundaries (last word end + breath), not at the nearest silence. Drop only the earlier of a restatement pair. Then confirm with ffprobe / frame extraction. Do not guess from metadata alone.
1b. SCREEN MAP (for any screen-recording asset): BEFORE building, make a contact sheet — extract frames every ~5-10s and montage them into one image, then Read it — to map the full operation flow. Per EDITING POLICY §2, show the operation from the very start (app launch / home screen) through completion; never start mid-flow or skip steps like opening the app or selecting the photo.
2. Execute real edits with ffmpeg: trim/cut, multi-clip concat, picture-in-picture / wipe (overlay one camera as a small window over another), captions/telop, audio replacement (e.g. use only the main-camera audio), and blur/mosaic. Every requirement in the brief (PiP/wipe, blur regions, audio source, no-cut sections, caption-free sections) must be honored in the actual rendered pixels — not just described.
3. Honor the requested blur style. If the brief asks for a soft/blended mosaic that follows a moving region, do that; do not settle for a single static hard box if the brief forbids it.
4. VISUAL SELF-VERIFY: extract several frames from {render_path} (intro, each PiP/operation section, each blur section) and confirm the wipe, captions, and blur are actually present and correct. If anything is wrong, fix it and re-render. Never hand off a video you have not visually checked.
4b. AUDIO SELF-VERIFY (do not skip — this is your "ears"): after rendering, run
   python "{audio_check}" "{render_path}"
   Use it to catch problems, but follow the EDITING POLICY — do NOT just chase clean=true (it over-cuts):
   - `restatements`: remove the earlier duplicate take only (keep the later, complete one).
   - `dead_air` BETWEEN sentences: compress to a natural beat (~0.3s) — do NOT delete it entirely.
   - Never clip a sentence end: if a cut lands before the final word/particle finishes, move the out-point later and keep a 0.3-0.5s breath. Keep filler (えー/あの).
   - Confirm necessary content survived: the full operation flow (from app launch) and every required step must still be present. If a step is missing, you cut too much — restore it.
   When you remove a span, cut video AND audio together, re-render, and re-check. Stop when the pacing is natural per the policy — not when a metric hits zero. A frame can look perfect while the pacing is wrong, so this audio pass plus the policy checks are how you judge it.
5. Use the proxy_path files for fast iteration; use the local_path originals when you need full resolution for the final render.

AFTER the video at {render_path} exists and you have verified it, write a production-state JSON that DESCRIBES the edit you actually rendered (so the user can fine-tune it on the timeline) here:
{output_path}

The JSON must be one object whose tracks/clips/captions/annotations match the video you rendered. Preserve the user's brief and source_asset_ids. Use any extra fields you need; the UI will preserve unknown fields. This JSON is a description of finished work, not the goal.

Shape to match (so the timeline editor can read it):
{{
  "brief": string,
  "workflow_preset": string,
  "format": string,
  "source_asset_ids": string[],
  "annotations": [
    {{"id": string, "kind": "rect"|"freehand"|"marker"|"note", "intent": "blur"|"replace"|"comment"|string, "start": number, "end": number, "data": object, "note": string}}
  ],
  "sequence": {{
    "version": 1,
    "format": string,
    "duration": number,
    "tracks": [
      {{"id": "video_1", "type": "video", "label": "Main video", "clips": [
        {{
          "id": string,
          "asset_id": string,
          "label": string,
          "source_start": number,
          "source_end": number,
          "source_duration": number,
          "timeline_start": number,
          "timeline_end": number,
          "track": "video",
          "muted": boolean,
          "locked": false,
          "role": "main"|"screen"|"broll"|string,
          "composition": "fullscreen"|"pip"|"background"|string,
          "position": {{"x": number, "y": number, "width": number, "height": number}} | null,
          "auto_edit_reason": string
        }}
      ]}},
      {{"id": "overlay_1", "type": "overlay", "label": "Overlay/PIP", "clips": []}},
      {{"id": "caption_1", "type": "caption", "label": "Captions", "clips": [
        {{"id": string, "text": string, "timeline_start": number, "timeline_end": number, "track": "caption"}}
      ]}},
      {{"id": "audio_1", "type": "audio", "label": "Audio", "clips": [
        {{"id": string, "asset_id": string, "source_start": number, "source_end": number, "timeline_start": number, "timeline_end": number, "track": "audio", "role": "dialogue"|"music"|"sfx"|string}}
      ]}},
      {{"id": "effects_1", "type": "effect", "label": "Blur/Effects", "clips": []}}
    ]
  }}
}}

Important:
- The finished video at {render_path} is the goal. Do not stop at the JSON.
- Use only the selected assets below.
- Keep source_start/source_end inside each asset duration when duration is known.
- The JSON's tracks/clips/captions/annotations must describe what the rendered video actually shows (PiP, background/screen/main camera, blur regions, audio source, caption-free sections), so the timeline editor matches the video.
- If the brief says all audio uses the main camera, the rendered audio must come from the main-camera asset only.
- You may create analysis notes or helper files in the job directory; the final video and the UI handoff JSON must be written to the exact paths above.
- Print a concise status summary including the final video path after you finish.

映像分析(Gemini) — 各クリップの編集用メモ（タイムスタンプ・発話書き起こし・シーン分割・ぼかし候補）:
{analysis_block}

Selected assets:
{json.dumps(source_assets, ensure_ascii=False, indent=2)}

Existing timeline:
{json.dumps(timeline, ensure_ascii=False, indent=2)}
""".strip()

    async def run_dan(prompt_text: str, *, skip_resume: bool = False) -> str:
        from app.agent.cli_runner import process_message_cli, CLI_WORKSPACE

        chunks: list[str] = []
        async for event in process_message_cli(
            room_id=room_id,
            user_id=user_id,
            content=prompt_text,
            project_title=str(instruction.get("content_title") or "Production"),
            project_description=str(timeline.get("brief") or instruction.get("brief") or ""),
            project_status="in_progress",
            skip_save=True,
            skip_resume=skip_resume,
            cwd=str(CLI_WORKSPACE),
        ):
            event_type = str(event.get("type") or "event")
            if event_type in {"text", "reasoning", "tool_use", "result", "error"}:
                _append_job_event(room_id, job_id, {
                    "type": event_type,
                    "text": str(event.get("text") or event.get("message") or "")[:4000],
                    "name": event.get("name") or event.get("tool_name"),
                })
            if event.get("type") in {"text", "result"} and event.get("text"):
                chunks.append(str(event.get("text")))
        return "\n".join(chunks).strip()

    try:
        output = asyncio.run(run_dan(prompt))
    except Exception:
        output = None

    def read_timeline_output() -> dict[str, Any] | None:
        if not output_path.exists():
            return None
        try:
            value = json.loads(output_path.read_text(encoding="utf-8"))
            if isinstance(value, dict) and isinstance(value.get("timeline"), dict):
                value = value["timeline"]
            if isinstance(value, dict) and isinstance(value.get("sequence"), dict):
                return value
        except Exception:
            return None
        return None

    recovered = read_timeline_output()
    if recovered:
        return recovered

    if output and "Connection closed mid-response" in output:
        repair_prompt = f"""
The previous production run was interrupted before it finished.

Do not redo the whole analysis unless necessary. Use the already inspected files, the job instruction, and your notes from the previous run.

First make sure the finished video exists and is complete at:
{render_path}
(render it if it is missing or incomplete, then extract a few frames to verify it.)

Then write the production-state JSON that describes that video here:
{output_path}

Instruction JSON:
{instruction_path}

The JSON must include a top-level "sequence" object with timeline tracks and be parseable by json.loads.
The finished video is the priority: if you can only finish one thing, finish the video.
""".strip()
        _append_job_event(room_id, job_id, {"type": "status", "text": "Retrying production-state write after interrupted CLI response."})
        try:
            repair_output = asyncio.run(run_dan(repair_prompt))
        except Exception:
            repair_output = None
        recovered = read_timeline_output()
        if recovered:
            return recovered
        if repair_output:
            value = _extract_json_object(repair_output)
            if value and isinstance(value.get("sequence"), dict):
                output_path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
                return value

    if output:
        value = _extract_json_object(output)
        if value and isinstance(value.get("sequence"), dict):
            output_path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
            return value
    return None


# --- Timeline-first "dan_plan" mode -------------------------------------------
# Instead of Dan rendering an MP4 (its best effort) and then writing a degraded JSON
# description (the old dan_edit), Dan outputs only editing DECISIONS in natural language
# (which speech segments to keep, where the screen demo overlays as a PiP wipe, what to
# blur) and deterministic code assembles the exact timeline from Whisper word/segment
# timestamps. No timeline math is asked of Dan (LLMs degrade when forced to emit
# structured numbers), and no MP4 is rendered — the timeline IS the deliverable; the
# user reviews/edits it and exports to MP4 only on approval.

def _segment_id(asset_index: int, seg_index: int) -> str:
    return f"a{asset_index}_s{seg_index:02d}"


SILENCE_DB = float(os.environ.get("DAN_SILENCE_DB", "-30"))   # noise floor for silence
SILENCE_MIN = float(os.environ.get("DAN_SILENCE_MIN", "0.04"))  # detect spans this short (assembly filters by the user's threshold)


def _detect_silence(src: str, noise_db: float = SILENCE_DB, min_dur: float = SILENCE_MIN) -> list[list[float]]:
    """Audio-level (waveform) silence regions in SOURCE seconds via ffmpeg silencedetect: spans
    where the audio stays below noise_db for >= min_dur. This is FireCut-style detection — far
    tighter than Whisper word gaps — so dead air can be cut right up to the waveform."""
    try:
        proc = subprocess.run(
            [_ffmpeg(), "-hide_banner", "-nostats", "-i", src, "-af",
             f"silencedetect=noise={noise_db}dB:d={min_dur}", "-f", "null", "-"],
            capture_output=True, timeout=900, check=False,
        )
        err = (proc.stderr or b"").decode("utf-8", "ignore")
    except Exception:
        return []
    out: list[list[float]] = []
    cur_start: float | None = None
    for line in err.splitlines():
        line = line.strip()
        if "silence_start:" in line:
            try:
                cur_start = float(line.split("silence_start:")[1].strip().split()[0])
            except Exception:
                cur_start = None
        elif "silence_end:" in line and cur_start is not None:
            try:
                end = float(line.split("silence_end:")[1].split("|")[0].strip().split()[0])
                if end > cur_start:
                    out.append([round(cur_start, 3), round(end, 3)])
            except Exception:
                pass
            cur_start = None
    return out


def _run_audio_analysis(room_id: str, job_id: str, source_assets: list[dict[str, Any]]) -> dict[str, Any]:
    """Give Dan 'ears' as STRUCTURED data: run dan_audio_check.py on each video asset up
    front (not via Dan's own tool call) so we hold a segment-timestamped transcript with
    stable ids (e.g. 'a1_s03') to drive deterministic assembly. Cached on asset metadata.
    Returns {asset_id: {asset_index, duration, segments[], dead_air[], restatements[]}}."""
    import sys, os
    assets = _read_assets(room_id)
    by_id = {str(a.get("id")): a for a in assets if a.get("id")}
    script = PROJECT_ROOT / "scripts" / "dan_audio_check.py"
    # Model choice: large-v3 (the script default) needs ~10GB VRAM and overflows an 8GB
    # GPU -> CPU fallback -> minutes/asset. 'medium' (~2.7GB) fits the GPU, runs fast, and
    # segments finely enough that 言い直し land in SEPARATE segments (so the restatement
    # safety net in _assemble_sequence_from_decisions can drop the earlier take) — and it
    # transcribes captions far more accurately than 'base'. Override via DAN_PLAN_WHISPER_MODEL.
    whisper_model = os.environ.get("DAN_PLAN_WHISPER_MODEL", "medium")
    results: dict[str, Any] = {}
    dirty = False
    touched: set[str] = set()
    asset_index = 0
    for asset in source_assets:
        if not isinstance(asset, dict) or asset.get("kind") != "video":
            continue
        asset_index += 1
        aid = str(asset.get("id") or "")
        if not aid:
            continue
        src = asset.get("proxy_path") or asset.get("local_path")
        if not src or not Path(src).exists():
            continue
        live = by_id.get(aid)
        meta = (live.get("metadata") if live and isinstance(live.get("metadata"), dict) else {}) or {}
        # Waveform silence regions (model-independent), cached separately so a Whisper-model
        # change doesn't force re-detection. Computed once per source, reused everywhere.
        sil = meta.get("silence_regions") if meta.get("silence_src") == str(src) else None
        if sil is None:
            sil = _detect_silence(str(src))
            if live is not None:
                meta = dict(meta)
                meta["silence_regions"] = sil
                meta["silence_src"] = str(src)
                live["metadata"] = meta
                dirty = True
                touched.add(aid)
        cached = meta.get("audio_analysis")
        if isinstance(cached, dict) and meta.get("audio_analysis_src") == str(src) and meta.get("audio_analysis_model") == whisper_model:
            cached = dict(cached)
            cached["asset_index"] = asset_index
            cached["silence_regions"] = sil
            for j, s in enumerate(cached.get("segments") or [], start=1):
                s["id"] = _segment_id(asset_index, j)
                s["asset_id"] = aid
            results[aid] = cached
            continue
        out_json = Path(src).with_name(Path(src).stem + "_audiocheck.json")
        try:
            subprocess.run(
                [sys.executable, str(script), str(src), "--words", "--json-only", "--model", whisper_model],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=900, check=False, env=_caption_transcribe_env(room_id),
            )
            data = json.loads(out_json.read_text(encoding="utf-8")) if out_json.exists() else {}
        except Exception:
            data = {}
        segs = data.get("segments") or []
        for j, s in enumerate(segs, start=1):
            s["id"] = _segment_id(asset_index, j)
            s["asset_id"] = aid
        entry = {
            "asset_id": aid,
            "asset_index": asset_index,
            "duration": data.get("duration"),
            "segments": segs,
            "dead_air": data.get("dead_air") or [],
            "restatements": data.get("restatements") or [],
            "silence_regions": sil,
        }
        results[aid] = entry
        if live is not None:
            meta = dict(meta)
            meta["audio_analysis"] = entry
            meta["audio_analysis_src"] = str(src)
            meta["audio_analysis_model"] = whisper_model
            live["metadata"] = meta
            dirty = True
            touched.add(aid)
    if dirty:
        _merge_asset_meta(room_id, assets, touched, ("silence_regions", "silence_src", "audio_analysis", "audio_analysis_src", "audio_analysis_model"))
    if results:
        n = sum(len(v.get("segments") or []) for v in results.values())
        _append_job_event(room_id, job_id, {"type": "status", "text": f"音声解析(Whisper)完了: {len(results)}本 / {n}セグメント"})
    return results


def _build_dan_plan(
    room_id: str,
    user_id: str,
    job_id: str,
    instruction: dict[str, Any],
    instruction_path: Path,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Run Dan in DECISION-ONLY mode (no render, no timeline JSON math). Returns
    (decisions, transcripts). Dan reasons freely then emits a small DECISIONS object
    that references transcript segment ids; _assemble_sequence_from_decisions turns it
    into the exact timeline."""
    source_assets = [
        {
            "id": asset.get("id"),
            "kind": asset.get("kind"),
            "filename": asset.get("filename"),
            "local_path": asset.get("local_path"),
            "proxy_path": asset.get("proxy_path"),
            "source_type": asset.get("source_type"),
            "metadata": asset.get("metadata"),
        }
        for asset in (instruction.get("source_assets") or [])
        if isinstance(asset, dict)
    ]
    timeline = instruction.get("timeline") if isinstance(instruction.get("timeline"), dict) else {}

    analyses: dict[str, str] = {}
    try:
        analyses = asyncio.run(_analyze_assets_for_edit(room_id, source_assets))
    except Exception:
        analyses = {}
    if analyses:
        _append_job_event(room_id, job_id, {"type": "status", "text": f"映像分析(Gemini)完了: {len(analyses)}本"})
    transcripts = _run_audio_analysis(room_id, job_id, source_assets)

    analysis_parts = []
    for asset in source_assets:
        aid = str(asset.get("id") or "")
        if aid in analyses:
            text = analyses[aid]
            if len(text) > _EDIT_ANALYSIS_INJECT_LIMIT:
                text = text[:_EDIT_ANALYSIS_INJECT_LIMIT] + "\n...(以下略)"
            analysis_parts.append(f"### asset {aid} ({asset.get('filename') or ''})\n{text}")
    analysis_block = "\n\n".join(analysis_parts) if analysis_parts else "(映像分析なし)"

    transcript_parts = []
    for asset in source_assets:
        aid = str(asset.get("id") or "")
        t = transcripts.get(aid)
        if not t:
            continue
        lines = [f"### asset {aid} ({asset.get('filename') or ''}) — segments:"]
        for s in t.get("segments") or []:
            lines.append(f"  {s['id']}  [{float(s.get('start') or 0):.2f}-{float(s.get('end') or 0):.2f}]  {s.get('text') or ''}")
        for r in t.get("restatements") or []:
            f0, s0 = r.get("first") or {}, r.get("second") or {}
            lines.append(f"  ↳言い直し: 前を捨てる [{float(f0.get('start') or 0):.2f}-{float(f0.get('end') or 0):.2f}] '{f0.get('text') or ''}'  / 後を残す '{s0.get('text') or ''}'")
        transcript_parts.append("\n".join(lines))
    transcript_block = "\n\n".join(transcript_parts) if transcript_parts else "(音声なし)"

    try:
        edit_policy = (PROJECT_ROOT / ".claude" / "skills" / "post-production" / "edit_policy.md").read_text(encoding="utf-8")
    except Exception:
        edit_policy = ""

    user_brief = str(instruction.get("brief") or timeline.get("brief") or "").strip()
    brief_banner = (
        "ユーザーの指示（このジョブで最優先。既定の作り方・テンプレより必ずこちらに従う）:\n"
        + user_brief
        + "\n\n"
        if user_brief
        else ""
    )
    prompt = f"""
{brief_banner}You are DAN, a video editor. Your deliverable is EDITING DECISIONS for a timeline — NOT a rendered video, and NOT a timeline JSON with exact numbers. Do NOT run ffmpeg. Do NOT render anything. A program will assemble the exact timeline from your decisions and the word-level transcript below, and the user will fine-tune it and export to MP4 later.

Work in TWO steps, in this order:

STEP 1 — Reason out loud (free-form Japanese). Like a skilled human editor: decide which spoken segments to KEEP and in what order, which 言い直し (restatement) take to DROP, where the screen-recording should take over as the background with the main camera shown as a small wipe (PiP), what on screen must be blurred, and how tight the pacing should be. Explain WHY. Follow the EDITING POLICY below.

STEP 2 — AFTER your reasoning, output ONE json object (and nothing after it) with your DECISIONS. Reference segments by their id (e.g. a1_s03). Do NOT compute timeline seconds yourself — the assembler derives them from the transcript timestamps.

DECISIONS schema:
{{
  "spine": [ {{"segment_id": "a1_s03", "caption": "整えたテロップ文字列 | null=発話をそのまま表示 | \"\"(空文字)=このセグメントはテロップ無し"}} ],
  "no_captions": false,
  "cuts": [ {{"asset_id": "<asset id>", "start": <sec>, "end": <sec>, "reason": "restatement|filler"}} ],
  "screen_overlays": [ {{"screen_asset_id": "<asset id>", "screen_source_start": <sec>, "screen_source_end": <sec>, "from_segment": "a1_s06", "to_segment": "a1_s12", "main_as_pip": true}} ],
  "blur": [ {{"target_text": "<exact on-screen text to hide; follows it as it moves>", "pattern": "email|phone|key", "target_object": "<SHORT ENGLISH noun phrase for a VISUAL object to blur. Use '<noun> in <attribute>' form, e.g. 'person in red shirt', 'license plate', 'face' — NEVER the word 'wearing'>", "asset_id": "<id>", "region": {{"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}}, "source_start": <sec>, "source_end": <sec>, "style": "mosaic|soft"}} ],
  "silence_threshold": 0.65,
  "tempo_priority": false
}}

Rules:
- CAPTIONS ARE OPTIONAL: if the user's brief asks for no captions (テロップ不要/入れるな 等), set "no_captions": true — then NO caption clips are generated at all, regardless of per-segment values. For selective omission use caption: "" on those segments. Follow the user's instruction over any default.
- spine = the kept talking segments in final order. Anything not listed is cut. Drop the earlier take of a CROSS-segment restatement by omitting that segment.
- cuts = WORD-LEVEL removals WITHIN kept segments. The transcript below has word-level timestamps; use cuts (in the asset's own seconds) to remove a 言い直し/stutter that happens INSIDE a single segment (e.g. the segment says "スタイル名や…スタイル名や…" — cut the first occurrence) or an obvious repeated filler run. The assembler trims exactly those spans. This is how you remove duplicates that survive the spine — listen via the transcript and cut them.
- Never cut a sentence end. The assembler AUTO-compresses internal silence longer than silence_threshold seconds, so do NOT list silence in cuts.
- CUT POLICY（つなぎのリズム）: 言い直し・フィラーの検出は後段の専任パスが全文を精査して行う。あなたは構成（どの話をどの順で使うか・話題ごと不要な区間の除外）に集中し、cuts には「明らかに丸ごと不要な区間」だけを書けばよい（細かい言い直し拾いは不要）。文中の短い間・息継ぎはカットしない（細切れの継ぎ接ぎ感が出て見づらい）。ユーザーのブリーフに「テンポ良く」「サクサク」「間を詰めて」等の明示があるときだけ "tempo_priority": true を出し、silence_threshold を 0.35〜0.5 に下げて攻める。指定が無ければ自然さ優先で silence_threshold は 0.65 目安（省略時の既定も 0.65）。任意で "pause_style": {{"remainder": 秒, "midsentence_min": 秒}} も指定できる。省略時の既定: 圧縮した間は 0.3 秒だけ呼吸として残し（ゼロ結合しない）、文末表現（です/ます等）で終わらない発話の直後の間は 1.2 秒未満ならカットしない。tempo_priority 時は remainder 0.08 秒・文中保護なしでテンポ最優先。
- During screen_overlays the screen recording is the background and the main camera is the small wipe; captions are auto-suppressed there (do not add captions to those segments).
- All audio comes from the main-camera spine segments automatically.
- blur = hide something on screen. Pick the field by WHAT is hidden:
  * specific TEXT/info (認証情報/メール/電話/ID/口座/氏名 など) — ESPECIALLY in a screen recording
    where it scrolls — emit "target_text" (the exact text you see) and/or "pattern"
    ("email"/"phone"/"key"). Detected per-frame at export and FOLLOWS the text.
  * a VISUAL object/person (「赤い服の人」「通行人」「顔」「ナンバープレート」「商品」など) — emit
    "target_object" as a SHORT ENGLISH noun phrase + "asset_id" + "source_start"/"source_end"
    (the asset's own seconds where it appears). An AI tracker (SAM) segments EVERY instance of
    that concept and the blur follows their pixel silhouettes. Prefer this over "region"
    whenever the thing can move.
  * a fixed area that never moves — static "region" (0..1 normalized).
  Do NOT blur unless the user asked to hide something.
- Output the json LAST, after the reasoning. It must be valid JSON.

EDITING POLICY (必読):
{edit_policy}

映像分析(Gemini):
{analysis_block}

文字起こし(セグメントid付き — これを使って spine を組む):
{transcript_block}

Selected assets:
{json.dumps(source_assets, ensure_ascii=False, indent=2)}

Brief / existing timeline:
{json.dumps(timeline, ensure_ascii=False, indent=2)}
""".strip()

    async def run_dan(prompt_text: str) -> str:
        from app.agent.cli_runner import process_message_cli, CLI_WORKSPACE
        chunks: list[str] = []
        async for event in process_message_cli(
            room_id=room_id,
            user_id=user_id,
            content=prompt_text,
            project_title=str(instruction.get("content_title") or "Production"),
            project_description=str(timeline.get("brief") or instruction.get("brief") or ""),
            project_status="in_progress",
            skip_save=True,
            skip_resume=True,
            cwd=str(CLI_WORKSPACE),
        ):
            et = str(event.get("type") or "")
            if et in {"text", "reasoning", "tool_use", "result", "error"}:
                _append_job_event(room_id, job_id, {
                    "type": et,
                    "text": str(event.get("text") or event.get("message") or "")[:4000],
                    "name": event.get("name") or event.get("tool_name"),
                })
            if et in {"text", "result"} and event.get("text"):
                chunks.append(str(event.get("text")))
        return "\n".join(chunks).strip()

    output = asyncio.run(run_dan(prompt))
    decisions = _extract_json_object(output)
    if not isinstance(decisions, dict) or not decisions.get("spine"):
        decisions = None
    return decisions, transcripts


def _caption_words_timeline(segment: dict[str, Any], seg_pieces: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map a segment's Whisper words (asset seconds) onto the TIMELINE using the segment's
    assembled pieces (which carry source_start/end -> timeline_start/end). Words inside cut-out
    gaps are dropped. Returns [{text, start, end}] for caption karaoke / typewriter sync."""
    out: list[dict[str, Any]] = []
    for w in (segment.get("words") or []):
        txt = str(w.get("word") or "").strip()
        if not txt:
            continue
        ws = float(w.get("start") or 0.0)
        we = float(w.get("end") or ws)
        for pc in seg_pieces:
            ss = float(pc["source_start"])
            se = float(pc["source_end"])
            if ws < se and we > ss:  # word overlaps this kept piece
                t0 = float(pc["timeline_start"]) + (max(ws, ss) - ss)
                t1 = float(pc["timeline_start"]) + (min(we, se) - ss)
                out.append({"text": txt, "start": round(t0, 3), "end": round(max(t1, t0 + 0.05), 3)})
                break
    return out


def _assemble_sequence_from_decisions(
    decisions: dict[str, Any],
    transcripts: dict[str, Any],
    room_id: str,
    fmt: str,
    *,
    brief: str | None = None,
    job_id: str | None = None,
    llm_captions: bool = True,
    enforce_pause_floor: bool = True,
    defer_captions: bool = False,
) -> dict[str, Any] | None:
    """Deterministically build the exact timeline sequence from Dan's DECISIONS plus the
    Whisper segment timestamps. Dan never computes timeline seconds — this does.

    defer_captions=True: テロップ設計（LLM・数分かかる）を呼ばずに、設計に必要な
    材料を `seq_out["_deferred_captions"]` に載せて即座にカット済みシーケンスを返す。
    呼び出し側が中間保存→設計→caption トラックへ差し込む（ライブ組み上がり表示用）。
    設計失敗時のフォールバック用に機械分割テロップも fallback_clips として同梱する。"""
    import os
    PIP_POS = {"x": 0.30, "y": 0.655, "width": 0.40, "height": 0.30}

    seg_by_id: dict[str, Any] = {}
    for _aid, t in transcripts.items():
        for s in (t.get("segments") or []):
            seg_by_id[str(s.get("id"))] = s

    # Restatement safety net: if audio_check flagged a 言い直し pair and BOTH takes ended
    # up in the spine, deterministically drop the earlier take (policy: keep the later,
    # complete one) even when Dan failed to. Maps the detector's time ranges to seg ids.
    spine = decisions.get("spine") or []
    spine_ids = {str(it.get("segment_id") if isinstance(it, dict) else it) for it in spine}

    def _seg_at(aid: str, start: float, end: float) -> str | None:
        for sid, s in seg_by_id.items():
            if str(s.get("asset_id")) != aid:
                continue
            ss, se = float(s.get("start") or 0), float(s.get("end") or 0)
            if min(end, se) - max(start, ss) > 0.2:  # meaningful overlap
                return sid
        return None

    drop_earlier: set[str] = set()
    for _aid, t in transcripts.items():
        for r in (t.get("restatements") or []):
            f0, s0 = r.get("first") or {}, r.get("second") or {}
            fid = _seg_at(str(t.get("asset_id")), float(f0.get("start") or 0), float(f0.get("end") or 0))
            sid2 = _seg_at(str(t.get("asset_id")), float(s0.get("start") or 0), float(s0.get("end") or 0))
            if fid and sid2 and fid in spine_ids and sid2 in spine_ids and fid != sid2:
                drop_earlier.add(fid)

    assets = _read_assets(room_id)
    dur_by_id: dict[str, float] = {}
    for a in assets:
        m = a.get("metadata") if isinstance(a.get("metadata"), dict) else {}
        try:
            dur_by_id[str(a.get("id"))] = float(m.get("duration") or 0)
        except Exception:
            pass

    n = {"v": 0, "o": 0, "c": 0, "a": 0, "e": 0}
    def _cid(kind: str) -> str:
        n[kind] += 1
        return f"clip_{kind}{n[kind]:03d}"

    # Word-level editing (Descript-style). Internal pauses longer than SIL are dropped
    # (silence compression); Dan's `cuts` (restatement/filler spans it chose to remove) are
    # honored too. SIL default lives in code; Dan may override via decisions.silence_threshold
    # when the user asks for tighter/looser pacing. Each kept segment yields 1+ word-runs,
    # each a clip; runs are placed contiguously (no drift, no boundary replay).
    try:
        SIL = float(decisions.get("silence_threshold") or os.environ.get("DAN_PLAN_SILENCE_GAP", "0.65"))
    except Exception:
        SIL = 0.65
    SIL = max(0.2, SIL)
    # つなぎのリズム保護: 文中の短い間まで削ると細切れの継ぎ接ぎ感が出る
    # （2026-07-26 ユーザー指摘）。初回 dan_plan では 0.6 秒未満の間は切らない。
    # Dan がブリーフのテンポ指定を受けて tempo_priority を立てた場合と、
    # recut（ユーザーがスライダーで明示指定）は floor を適用しない。
    if enforce_pause_floor and not decisions.get("tempo_priority"):
        try:
            SIL = max(SIL, float(os.environ.get("DAN_MIN_CUT_PAUSE", "0.6")))
        except Exception:
            SIL = max(SIL, 0.6)
    # Tiny pads kept around each word-run. Overridable so the cut-adjust UI can loosen/tighten
    # the breathing room around cuts (decisions.lead / decisions.tail, in seconds).
    try:
        LEAD = float(decisions.get("lead")) if decisions.get("lead") is not None else 0.06
        TAIL = float(decisions.get("tail")) if decisions.get("tail") is not None else 0.10
    except Exception:
        LEAD, TAIL = 0.06, 0.10
    LEAD = max(0.0, min(1.0, LEAD))
    TAIL = max(0.0, min(1.5, TAIL))
    # 呼吸の残し方（2026-07-26「デフォルトで切り過ぎ」対策）:
    #  - 圧縮した間はゼロ結合（butt-join）せず REMAINDER 秒だけ実素材の間を残す
    #  - 文の途中（直前の発話が文末表現で終わらない）の間は MIDSENT 秒未満なら切らない
    # いずれも Dan が decisions.pause_style で明示指定でき、tempo_priority と
    # recut（ユーザー明示閾値 = enforce_pause_floor=False）では従来挙動に寄せる。
    pause_style = decisions.get("pause_style") if isinstance(decisions.get("pause_style"), dict) else {}

    def _pausef(v: Any, env: str, default: float) -> float:
        try:
            if v is not None:
                return float(v)
            return float(os.environ.get(env, str(default)))
        except Exception:
            return default

    REMAINDER = _pausef(pause_style.get("remainder"), "DAN_PAUSE_REMAINDER", 0.3)
    if decisions.get("tempo_priority") and pause_style.get("remainder") is None:
        REMAINDER = 0.08
    REMAINDER = max(0.0, min(1.0, REMAINDER))
    MIDSENT = _pausef(pause_style.get("midsentence_min"), "DAN_MIDSENTENCE_PAUSE", 1.2)
    if pause_style.get("midsentence_min") is None and (not enforce_pause_floor or decisions.get("tempo_priority")):
        MIDSENT = SIL
    MIDSENT = max(SIL, min(3.0, MIDSENT))

    _SENT_SUFFIXES = ("です", "ます", "でした", "ました", "ですね", "ますね", "ください")

    def _ends_sentence(tail_text: str) -> bool:
        """直前発話の連結文字列（Whisper語は1文字トークンのことがある）の末尾で判定。"""
        raw = str(tail_text or "").strip()
        if not raw:
            return True  # 発話前の先頭無音などは文間扱い（従来閾値）
        if raw[-1] in "。．.!?！？":
            return True
        t = raw.rstrip("、。．.!?！？」』）)　 ")
        return t.endswith(_SENT_SUFFIXES)

    # cut_meta records how much source time was removed (and where, in final-timeline seconds)
    # so the UI can animate the silence/dead-air being cut out FireCut-style.
    cut_meta: list[dict[str, Any]] = []

    cuts_by_asset: dict[str, list[tuple[float, float]]] = {}
    for c in (decisions.get("cuts") or []):
        if not isinstance(c, dict):
            continue
        caid = str(c.get("asset_id") or "")
        try:
            cstart, cend = float(c.get("start")), float(c.get("end"))
        except Exception:
            continue
        if cend > cstart:
            cuts_by_asset.setdefault(caid, []).append((cstart, cend))

    def _in_cut(aid: str, t: float) -> bool:
        return any(cs <= t <= ce for cs, ce in cuts_by_asset.get(aid, []))

    # Waveform silence regions per asset (from ffmpeg silencedetect, cached in the analysis).
    silence_by_asset: dict[str, list[tuple[float, float]]] = {}
    for _aid, t in transcripts.items():
        regs = t.get("silence_regions") or []
        silence_by_asset[str(t.get("asset_id") or _aid)] = [
            (float(r[0]), float(r[1])) for r in regs if isinstance(r, (list, tuple)) and len(r) >= 2
        ]

    def _subtract(a: float, b: float, removes: list[tuple[float, float]]) -> list[tuple[float, float]]:
        """[a,b] minus the (clipped, merged) removal spans -> the kept spans."""
        clipped = sorted((max(a, x), min(b, y)) for x, y in removes if min(b, y) > max(a, x) + 0.001)
        merged: list[list[float]] = []
        for x, y in clipped:
            if merged and x <= merged[-1][1] + 0.001:
                merged[-1][1] = max(merged[-1][1], y)
            else:
                merged.append([x, y])
        out: list[tuple[float, float]] = []
        cur = a
        for x, y in merged:
            if x > cur + 0.02:
                out.append((cur, x))
            cur = max(cur, y)
        if b > cur + 0.02:
            out.append((cur, b))
        return out

    def _runs_for_segment(s: dict[str, Any]) -> list[tuple[float, float]]:
        """Kept speech runs (source seconds) for a segment. Prefer WAVEFORM silence: subtract
        silence regions >= SIL and Dan's cut spans from the segment span — this cuts dead air
        right up to the audio, tighter than Whisper word gaps. Falls back to word gaps (then the
        whole segment) when silence data is unavailable."""
        aid = str(s.get("asset_id") or "")
        a, b = float(s.get("start") or 0), float(s.get("end") or 0)
        words = s.get("words") or []
        sils = silence_by_asset.get(aid)
        if sils:
            def _region_thr(rs_: float) -> float:
                # 無音区間の直前発話の末尾（連結）で文末/文中を判定して閾値を選ぶ
                tail = "".join(
                    str(w.get("word") or w.get("text") or "")
                    for w in words
                    if float(w.get("end") or 0) <= rs_ + 0.15
                )[-14:]
                return SIL if _ends_sentence(tail) else MIDSENT
            removes = list(cuts_by_asset.get(aid, []))
            removes += [(rs, re) for rs, re in sils if re - rs >= _region_thr(rs)]
            return [(rs, re) for rs, re in _subtract(a, b, removes) if re - rs > 0.05]
        if not words:
            return [] if _in_cut(aid, (a + b) / 2) else [(a, b)]
        runs: list[tuple[float, float]] = []
        cs = ce = None
        tail = ""
        for w in words:
            ws, we = float(w.get("start") or 0), float(w.get("end") or 0)
            if _in_cut(aid, (ws + we) / 2):
                if cs is not None:
                    runs.append((cs, ce)); cs = ce = None
                tail = ""
                continue
            if cs is None:
                cs, ce = ws, we
            elif ws - ce > (SIL if _ends_sentence(tail) else MIDSENT):
                # internal silence -> split (drop the gap); 文中の間は高い閾値で保護
                runs.append((cs, ce)); cs, ce = ws, we
            else:
                ce = we
            tail = (tail + str(w.get("word") or w.get("text") or ""))[-14:]
        if cs is not None:
            runs.append((cs, ce))
        return runs

    # Resolve kept spine items (after the restatement drop).
    kept: list[tuple[str, dict[str, Any], str | None]] = []
    for item in spine:
        sid = str(item.get("segment_id") if isinstance(item, dict) else item)
        if sid in drop_earlier:
            continue
        s = seg_by_id.get(sid)
        if not s:
            continue
        cap = item.get("caption") if isinstance(item, dict) else None
        kept.append((sid, s, cap if isinstance(cap, str) else None))

    # Pass 1: lay out word-level pieces contiguously. seg_span tracks each segment's overall
    # timeline span (first piece -> last piece) for captions + overlay coverage.
    pieces: list[dict[str, Any]] = []
    seg_span: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    cursor = 0.0
    prev_end_by_asset: dict[str, float] = {}
    for sid, s, cap in kept:
        aid = str(s.get("asset_id") or "")
        runs = _runs_for_segment(s)
        if not runs:
            continue
        ad = dur_by_id.get(aid) or 0.0
        seg_ts = seg_te = None
        for rs, re in runs:
            src_start = max(0.0, rs - LEAD)
            src_end = re + TAIL
            pe = prev_end_by_asset.get(aid)
            removed_here = 0.0
            if pe is not None:
                if src_start < pe:
                    src_start = pe
                else:
                    # 圧縮する間から REMAINDER 秒だけ実素材の呼吸を残す（ゼロ結合禁止）。
                    # 直前ピースが同素材ならその末尾（話し終わりの余韻）を伸ばすのが自然。
                    gap = src_start - pe
                    keep = min(gap, REMAINDER)
                    if ad:
                        keep = min(keep, max(0.0, ad - pe))
                    if keep > 0.01:
                        if pieces and pieces[-1]["asset_id"] == aid and abs(pieces[-1]["source_end"] - pe) < 0.005:
                            pieces[-1]["source_end"] = round(pe + keep, 3)
                            pieces[-1]["timeline_end"] = round(pieces[-1]["timeline_end"] + keep, 3)
                            cursor = pieces[-1]["timeline_end"]
                            pe = round(pe + keep, 3)
                            prev_end_by_asset[aid] = pe
                        else:
                            src_start = max(0.0, src_start - keep)
                    removed_here = max(0.0, src_start - pe)  # silence/dead-air skipped before this run
            if ad:
                src_end = min(src_end, ad)
            if src_end <= src_start:
                src_end = src_start + 0.05
            out_dur = max(0.05, round(src_end - src_start, 3))
            ts = round(cursor, 3)
            te = round(cursor + out_dur, 3)
            pieces.append({
                "sid": sid, "asset_id": aid,
                "source_start": round(src_start, 3), "source_end": round(src_end, 3),
                "timeline_start": ts, "timeline_end": te,
            })
            if removed_here > 0.02:
                cut_meta.append({"at": ts, "removed": round(removed_here, 3), "type": "silence"})
            prev_end_by_asset[aid] = src_end
            cursor = te
            if seg_ts is None:
                seg_ts = ts
            seg_te = te
        if seg_ts is None:
            continue
        seg_span[sid] = {
            "timeline_start": seg_ts, "timeline_end": seg_te,
            # caption: explicit string = styled text, None = fall back to the spoken text,
            # EMPTY string = no caption for this segment (the user can opt out — a null
            # fallback used to make captions structurally mandatory)
            "caption": ("" if (isinstance(cap, str) and not cap.strip()) else (cap.strip() if cap else str(s.get("text") or "").strip())),
        }
        order.append(sid)
    if not pieces:
        return None
    total = round(pieces[-1]["timeline_end"], 3)

    # Determine which spine segments are covered by a screen overlay.
    overlays = []
    covered: set[str] = set()
    for ov in (decisions.get("screen_overlays") or []):
        frm, to = str(ov.get("from_segment") or ""), str(ov.get("to_segment") or "")
        if frm not in seg_span or to not in seg_span:
            continue
        i0 = order.index(frm) if frm in order else None
        i1 = order.index(to) if to in order else None
        if i0 is None or i1 is None or i1 < i0:
            continue
        span_ids = order[i0:i1 + 1]
        overlays.append({
            "screen_asset_id": str(ov.get("screen_asset_id") or ""),
            "screen_source_start": float(ov.get("screen_source_start") or 0),
            "screen_source_end": float(ov.get("screen_source_end") or 0),
            "span_start": seg_span[frm]["timeline_start"], "span_end": seg_span[to]["timeline_end"],
            "main_as_pip": bool(ov.get("main_as_pip", True)),
        })
        for sid in span_ids:
            covered.add(sid)

    video_clips: list[dict[str, Any]] = []
    overlay_clips: list[dict[str, Any]] = []
    caption_clips: list[dict[str, Any]] = []
    audio_clips: list[dict[str, Any]] = []
    effect_clips: list[dict[str, Any]] = []

    # Pass 2: each word-piece -> visual (fullscreen or PiP) + audio. The visual and its
    # audio share a link_id so the editor can move/trim them together (A/V link).
    n["lnk"] = 0
    for p in pieces:
        n["lnk"] += 1
        link_id = f"lnk{n['lnk']:03d}"
        base = {
            "asset_id": p["asset_id"],
            "source_start": p["source_start"], "source_end": p["source_end"],
            "timeline_start": p["timeline_start"], "timeline_end": p["timeline_end"],
            "muted": True, "locked": False, "role": "main", "auto_edit_reason": "spine",
            "link_id": link_id,
        }
        if p["sid"] in covered:
            overlay_clips.append({**base, "id": _cid("o"), "track": "overlay",
                                  "composition": "pip", "position": dict(PIP_POS), "layer": 1})
        else:
            video_clips.append({**base, "id": _cid("v"), "track": "video",
                                "composition": "fullscreen", "layer": 0})
        audio_clips.append({
            "id": _cid("a"), "asset_id": p["asset_id"], "track": "audio", "role": "dialogue",
            "source_start": p["source_start"], "source_end": p["source_end"],
            "timeline_start": p["timeline_start"], "timeline_end": p["timeline_end"],
            "link_id": link_id,
        })
    # Captions: one per kept (non-overlay) segment, spanning its full timeline range. Attach
    # per-word timings (segment Whisper words mapped to the timeline) so a karaoke / typewriter
    # caption syncs to the actual speech without any extra UI step.
    pieces_by_sid: dict[str, list[dict[str, Any]]] = {}
    for p in pieces:
        pieces_by_sid.setdefault(p["sid"], []).append(p)
    # Dan がプランで「創作した」テロップ（書き起こしに無い文言）だけを尊重する。
    # プランのテロップは実際には Whisper セグメント文のほぼコピーであることが
    # 大半で（音響的な区切りをそのまま継承＝「りとか」等の変な切れ目の正体）、
    # 単なる有無で判定すると設計 LLM パスが一度も走らない（2026-07-26 実発生）。
    # 正規化した類似度でコピーか創作かを見分ける。
    # NOTE: この関数内には `rs, re = ...` というローカル変数があり `re` モジュールが
    # シャドウされる（'float' object has no attribute 'sub' 実発生）ため re は使わない
    def _norm_cap(t: str) -> str:
        drop = set(" 　\t\n、。･・")
        return "".join(ch for ch in str(t or "") if ch not in drop)

    import difflib as _difflib

    novel = 0
    cap_count = 0
    for it in decisions.get("spine") or []:
        if not (isinstance(it, dict) and str(it.get("caption") or "").strip()):
            continue
        cap_count += 1
        raw = str((seg_by_id.get(str(it.get("segment_id"))) or {}).get("text") or "")
        ratio = _difflib.SequenceMatcher(None, _norm_cap(it["caption"]), _norm_cap(raw)).ratio()
        if ratio < 0.6:
            novel += 1
    # 3割以上が書き起こしと乖離 = 意図的に書いたテロップとみなし設計をスキップ
    has_authored_captions = cap_count > 0 and novel >= max(1, int(cap_count * 0.3))
    designed = False
    _defer_caption_info: dict[str, Any] | None = None
    if llm_captions and not decisions.get("no_captions") and not has_authored_captions:
        all_words: list[dict[str, Any]] = []
        for sid in order:
            if sid in covered:
                continue
            if not seg_span[sid]["caption"]:
                continue  # opted-out segment: no caption, no words
            all_words.extend(_caption_words_timeline(seg_by_id.get(sid) or {}, pieces_by_sid.get(sid, [])))
        if all_words:
            glossary = _caption_glossary(room_id)
            context_terms = [t for pair in glossary for t in pair]
            context_terms += [str(a.get("filename") or "") for a in _read_assets(room_id)]
            if defer_captions:
                # 設計は呼び出し側が後段で実行。designed=False のまま進み、下の機械
                # 分割がフォールバック用テロップとして caption_clips に入る。
                _defer_caption_info = {
                    "all_words": all_words,
                    "context_terms": context_terms,
                    "brief": brief,
                }
            else:
                if job_id:
                    _append_job_event(room_id, job_id, {"type": "status", "text": "テロップをダンが設計しています…"})
                design = _design_captions_with_llm(
                    all_words, brief=brief, context_terms=context_terms, room_id=room_id, job_id=job_id
                )
                if design:
                    caption_clips.extend(
                        _caption_clips_from_design(design, all_words, make_id=lambda: _cid("c"))
                    )
                    designed = True
                elif job_id:
                    _append_job_event(room_id, job_id, {"type": "status", "text": "テロップ設計をスキップ（自動区切りで生成）"})
    if not designed:
        for sid in order:
            if sid in covered:
                continue
            sp = seg_span[sid]
            if sp["caption"] and not decisions.get("no_captions"):
                clip: dict[str, Any] = {"id": _cid("c"), "text": sp["caption"], "track": "caption",
                                        "timeline_start": sp["timeline_start"], "timeline_end": sp["timeline_end"]}
                words = _caption_words_timeline(seg_by_id.get(sid) or {}, pieces_by_sid.get(sid, []))
                if words:
                    clip["words"] = words
                caption_clips.append(clip)

    # Pass 3: screen background clips (fullscreen base) under each overlay span.
    for ov in overlays:
        ss = ov["screen_source_start"]
        se = ov["screen_source_end"]
        if se <= ss:
            se = ss + (ov["span_end"] - ov["span_start"])
        ad = dur_by_id.get(ov["screen_asset_id"]) or 0.0
        if ad:
            se = min(se, ad)
        video_clips.append({
            "id": _cid("v"), "asset_id": ov["screen_asset_id"], "track": "video",
            "source_start": round(ss, 3), "source_end": round(se, 3),
            "timeline_start": ov["span_start"], "timeline_end": ov["span_end"],
            "muted": True, "locked": False, "role": "screen",
            "composition": "background", "layer": 0, "auto_edit_reason": "screen_overlay",
        })

    # Pass 4: blur → effect clips (fixed region) OR an OCR-follow screen-blur spec (text/pattern
    # that may move/scroll). Dan emits target_text/pattern when the user asks to hide specific
    # info ("○○を隠して"); those are detected per-frame at export so they never leak.
    _PAT = {"phone": "digits", "number": "digits", "tel": "digits", "数字": "digits", "メール": "email"}
    sb_targets: list[str] = []
    sb_patterns: list[str] = []
    for b in (decisions.get("blur") or []):
        tt = str(b.get("target_text") or "").strip()
        pat = str(b.get("pattern") or "").strip().lower()
        if tt or pat:
            if tt:
                sb_targets.append(tt)
            if pat:
                sb_patterns.append(_PAT.get(pat, pat))
            continue
        tobj = str(b.get("target_object") or "").strip()
        if tobj:
            # VISUAL object ("person in red shirt") -> SAM-tracked blur: find where the
            # (asset, source range) lands on the FINAL timeline, start one mask bake over
            # the whole needed source span, and bind blur_track effect clips — the same
            # data the editor's 追従ぼかし produces, so preview/export/re-bake all work.
            tobj = _blur_prompt_to_english(tobj)
            baid = str(b.get("asset_id") or "")
            b_ss = float(b.get("source_start") or 0)
            b_se = float(b.get("source_end") or 0)
            runs: list[list[float]] = []  # [tl0, tl1, src0, src1]
            for vc in video_clips + overlay_clips:
                if str(vc.get("asset_id")) != baid:
                    continue
                v_ss = float(vc.get("source_start") or 0)
                v_se = float(vc.get("source_end") or 0)
                v_ts = float(vc.get("timeline_start") or 0)
                if v_se <= v_ss:
                    continue
                lo = max(v_ss, b_ss) if b_se > b_ss else v_ss
                hi = min(v_se, b_se) if b_se > b_ss else v_se
                if hi - lo < 0.05:
                    continue
                runs.append([v_ts + (lo - v_ss), v_ts + (hi - v_ss), lo, hi])
            if not runs:
                logger.info("target_object %r: asset %s range not on final timeline", tobj, baid)
                continue
            runs.sort()
            merged: list[list[float]] = []
            for r in runs:
                if merged and r[0] - merged[-1][1] < 0.25:
                    merged[-1][1] = max(merged[-1][1], r[1])
                    merged[-1][3] = max(merged[-1][3], r[3])
                else:
                    merged.append(list(r))
            bake = None
            try:
                t_asset = _assets_by_id(room_id).get(baid)
                if t_asset:
                    bake = _ensure_blur_mask_started(
                        room_id, t_asset,
                        {"prompt": tobj, "box": None, "points": None, "keep_ids": None,
                         "feather": None, "dilate": None, "anchor": None},
                        min(r[2] for r in runs), max(r[3] for r in runs))
            except Exception as exc:  # noqa: BLE001
                logger.warning("target_object bake start failed (%r): %s", tobj, exc)
            for m in merged:
                clip_e: dict[str, Any] = {
                    "id": _cid("e"), "track": "effect",
                    # stand-in rectangle until the mask lands (center field of view)
                    "region": {"x": 0.1, "y": 0.1, "width": 0.8, "height": 0.8},
                    "style": str(b.get("style") or "soft"),
                    "timeline_start": round(m[0], 3), "timeline_end": round(m[1], 3),
                }
                if bake:
                    clip_e["blur_track"] = {
                        "asset_id": baid, "key": bake["key"],
                        "bake_start": bake["bake_start"], "bake_end": bake["bake_end"],
                        "prompt": tobj,
                    }
                effect_clips.append(clip_e)
            continue
        region = b.get("region") if isinstance(b.get("region"), dict) else None
        if not region:
            continue
        baid = str(b.get("asset_id") or "")
        bs = float(b.get("source_start") or 0)
        be = float(b.get("source_end") or 0)
        ov = next((o for o in overlays if o["screen_asset_id"] == baid and o["screen_source_end"] > o["screen_source_start"]), None)
        if ov:
            ss, se = ov["screen_source_start"], ov["screen_source_end"]
            span = ov["span_end"] - ov["span_start"]
            def _map(x: float) -> float:
                return ov["span_start"] + (max(ss, min(se, x)) - ss) / (se - ss) * span
            ts, te = round(_map(bs), 3), round(_map(be if be > bs else se), 3)
        else:
            ts, te = 0.0, total
        if te <= ts:
            te = round(ts + 0.5, 3)
        effect_clips.append({
            "id": _cid("e"), "track": "effect", "region": region,
            "style": str(b.get("style") or "soft"),
            "timeline_start": ts, "timeline_end": te,
        })

    seq_out: dict[str, Any] = {
        "version": 1,
        "format": fmt,
        "duration": total,
        "generated_by": "dan_plan",
        # cut parameters used for THIS assembly, so the UI can show the current slider state.
        "cut_params": {"silence_threshold": round(SIL, 3), "lead": round(LEAD, 3), "tail": round(TAIL, 3)},
        # where source time was removed (final-timeline seconds), for the FireCut-style animation.
        "cut_meta": cut_meta,
        "removed_total": round(sum(c["removed"] for c in cut_meta), 3),
        # 役割ごとの常設レーンは廃止: 中身のあるレーンだけ出す（映像メインは
        # タイムラインの土台なので常に出す）。空のオーバーレイ/エフェクト等を
        # 常設していたのは旧5トラック骨組みの名残で、UI に空レーンが並ぶ原因だった。
        "tracks": [
            t
            for t in [
                {"id": "video_1", "type": "video", "label": "Main video", "clips": video_clips},
                {"id": "overlay_1", "type": "overlay", "label": "Overlay/PiP", "clips": overlay_clips},
                {"id": "caption_1", "type": "caption", "label": "Captions", "clips": caption_clips},
                {"id": "audio_1", "type": "audio", "label": "Audio", "clips": audio_clips},
                {"id": "effects_1", "type": "effect", "label": "Blur/Effects", "clips": effect_clips},
            ]
            if t["id"] == "video_1" or t["clips"]
        ],
    }
    if sb_targets or sb_patterns:
        # OCR-follow blur Dan was asked to apply ("○○を隠して"); baked at export (post-pass).
        seq_out["screen_blur"] = {
            "enabled": True,
            "targets": sorted(set(sb_targets)),
            "patterns": sorted(set(sb_patterns)),
            "style": "gaussian",
        }
    if _defer_caption_info is not None:
        # 中間保存はテロップ空で返し、機械分割テロップは設計失敗時の
        # フォールバックとして持ち出す（呼び出し側が後段で差し込む）
        for tr in seq_out["tracks"]:
            if tr.get("id") == "caption_1":
                _defer_caption_info["fallback_clips"] = tr["clips"]
                tr["clips"] = []
                break
        seq_out["_deferred_captions"] = _defer_caption_info
    return seq_out


def _clips_in_scope(sequence: dict[str, Any], regions: list[dict[str, Any]]) -> set[str]:
    """Clip ids that a revision is allowed to touch. If regions is empty, the instruction is
    global -> every clip is in scope. Otherwise only clips overlapping a region's time range
    (and matching track if the region names one)."""
    all_ids: list[tuple[str, dict[str, Any], str]] = []
    for track in sequence.get("tracks") or []:
        ttype = track.get("type")
        for clip in track.get("clips") or []:
            cid = str(clip.get("id") or "")
            if cid:
                all_ids.append((cid, clip, str(ttype or clip.get("track") or "")))
    if not regions:
        return {cid for cid, _c, _t in all_ids}
    scope: set[str] = set()
    for cid, clip, ttype in all_ids:
        cs, ce = float(clip.get("timeline_start") or 0), float(clip.get("timeline_end") or 0)
        for r in regions:
            rs, re = float(r.get("start") or 0), float(r.get("end") if r.get("end") is not None else 1e9)
            rtrack = r.get("track")
            if rtrack and str(rtrack) != ttype:
                continue
            if min(ce, re) - max(cs, rs) > 0.01:  # time overlap
                scope.add(cid)
                break
    return scope


def _revision_needs_agent(text: str) -> bool:
    """Capability-based routing: the fast one-shot patch can only rewrite existing
    clip text/style/times. Anything needing new material, spatial placement,
    generation, structure changes or content understanding goes to the agent.
    Undecidable → agent (the heavier, safer path)."""
    t = str(text or "")
    if re.search(r"ぼかし|ボカシ|モザイク|blur", t, re.I):
        return False  # dedicated SAM-bake fast flow handles these
    agent_kw = (
        r"追加|作成|作って|生成|挿入|入れて|出して|置いて|配置|CTA|ロゴ|画像|イラスト|素材|"
        r"差し替え|置き換え|並び替え|移動|削除|消して|カット|短く|詰めて|伸ば|"
        r"フリーズ|静止|オーバーレイ|PiP|BGM|音楽|効果音|まとめ|要約|構成"
    )
    if re.search(agent_kw, t):
        return True
    fast_kw = r"テロップ|字幕|文字|誤字|タイポ|フォント|色|大きさ|サイズ|スタイル|直して|修正|変えて"
    if re.search(fast_kw, t):
        return False
    return True


def _agent_annotations(instruction: dict[str, Any]) -> list[dict[str, Any]]:
    """revision_regions / annotations → the agent's annotation shape
    {t0,t1,x,y,width,height,note} (normalized canvas coords)."""
    out: list[dict[str, Any]] = []
    for ann in (instruction.get("revision_regions") or []) + (instruction.get("annotations") or []):
        if not isinstance(ann, dict):
            continue
        d = ann.get("data") if isinstance(ann.get("data"), dict) else ann
        out.append({
            "t0": ann.get("start"), "t1": ann.get("end"),
            "x": d.get("x"), "y": d.get("y"),
            "width": d.get("width"), "height": d.get("height"),
            "note": ann.get("note") or "",
        })
    return out


def _sanitize_av_clip_edit(nc: dict[str, Any], orig: dict[str, Any], assets: dict[str, dict[str, Any]] | None) -> None:
    """Guard for LLM-authored clip edits: an asset-backed (video/audio) clip must stay
    playable. Dan once 'extended' a clip by writing source_end BEFORE source_start —
    the implicit-freeze convention then froze the picture while audio wandered. Rule:
    for a non-freeze A/V clip, the source span always equals the timeline span
    (se = ss + (te - ts)), clamped to the asset's real duration (te shrinks with it)."""
    if not nc.get("asset_id") or nc.get("freeze"):
        return
    try:
        ts = float(nc.get("timeline_start") or 0)
        te = float(nc.get("timeline_end") or 0)
        ss = float(nc.get("source_start") or 0)
    except (TypeError, ValueError):
        return
    if nc.get("source_end") is None or te <= ts:
        return
    # explicit freeze by the OLD implicit convention on the ORIGINAL clip stays as-is
    try:
        oss = float(orig.get("source_start") or 0)
        ose = float(orig.get("source_end") or 0)
        if orig.get("source_end") is not None and ose <= oss + 1e-6:
            return
    except (TypeError, ValueError):
        pass
    need = te - ts
    se = ss + need
    asset = (assets or {}).get(str(nc.get("asset_id")))
    meta = asset.get("metadata") if isinstance(asset, dict) and isinstance(asset.get("metadata"), dict) else {}
    try:
        adur = float(meta.get("duration") or 0)
    except (TypeError, ValueError):
        adur = 0.0
    if adur > 0 and se > adur:
        se = adur
        te = ts + max(0.05, se - ss)
    if abs(float(nc.get("source_end") or 0) - se) > 1e-3 or te != float(nc.get("timeline_end") or 0):
        logger.warning(
            "revision clip %s sanitized: src %.3f->%.3f tl %.3f-%.3f",
            nc.get("id"), ss, se, ts, te,
        )
    nc["source_end"] = round(se, 3)
    nc["timeline_end"] = round(te, 3)


def _merge_revision_patch(sequence: dict[str, Any], patch: dict[str, Any], allowed_ids: set[str],
                          assets: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Apply Dan's per-clip revision patch to the sequence, preserving every clip outside the
    allowed scope verbatim. Edits/removes targeting ids NOT in allowed_ids are ignored (this is
    the guard that stops Dan from silently mutating the rest of the timeline)."""
    edits_by_id: dict[str, dict[str, Any]] = {}
    removes: set[str] = set()
    for e in (patch.get("edits") or []):
        if not isinstance(e, dict):
            continue
        cid = str(e.get("id") or "")
        if not cid or cid not in allowed_ids:
            continue  # out-of-scope guard
        if e.get("remove"):
            removes.add(cid)
        else:
            edits_by_id[cid] = e

    EDITABLE = {"text", "style", "timeline_start", "timeline_end", "source_start", "source_end"}
    new_tracks = []
    for track in sequence.get("tracks") or []:
        out_clips = []
        for clip in track.get("clips") or []:
            cid = str(clip.get("id") or "")
            if cid in removes:
                continue
            e = edits_by_id.get(cid)
            if e:
                nc = dict(clip)
                for k in EDITABLE:
                    if k not in e or e[k] is None:
                        continue
                    if k == "style" and isinstance(e[k], dict):
                        # MERGE style fields onto the existing style so an edit that only
                        # changes e.g. position keeps the clip's existing color/size.
                        merged_style = dict(nc.get("style") or {})
                        merged_style.update(e[k])
                        nc[k] = merged_style
                    else:
                        nc[k] = e[k]
                _sanitize_av_clip_edit(nc, clip, assets)
                out_clips.append(nc)
            else:
                out_clips.append(clip)  # untouched, verbatim
        new_tracks.append({**track, "clips": out_clips})

    # New caption clips (text additions) — only accepted when their range is in an allowed region.
    seq2 = {**sequence, "tracks": new_tracks}
    new_caps = patch.get("new_captions") or []
    if new_caps:
        cap_track = next((t for t in new_tracks if t.get("type") == "caption"), None)
        if cap_track is not None:
            n = len(cap_track.get("clips") or [])
            for nc in new_caps:
                if not isinstance(nc, dict) or not str(nc.get("text") or "").strip():
                    continue
                n += 1
                cap_track.setdefault("clips", []).append({
                    "id": f"clip_rev_c{n:03d}", "track": "caption",
                    "text": str(nc.get("text")).strip(),
                    "timeline_start": round(float(nc.get("timeline_start") or 0), 3),
                    "timeline_end": round(float(nc.get("timeline_end") or 0), 3),
                    "style": nc.get("style"),
                })
            cap_track["clips"].sort(key=lambda c: float(c.get("timeline_start") or 0))

    dur = 0.0
    for t in new_tracks:
        for c in t.get("clips") or []:
            dur = max(dur, float(c.get("timeline_end") or 0))
    seq2["duration"] = round(dur, 3)
    return seq2


def _apply_blur_objects(sequence: dict[str, Any], blur_objects: list[dict[str, Any]], room_id: str) -> int:
    """「〜をぼかして」(dan_revise): for each visual-target entry, start SAM mask bakes for
    every asset shown in the requested timeline range and add blur_track effect clips —
    the exact data the editor's 追従ぼかし produces (preview/export/re-bake all work).
    Mutates `sequence`; returns the number of effect clips added."""
    tracks = sequence.get("tracks") or []

    def _place_on_free_lane(clip: dict[str, Any]) -> None:
        """Front-most (display top) non-audio lane with free span; else a new top lane —
        the same no-overlap placement the editor's ◱ uses."""
        t0, t1 = float(clip["timeline_start"]), float(clip["timeline_end"])
        for tr in reversed(tracks):
            if tr.get("type") == "audio" or tr.get("hidden") or tr.get("locked"):
                continue
            cs = tr.get("clips") or []
            if all(float(c.get("timeline_end") or 0) <= t0 + 1e-3
                   or float(c.get("timeline_start") or 0) >= t1 - 1e-3 for c in cs):
                tr.setdefault("clips", []).append(clip)
                return
        idx = max((i for i, tr in enumerate(tracks) if tr.get("type") != "audio"),
                  default=len(tracks) - 1) + 1
        tracks.insert(idx, {"type": "overlay", "clips": [clip]})

    assets = _assets_by_id(room_id)
    seq_dur = max((float(c.get("timeline_end") or 0)
                   for t in tracks for c in (t.get("clips") or [])), default=0.0)
    added = 0
    for bo in blur_objects:
        target = _blur_prompt_to_english(str(bo.get("target") or "").strip())
        if not target:
            continue
        ts = max(0.0, float(bo.get("timeline_start") or 0.0))
        te = float(bo.get("timeline_end") or 0.0) or seq_dur
        te = min(max(te, ts + 0.1), seq_dur or (ts + 0.1))
        # visual clips per asset inside [ts, te] -> merged timeline runs + union source window
        by_asset: dict[str, list[list[float]]] = {}
        for t in tracks:
            if t.get("type") not in {"video", "overlay"} or t.get("hidden"):
                continue
            for c in t.get("clips") or []:
                aid = str(c.get("asset_id") or "")
                v_ss = float(c.get("source_start") or 0)
                v_se = float(c.get("source_end") or 0)
                v_ts = float(c.get("timeline_start") or 0)
                v_te = float(c.get("timeline_end") or 0)
                if not aid or v_se <= v_ss or v_te <= max(ts, v_ts) or min(te, v_te) <= v_ts:
                    continue
                t0, t1 = max(ts, v_ts), min(te, v_te)
                by_asset.setdefault(aid, []).append(
                    [t0, t1, v_ss + (t0 - v_ts), v_ss + (t1 - v_ts)])
        for aid, runs in by_asset.items():
            asset = assets.get(aid)
            if not asset or asset.get("kind") != "video":
                continue
            runs.sort()
            merged: list[list[float]] = []
            for r in runs:
                if merged and r[0] - merged[-1][1] < 0.25:
                    merged[-1][1] = max(merged[-1][1], r[1])
                    merged[-1][3] = max(merged[-1][3], r[3])
                else:
                    merged.append(list(r))
            try:
                bake = _ensure_blur_mask_started(
                    room_id, asset,
                    {"prompt": target, "box": None, "points": None, "keep_ids": None,
                     "feather": None, "dilate": None, "anchor": None},
                    min(r[2] for r in runs), max(r[3] for r in runs))
            except Exception as exc:  # noqa: BLE001
                logger.warning("blur_objects bake start failed (%r/%s): %s", target, aid, exc)
                continue
            for m in merged:
                _place_on_free_lane({
                    "id": f"fxo_{uuid.uuid4().hex[:8]}",
                    "region": {"x": 0.1, "y": 0.1, "width": 0.8, "height": 0.8},
                    "style": "soft",
                    "timeline_start": round(m[0], 3), "timeline_end": round(m[1], 3),
                    "blur_track": {"asset_id": aid, "key": bake["key"],
                                   "bake_start": bake["bake_start"],
                                   "bake_end": bake["bake_end"], "prompt": target},
                })
                added += 1
    return added


def _build_dan_revision(
    room_id: str, user_id: str, job_id: str, instruction: dict[str, Any], instruction_path: Path,
) -> dict[str, Any] | None:
    """Region-scoped partial edit. Dan sees ONLY the in-scope clips + the instruction and
    returns a per-clip patch. Code merges it, preserving everything out of scope."""
    timeline = instruction.get("timeline") if isinstance(instruction.get("timeline"), dict) else {}
    sequence = timeline.get("sequence") if isinstance(timeline.get("sequence"), dict) else None
    if not sequence:
        return None
    regions = instruction.get("revision_regions") or []
    text = str(instruction.get("revision_text") or instruction.get("brief") or "").strip()
    allowed = _clips_in_scope(sequence, regions)

    # Compact view of the in-scope clips for Dan (id + what's editable).
    scope_view = []
    for track in sequence.get("tracks") or []:
        for clip in track.get("clips") or []:
            cid = str(clip.get("id") or "")
            if cid not in allowed:
                continue
            scope_view.append({
                "id": cid, "track": track.get("type"),
                "timeline_start": clip.get("timeline_start"), "timeline_end": clip.get("timeline_end"),
                **({"text": clip.get("text")} if clip.get("text") is not None else {}),
                **({"style": clip.get("style")} if clip.get("style") is not None else {}),
            })
    region_desc = "\n".join(
        f"- {r.get('intent') or 'edit'} {r.get('start')}s〜{r.get('end')}s: {r.get('note') or ''}"
        for r in regions
    ) or "(範囲指定なし＝指示は全体に適用)"

    prompt = f"""
You are DAN, doing a PARTIAL, non-destructive edit of an existing video timeline. You may ONLY
edit the clips listed below (they are the ones the user's instruction/regions touch). Everything
else in the timeline is preserved automatically — do NOT try to change anything not listed.

USER INSTRUCTION (text):
{text or '(なし)'}

INSTRUCTION REGIONS (timeline seconds):
{region_desc}

EDITABLE CLIPS (only these ids may be changed):
{json.dumps(scope_view, ensure_ascii=False, indent=2)}

Return ONE json object with your edits (and nothing after it). Only reference ids from the list.
{{
  "edits": [
    {{"id": "<clip id>", "text": "新しいテロップ or 省略", "style": {{"color":"#RRGGBB","fontSize":1.2,"position":"top|center|bottom","bold":true,"outlineColor":"#RRGGBB","outlineWidth":1.0}}, "timeline_start": <sec or 省略>, "timeline_end": <sec or 省略>, "remove": true/false}}
  ],
  "new_captions": [ {{"text": "...", "timeline_start": <sec>, "timeline_end": <sec>}} ],
  "blur_objects": [ {{"target": "<SHORT ENGLISH noun phrase for the VISUAL thing to blur. Use '<noun> in <attribute>' form, e.g. 'person in red shirt', 'license plate', 'face' — NEVER the word 'wearing'>", "timeline_start": <sec>, "timeline_end": <sec>}} ]
}}
Rules:
- 「〜をぼかして/隠して」で見た目の物体（人・顔・服装で特定された人・ナンバー・商品など）を指され
  たら "blur_objects" を出す。target はあなたが英語の短い名詞句に翻訳する。timeline_start/end は
  ユーザーが範囲を指定していればその範囲、なければタイムライン全体。AIトラッカーが該当する物体を
  全部追跡してぼかす（blur_objects は視覚的な物体専用。特定の文字列はここでは扱わない）。
- Caption text/style/position/size: edit the caption clip's fields.
- IMPORTANT — style is MERGED, not replaced: only include the style fields you are CHANGING.
  The clip's other existing style fields (shown above) are kept automatically. e.g. to move a
  red, large caption to the center, return only {{"style": {{"position": "center"}}}} — do NOT
  re-send color/fontSize; they are preserved. Never blank out a field the user didn't mention.
- "この部分を消して/カット": set remove:true on the clips in that range.
- Trim timing with timeline_start/timeline_end (seconds on the timeline).
- Only output ids from EDITABLE CLIPS. Output valid JSON, json LAST.
""".strip()

    async def run_dan(prompt_text: str) -> str:
        from app.agent.cli_runner import process_message_cli, CLI_WORKSPACE
        chunks: list[str] = []
        async for event in process_message_cli(
            room_id=room_id, user_id=user_id, content=prompt_text,
            project_title=str(instruction.get("content_title") or "Revision"),
            project_description=text, project_status="in_progress",
            skip_save=True, skip_resume=True, cwd=str(CLI_WORKSPACE),
        ):
            et = str(event.get("type") or "")
            if et in {"text", "reasoning", "tool_use", "result", "error"}:
                _append_job_event(room_id, job_id, {"type": et, "text": str(event.get("text") or event.get("message") or "")[:4000], "name": event.get("name") or event.get("tool_name")})
            if et in {"text", "result"} and event.get("text"):
                chunks.append(str(event.get("text")))
        return "\n".join(chunks).strip()

    output = asyncio.run(run_dan(prompt))
    patch = _extract_json_object(output)
    if not isinstance(patch, dict):
        return None
    assets_by_id = {str(a.get("id")): a for a in _read_assets(room_id) if isinstance(a, dict)}
    merged = _merge_revision_patch(sequence, patch, allowed, assets_by_id)
    # visual-object blur requests ride the same patch: start SAM bakes + bind effect clips
    blur_objects = patch.get("blur_objects") if isinstance(patch.get("blur_objects"), list) else []
    if merged and blur_objects:
        n_blur = _apply_blur_objects(merged, blur_objects, room_id)
        if n_blur:
            _append_job_event(room_id, job_id, {
                "type": "status",
                "text": f"追従ぼかしを{n_blur}箇所に適用（AIが対象を追跡中。ベイク完了までプレビューは仮矩形）。",
            })
    _append_job_event(room_id, job_id, {"type": "status", "text": f"部分編集を適用（対象クリップ {len(allowed)}個・範囲外は保持）。"})
    return merged


def _higgsfield_result_url(value: Any) -> str | None:
    """Find the delivered video URL in the CLI's version-dependent JSON shape."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower() in {"url", "video_url", "download_url"} and isinstance(item, str) and item.startswith("http"):
                return item
            found = _higgsfield_result_url(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _higgsfield_result_url(item)
            if found:
                return found
    return None


def _run_higgsfield_generation_job(room_id: str, job_id: str, content_id: str, instruction: dict[str, Any]) -> None:
    """Generate, register, and place one editable Higgsfield video clip."""
    _update_job(room_id, job_id, {"status": "running"})
    _update_content(room_id, content_id, {"status": "running"})
    try:
        # .cmdシム経由では改行入り引数が後続引数ごと切断されるため空白に潰す
        prompt = " ".join(str(instruction.get("prompt") or "").split())
        model = str(instruction.get("model") or "seedance_2_0")
        aspect = str(instruction.get("aspect_ratio") or "9:16")
        duration = int(float(instruction.get("duration") or 5))
        if not prompt:
            raise RuntimeError("生成指示を入力してください")
        if model not in {"seedance_2_5", "seedance_2_0", "kling3_0"}:
            raise RuntimeError("Unsupported Higgsfield model")
        if aspect not in {"9:16", "16:9", "1:1"}:
            aspect = "9:16"
        # A content may be 30 seconds while the timeline still stays fully editable.
        # Seedance 2.5 is the provider's current long-clip option; Kling stays short.
        allowed_durations = {"seedance_2_5": (5, 10, 15, 30), "seedance_2_0": (5, 10, 15), "kling3_0": (5, 10)}
        choices = allowed_durations[model]
        duration = min(choices, key=lambda value: abs(value - duration))

        job_dir = _room_dir(room_id) / "jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        display_model = {"seedance_2_5": "Seedance 2.5", "seedance_2_0": "Seedance 2.0", "kling3_0": "Kling 3.0"}[model]
        _append_job_event(room_id, job_id, {"type": "status", "text": f"Higgsfield（{display_model}・{duration}秒）に生成を依頼しました…"})
        from app.services.higgsfield_cli import higgsfield_cli
        cmd = [higgsfield_cli(), "generate", "create", model, "--prompt", prompt, "--duration", str(duration), "--wait", "--json"]
        if model == "seedance_2_5":
            dimensions = {"9:16": (720, 1280), "16:9": (1280, 720), "1:1": (720, 720)}[aspect]
            # width/heightだけだとサーバー側でaspect_ratio既定値(16:9)が勝つ(2026-08-21実測) — 両方渡す
            cmd.extend(["--width", str(dimensions[0]), "--height", str(dimensions[1]), "--aspect_ratio", aspect, "--resolution", "720p", "--generate_audio", "true"])
        else:
            cmd.extend(["--aspect_ratio", aspect])
        if model == "seedance_2_0":
            cmd.extend(["--resolution", "720p"])
        # Existing photos/videos are optional reference material, never a switch that
        # disables AI. The CLI uploads local paths on demand.
        ref_ids = [str(value) for value in instruction.get("reference_asset_ids") or []]
        for asset in _read_assets(room_id):
            if str(asset.get("id")) not in ref_ids:
                continue
            path = asset.get("local_path") or asset.get("proxy_path")
            if not path or not Path(str(path)).exists():
                continue
            kind = asset.get("kind")
            if kind == "image":
                cmd.extend(["--image", str(path)])
            elif kind == "video" and model != "kling3_0":
                cmd.extend(["--video", str(path)])
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # CLIはUTF-8を吐く。既定のcp932で読むとreaderスレッドが死にstdoutがNoneになる
        completed = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1260, creationflags=flags)
        if completed.returncode != 0:
            raise RuntimeError((completed.stderr or completed.stdout or "Higgsfield generation failed")[-700:])
        try:
            result_data = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Higgsfield の応答を読み取れませんでした") from exc
        source_url = _higgsfield_result_url(result_data)
        if not source_url:
            raise RuntimeError("Higgsfield の生成結果に動画URLがありません")

        _append_job_event(room_id, job_id, {"type": "status", "text": "生成が完了しました。編集用素材を登録しています…"})
        out_path = job_dir / "higgsfield.mp4"
        with urllib.request.urlopen(source_url, timeout=180) as response, out_path.open("wb") as output:
            shutil.copyfileobj(response, output)
        if not out_path.exists() or out_path.stat().st_size < 1024:
            raise RuntimeError("生成動画のダウンロードに失敗しました")
        asset = _add_generated_video_asset(
            room_id, out_path, filename=f"higgsfield_{job_id[:8]}.mp4",
            metadata={**_probe_video(out_path), "provider": "higgsfield", "model": model, "prompt": prompt, "source_url": source_url},
        )

        contents = _read_contents(room_id)
        content = next((item for item in contents if str(item.get("id")) == str(content_id)), None)
        if not content:
            raise RuntimeError("Content not found")
        timeline = dict(content.get("timeline") or {})
        annotation = instruction.get("annotation") if isinstance(instruction.get("annotation"), dict) else {}
        # The editor removes the one-shot annotation after the job is accepted. Do the
        # same server-side so a fast worker can never write an old polling snapshot back.
        consumed_id = str(annotation.get("id") or "")
        if consumed_id and isinstance(timeline.get("annotations"), list):
            timeline["annotations"] = [a for a in timeline["annotations"] if not isinstance(a, dict) or str(a.get("id")) != consumed_id]
        sequence = dict(timeline.get("sequence") or {})
        tracks = list(sequence.get("tracks") or [])
        start = max(0.0, float(annotation.get("start") or instruction.get("timeline_start") or 0))
        requested_end = annotation.get("end") if annotation.get("end") is not None else instruction.get("timeline_end")
        asset_duration = float((asset.get("metadata") or {}).get("duration") or duration)
        end = float(requested_end) if requested_end is not None else start + min(duration, asset_duration)
        end = max(start + 0.1, min(end, start + max(0.1, asset_duration)))
        position = None
        data = annotation.get("data") if isinstance(annotation.get("data"), dict) else {}
        if annotation.get("kind") == "rect" and all(key in data for key in ("x", "y", "width", "height")):
            position = {key: float(data[key]) for key in ("x", "y", "width", "height")}
        track = {"id": f"video_higgsfield_{job_id[:8]}", "type": "video", "label": "Higgsfield", "clips": []}
        link_id = f"lk_hf_{job_id[:8]}"
        clip = {
            "id": f"clip_higgsfield_{job_id[:8]}", "asset_id": asset["id"], "label": "Higgsfield generated",
            "source_start": 0, "source_end": round(end - start, 3),
            "timeline_start": round(start, 3), "timeline_end": round(end, 3),
            "track": "video", "composition": "overlay" if position else "fullscreen",
            # 素材本来のフレーム全体を保持する（coverで枠に切り抜かない）— エディタのD&Dと同じ既定
            "fit": "contain", "link_id": link_id,
            **({"position": position} if position else {}),
        }
        track["clips"].append(clip)
        tracks.append(track)
        # 生成音声があるならaudioトラックにリンク済みクリップを置く（無いと無音になる）
        if (asset.get("metadata") or {}).get("audio_codec"):
            aclip = {
                "id": f"clip_higgsfield_a_{job_id[:8]}", "asset_id": asset["id"],
                "source_start": 0, "source_end": round(end - start, 3),
                "timeline_start": round(start, 3), "timeline_end": round(end, 3),
                "link_id": link_id,
            }
            atrack = next((t for t in tracks if t.get("type") == "audio"), None)
            if atrack is None:
                atrack = {"id": f"audio_higgsfield_{job_id[:8]}", "type": "audio", "clips": []}
                tracks.append(atrack)
            atrack.setdefault("clips", []).append(aclip)
        sequence["tracks"] = tracks
        sequence["duration"] = max(float(sequence.get("duration") or 0), end)
        timeline["sequence"] = sequence
        asset_ids = [str(v) for v in (content.get("asset_ids") or [])]
        if asset["id"] not in asset_ids:
            asset_ids.append(asset["id"])
        _update_content(room_id, content_id, {"timeline": timeline, "asset_ids": asset_ids, "status": "ready"})
        result = {"asset_id": asset["id"], "clip_id": clip["id"], "timeline_start": clip["timeline_start"], "timeline_end": clip["timeline_end"], "model": model}
        _append_job_event(room_id, job_id, {"type": "status", "text": "素材登録と映像レーンへの配置が完了しました。タイムライン上で手動調整できます。"})
        _update_job(room_id, job_id, {"status": "done", "result": result, "error": None})
    except Exception as exc:  # noqa: BLE001
        logger.exception("Higgsfield generation failed room=%s job=%s", room_id, job_id)
        message = str(exc)
        _append_job_event(room_id, job_id, {"type": "error", "text": message})
        _update_job(room_id, job_id, {"status": "failed", "error": message})
        _update_content(room_id, content_id, {"status": "failed"})


def _higgsfield_url_fallback(model: str, prompt: str) -> str | None:
    """CLIの--wait応答から動画URLが取れなかった時の引き当て。
    生成自体は成功していることがある（gemini_omniで実測）ため、ジョブ一覧から
    同モデル・同プロンプト先頭一致の直近完了分を探す。"""
    try:
        from app.services.higgsfield_cli import higgsfield_cli
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        lst = subprocess.run([higgsfield_cli(), "generate", "list", "--json"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=60, creationflags=flags)
        for item in json.loads(lst.stdout or "[]"):
            if (item.get("job_set_type") == model and item.get("status") == "completed"
                    and item.get("result_url")):
                p = str((item.get("params") or {}).get("prompt") or "")
                if p[:40] == prompt[:40]:
                    return str(item["result_url"])
    except Exception:  # noqa: BLE001
        logger.warning("higgsfield url fallback failed", exc_info=True)
    return None


def _run_clip_regen_job(room_id: str, job_id: str, content_id: str, instruction: dict[str, Any]) -> None:
    """選択中クリップへの指示（プロンプト）でそのクリップを生成し直し、同じ枠に置き替える。

    - 長さはクリップ長の切り上げ整数秒をモデル対応刻みへスナップ（トリムはしない方針）
    - 既存クリップのソース中間フレームを参照画像として渡す（Seedance/Kling。Omniはプロンプトのみ）
    - 周辺テロップ文をプロンプトへ文脈として添える
    - 置き替えは同じ枠（位置・fit・リンク維持）。旧素材はライブラリに残る
    """
    _update_job(room_id, job_id, {"status": "running"})
    _update_content(room_id, content_id, {"status": "running"})
    try:
        from app.services.higgsfield_cli import cli_arg_safe, higgsfield_cli
        prompt = " ".join(str(instruction.get("prompt") or "").split())
        model = str(instruction.get("model") or "seedance_2_5")
        clip_id = str(instruction.get("clip_id") or "")
        if not prompt:
            raise RuntimeError("生成指示（プロンプト）を入力してください")
        if model not in {"seedance_2_5", "seedance_2_0", "kling3_0", "gemini_omni"}:
            raise RuntimeError("Unsupported model")

        contents = _read_contents(room_id)
        content = next((c for c in contents if str(c.get("id")) == str(content_id)), None)
        if not content:
            raise RuntimeError("Content not found")
        timeline = dict(content.get("timeline") or {})
        sequence = dict(timeline.get("sequence") or {})
        tracks = sequence.get("tracks") or []
        clip = None
        for tr in tracks:
            for c in tr.get("clips") or []:
                if str(c.get("id")) == clip_id:
                    clip = c
        if clip is None:
            raise RuntimeError("対象クリップが見つかりません")
        ts, te = float(clip.get("timeline_start") or 0), float(clip.get("timeline_end") or 0)
        clip_len = max(1.0, te - ts)

        import math
        # 生成尺: 既定はクリップ長の切り上げ。instruction.duration で明示上書き可
        # （残高調整や「枠より短く作って後半は静止でよい」等の用途）。
        want = int(instruction.get("duration") or math.ceil(clip_len))
        allowed = {
            "seedance_2_5": (5, 10, 15, 30),
            "seedance_2_0": (5, 10, 15),
            "kling3_0": (5, 10),
        }
        if model == "gemini_omni":
            duration = max(2, min(10, want))  # API上限10秒（11でInput should be <= 10を実測）
        else:
            choices = [d for d in allowed[model] if d >= want] or [allowed[model][-1]]
            duration = choices[0]

        fmt = str(sequence.get("format") or timeline.get("format") or "9:16")
        aspect = fmt if fmt in {"9:16", "16:9", "1:1"} else ("9:16" if fmt == "4:5" else "9:16")
        if model == "gemini_omni" and aspect == "1:1":
            aspect = "9:16"

        # 周辺テロップを文脈として添える（±5秒に重なるテキスト）
        ctx: list[str] = []
        for tr in tracks:
            for c in tr.get("clips") or []:
                txt = str(c.get("text") or "").strip()
                if txt and float(c.get("timeline_start") or 0) < te + 5 and float(c.get("timeline_end") or 0) > ts - 5:
                    ctx.append(txt.replace("\n", " ")[:60])
        full_prompt = prompt
        if ctx:
            full_prompt += " （場面の文脈テロップ: " + " / ".join(ctx[:4]) + "）"
        full_prompt = cli_arg_safe(full_prompt)

        job_dir = _room_dir(room_id) / "jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        # 参照フレーム: 対象クリップのソース中間フレーム
        ref_path: Path | None = None
        if model != "gemini_omni":
            asset = next((a for a in _read_assets(room_id) if str(a.get("id")) == str(clip.get("asset_id"))), None)
            src = (asset or {}).get("local_path") or (asset or {}).get("proxy_path")
            if src and Path(str(src)).exists():
                ss = float(clip.get("source_start") or 0)
                se = float(clip.get("source_end") or (ss + clip_len))
                mid = (ss + se) / 2.0
                ref_path = job_dir / "ref.jpg"
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.run(
                    [_ffmpeg(), "-y", "-ss", f"{mid:.3f}", "-i", str(src), "-vframes", "1", str(ref_path)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=creationflags, check=False,
                )
                if not ref_path.exists() or ref_path.stat().st_size < 1024:
                    ref_path = None

        display = {"seedance_2_5": "Seedance 2.5", "seedance_2_0": "Seedance 2.0",
                   "kling3_0": "Kling 3.0", "gemini_omni": "Gemini Omni Flash"}[model]
        _append_job_event(room_id, job_id, {"type": "status", "text": f"{display}（{duration}秒）でクリップを生成し直しています…"})
        cmd = [higgsfield_cli(), "generate", "create", model, "--prompt", full_prompt,
               "--duration", str(duration), "--wait", "--wait-timeout", "20m", "--json"]
        if model == "seedance_2_5":
            dims = {"9:16": (720, 1280), "16:9": (1280, 720), "1:1": (720, 720)}[aspect]
            cmd += ["--width", str(dims[0]), "--height", str(dims[1]), "--aspect_ratio", aspect,
                    "--resolution", "720p", "--generate_audio", "true"]
        else:
            cmd += ["--aspect_ratio", aspect]
        if model == "seedance_2_0":
            cmd += ["--resolution", "720p"]
        if ref_path is not None:
            cmd += ["--image", str(ref_path)]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        completed = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=1260, creationflags=flags)
        if completed.returncode != 0:
            raise RuntimeError((completed.stderr or completed.stdout or "generation failed")[-700:])
        (job_dir / "cli_output.json").write_text(completed.stdout or "", encoding="utf-8")
        try:
            result_data = json.loads(completed.stdout)
        except json.JSONDecodeError:
            result_data = {}
        source_url = _higgsfield_result_url(result_data) or _higgsfield_url_fallback(model, full_prompt)
        if not source_url:
            raise RuntimeError("生成結果に動画URLがありません")

        _append_job_event(room_id, job_id, {"type": "status", "text": "生成完了。クリップを置き替えています…"})
        out_path = job_dir / "regen.mp4"
        with urllib.request.urlopen(source_url, timeout=180) as response, out_path.open("wb") as output:
            shutil.copyfileobj(response, output)
        if not out_path.exists() or out_path.stat().st_size < 1024:
            raise RuntimeError("生成動画のダウンロードに失敗しました")
        asset = _add_generated_video_asset(
            room_id, out_path, filename=f"regen_{job_id[:8]}.mp4",
            metadata={**_probe_video(out_path), "provider": "higgsfield", "model": model,
                      "prompt": prompt, "source_url": source_url, "regen_of_clip": clip_id},
        )
        gen_dur = float((asset.get("metadata") or {}).get("duration") or duration)

        # 同じ枠に置き替え（位置・fit・リンクは維持。旧素材はライブラリに残る）
        contents = _read_contents(room_id)
        content = next((c for c in contents if str(c.get("id")) == str(content_id)), None)
        timeline = dict((content or {}).get("timeline") or {})
        sequence = dict(timeline.get("sequence") or {})
        link_id = clip.get("link_id")
        for tr in sequence.get("tracks") or []:
            for c in tr.get("clips") or []:
                if str(c.get("id")) == clip_id:
                    c["asset_id"] = asset["id"]
                    c["source_start"] = 0
                    c["source_end"] = round(min(gen_dur, float(c.get("timeline_end") or 0) - float(c.get("timeline_start") or 0)), 3)
                    c["fit"] = "contain"
                elif link_id and c.get("link_id") == link_id and str(tr.get("type")) == "audio":
                    # リンク音声も新素材へ（新素材に音が無ければ無音になるだけで安全）
                    c["asset_id"] = asset["id"]
                    c["source_start"] = 0
                    c["source_end"] = round(min(gen_dur, float(c.get("timeline_end") or 0) - float(c.get("timeline_start") or 0)), 3)
        timeline["sequence"] = sequence
        asset_ids = [str(v) for v in ((content or {}).get("asset_ids") or [])]
        if asset["id"] not in asset_ids:
            asset_ids.append(asset["id"])
        _update_content(room_id, content_id, {"timeline": timeline, "asset_ids": asset_ids, "status": "ready"})
        _append_job_event(room_id, job_id, {"type": "status", "text": "クリップを置き替えました。旧素材はライブラリに残っています。"})
        _update_job(room_id, job_id, {"status": "done", "result": {"asset_id": asset["id"], "clip_id": clip_id, "model": model, "duration": duration}, "error": None})
    except Exception as exc:  # noqa: BLE001
        logger.exception("clip regen failed room=%s job=%s", room_id, job_id)
        _append_job_event(room_id, job_id, {"type": "error", "text": str(exc)})
        _update_job(room_id, job_id, {"status": "failed", "error": str(exc)})
        _update_content(room_id, content_id, {"status": "ready"})


def _run_production_job(room_id: str, job_id: str, content_id: str, instruction: dict[str, Any], user_id: str) -> None:
    # Higgsfield is deliberately a first-class production job instead of a synchronous
    # HTTP request: a real video generation can take several minutes, while the existing
    # job/event polling UI keeps the editor usable and reports its terminal state.
    if instruction.get("mode") == "higgsfield_generate":
        _run_higgsfield_generation_job(room_id, job_id, content_id, instruction)
        return
    if instruction.get("mode") == "clip_regen":
        _run_clip_regen_job(room_id, job_id, content_id, instruction)
        return
    _update_job(room_id, job_id, {"status": "running"})
    # NEVER blow away the stored timeline with an empty/partial instruction payload —
    # a job posted without a full timeline (e.g. plain export test) must not wipe the
    # user's edit (this exact accident deleted a rebuilt 324-clip timeline once)
    def _timeline_patch() -> dict:
        tl = instruction.get("timeline")
        if isinstance(tl, dict) and isinstance(tl.get("sequence"), dict) and tl["sequence"].get("tracks"):
            return {"timeline": tl}
        return {}

    _update_content(room_id, content_id, {"status": "running", **_timeline_patch()})
    job_dir = _room_dir(room_id) / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    instruction_path = job_dir / "timeline_instruction.json"
    task_path = job_dir / "DAN_TASK.md"
    dan_timeline_path = job_dir / "dan_timeline.json"
    try:
        instruction_path.write_text(json.dumps(instruction, ensure_ascii=False, indent=2), encoding="utf-8")
        annotations = ((instruction.get("timeline") or {}).get("annotations") or [])
        mode = instruction.get("mode") or "timeline_instruction"
        source_assets = instruction.get("source_assets") or []
        brief = instruction.get("brief") or ((instruction.get("timeline") or {}).get("brief") if isinstance(instruction.get("timeline"), dict) else "")
        task_lines = [
            "# Production Job",
            "",
            "Use the editor timeline tools for timeline changes. Load specialist workflows when their capabilities are needed for the requested work.",
            "Make the best edit decisions from the selected assets, brief, and timeline state.",
            "The production-state JSON is the UI handoff, not a restriction on how you work.",
            "",
            f"- content_id: {content_id}",
            f"- mode: {mode}",
            f"- annotation_count: {len(annotations)}",
            f"- instruction_json: {instruction_path}",
            "",
            "## Brief",
            "",
            str(brief or "").strip() or "(none)",
            "",
            "## Source Assets",
            "",
        ]
        for asset in source_assets:
            if isinstance(asset, dict):
                task_lines.append(
                    f"- {asset.get('id')}: {asset.get('filename') or asset.get('local_path') or ''} "
                    f"({asset.get('kind')}, {asset.get('source_type')})"
                )
                if asset.get("local_path"):
                    task_lines.append(f"  - local_path: {asset.get('local_path')}")
                if asset.get("proxy_path"):
                    task_lines.append(f"  - proxy_path: {asset.get('proxy_path')}")
        task_lines.extend([
            "",
            "## Required Output",
            "",
            (
                "Produce the best production-state handoff for the workspace. Create previews or helper files if they are useful, and always write the final state JSON for the UI."
                if mode == "dan_edit"
                else (
                    "Apply the requested changes to the editor timeline. Verify the affected result and report it. Export a video when requested or when needed to verify a result that cannot be checked in the editor."
                    if mode == "dan_revise"
                    else "Render a revised video only for the requested timeline/export job."
                )
            ),
            "",
            "## Timeline Notes",
            "",
        ])
        for index, annotation in enumerate(annotations, start=1):
            task_lines.append(
                f"{index}. {annotation.get('intent')} {annotation.get('start')}s-{annotation.get('end')}s: {annotation.get('note') or ''}"
            )
        task_path.write_text("\n".join(task_lines), encoding="utf-8")
        _append_job_event(room_id, job_id, {"type": "status", "text": "Dan production job started."})
        sequence_result = None
        timeline_result = None
        render_result = None
        dan_render_path = job_dir / f"{job_id}_dan_render.mp4"
        agent_committed = False
        if mode == "dan_edit":
            timeline_result = _build_dan_timeline(
                room_id, user_id, job_id, instruction, instruction_path, dan_timeline_path, dan_render_path
            )
            if timeline_result:
                sequence_result = timeline_result.get("sequence") if isinstance(timeline_result.get("sequence"), dict) else None
            # Primary deliverable is the finished video Dan rendered. Register it so the UI shows it.
            if dan_render_path.exists() and dan_render_path.stat().st_size > 0:
                output_asset = _add_generated_video_asset(
                    room_id, dan_render_path, filename=f"dan_{content_id[:8]}_{job_id[:8]}.mp4"
                )
                _attach_output_asset(room_id, content_id, job_id, output_asset, dan_render_path, kind="dan_render")
                probed = _probe_video(dan_render_path)
                render_result = {
                    "output_asset_id": output_asset["id"],
                    "output_path": str(dan_render_path),
                    "output_url": output_asset.get("proxy_url"),
                    "render_size": f"{probed.get('width')}x{probed.get('height')}",
                }
                _append_job_event(room_id, job_id, {"type": "status", "text": "Dan rendered and registered the finished video."})
            if not render_result and not sequence_result:
                raise RuntimeError("Dan did not produce a rendered video or an editable timeline")
        elif mode == "dan_plan":
            # Timeline-first: Dan emits editing DECISIONS, code assembles the exact
            # sequence. No MP4 is rendered (the timeline is the deliverable).
            decisions, transcripts = _build_dan_plan(room_id, user_id, job_id, instruction, instruction_path)
            if not decisions:
                raise RuntimeError("Dan did not produce usable editing decisions")
            fmt = str((instruction.get("timeline") or {}).get("format") or instruction.get("format") or "9:16")
            plan_brief = str((instruction.get("timeline") or {}).get("brief") or instruction.get("brief") or "")
            # 専任パス: 言い直し・フィラーの検出は構成判断と分離して全文を精査させる
            # （計画と同時にやらせると漏れる。検出結果は decisions.cuts に合流し、
            #   既存の組み立てがそのまま尊重する）
            _append_job_event(room_id, job_id, {"type": "status", "text": "不要部分（言い直し・フィラー）をダンが検出しています…"})
            removals = _detect_removals_with_llm(
                transcripts, brief=plan_brief, room_id=room_id, job_id=job_id
            )
            if removals:
                decisions["cuts"] = list(decisions.get("cuts") or []) + removals
                removed_total = sum(float(r["end"]) - float(r["start"]) for r in removals)
                _append_job_event(room_id, job_id, {
                    "type": "status",
                    "text": f"不要部分 {len(removals)}箇所を検出（計{removed_total:.1f}秒）",
                })
            else:
                _append_job_event(room_id, job_id, {
                    "type": "status",
                    "text": "不要部分の追加検出なし（計画のカットのみ使用）",
                })
            sequence_result = _assemble_sequence_from_decisions(
                decisions, transcripts, room_id, fmt, brief=plan_brief, job_id=job_id,
                defer_captions=True,
            )
            if not sequence_result:
                raise RuntimeError("Could not assemble a timeline from the decisions")
            deferred_caps = sequence_result.pop("_deferred_captions", None)
            # ライブ組み上がり表示: テロップ設計（数分）を待たずに、カット済みの
            # タイムラインを先にコンテンツへ保存する。エディタは running 中の
            # 外部更新を検知して段階的に表示する。status は running のまま。
            stage_timeline = dict(instruction.get("timeline") or {})
            stage_timeline["sequence"] = sequence_result
            stage_timeline["decisions"] = decisions
            _update_content(room_id, content_id, {"timeline": stage_timeline})
            _append_job_event(room_id, job_id, {"type": "status", "text": "カット済みタイムラインを反映しました（テロップはこの後に載ります）。"})
            if deferred_caps:
                _append_job_event(room_id, job_id, {"type": "status", "text": "テロップをダンが設計しています…"})
                caption_clips: list[dict[str, Any]] = []
                try:
                    design = _design_captions_with_llm(
                        deferred_caps["all_words"],
                        brief=deferred_caps.get("brief"),
                        context_terms=deferred_caps.get("context_terms") or [],
                        room_id=room_id,
                        job_id=job_id,
                    )
                except Exception:  # noqa: BLE001
                    design = None
                if design:
                    _cap_n = [0]
                    def _cap_id() -> str:
                        _cap_n[0] += 1
                        return f"clip_cd{_cap_n[0]:03d}_{uuid.uuid4().hex[:6]}"
                    caption_clips = _caption_clips_from_design(
                        design, deferred_caps["all_words"], make_id=_cap_id
                    )
                else:
                    _append_job_event(room_id, job_id, {"type": "status", "text": "テロップ設計をスキップ（自動区切りで生成）"})
                    caption_clips = deferred_caps.get("fallback_clips") or []
                for tr in sequence_result.get("tracks", []):
                    if tr.get("id") == "caption_1":
                        tr["clips"] = caption_clips
                        break
            # Keep the decisions on the content so the cut-adjust UI can re-assemble with a new
            # silence threshold / pads later (no re-running Dan or Whisper).
            timeline_result = {"sequence": sequence_result, "decisions": decisions}
            dan_timeline_path.write_text(
                json.dumps({"decisions": decisions, "sequence": sequence_result}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            _append_job_event(room_id, job_id, {"type": "status", "text": "編集判断からタイムラインを組み立てました（MP4は未生成）。"})
        elif mode == "dan_revise":
            # Partial, non-destructive edit. Capability routing:
            #  - light text/style tweaks -> fast one-shot patch (seconds)
            #  - anything needing new material / structure / generation / content
            #    understanding -> full agent on a DRAFT, committed once with CAS
            revision_text = str(instruction.get("revision_text") or instruction.get("brief") or "")
            if _is_caption_generation_request(revision_text) and not instruction.get('editor_guarded'):
                merged = _build_caption_generation(room_id, job_id, instruction)
            elif instruction.get('editor_guarded') or _revision_needs_agent(revision_text):
                from app.services.timeline_agent import run_timeline_agent
                _append_job_event(room_id, job_id, {"type": "status", "text": "編集エージェントで実行します（動画内容を理解して編集・数分かかることがあります）"})
                agent_res = run_timeline_agent(
                    room_id=room_id, user_id=user_id, content_id=content_id, job_id=job_id,
                    instruction=revision_text,
                    annotations=_agent_annotations(instruction),
                    selected_clips=[c for c in (instruction.get("selected_clips") or []) if isinstance(c, dict)],
                    expected_hash=instruction.get('editor_expected_hash'),
                    resume_draft_id=instruction.get('resume_draft_id'),
                    preparation_only=bool(instruction.get('preparation_only')),
                    presentation_only=bool(instruction.get('presentation_only')),
                    on_event=lambda e: _append_job_event(room_id, job_id, e),
                )
                _update_job(room_id,job_id,{'result':agent_res})
                if not agent_res.get("ok"):
                    raise RuntimeError("エージェント編集は反映されませんでした: " + "; ".join((agent_res.get("problems") or ["unknown"])[:3]))
                agent_committed = True
                # the commit already wrote contents.json — reload for bookkeeping
                merged = None
                for c in _read_contents(room_id):
                    if str(c.get("id")) == str(content_id):
                        tl = c.get("timeline") if isinstance(c.get("timeline"), dict) else {}
                        merged = tl.get("sequence") if isinstance(tl.get("sequence"), dict) else None
                if not merged:
                    raise RuntimeError("反映後のタイムラインが読めませんでした")
                if agent_res.get("summary"):
                    _append_job_event(room_id, job_id, {"type": "text", "text": str(agent_res["summary"])[:2000]})
            else:
                merged = _build_dan_revision(room_id, user_id, job_id, instruction, instruction_path)
            if not merged:
                raise RuntimeError("部分編集の適用に失敗しました（対象クリップなし or 差分なし）")
            sequence_result = merged
            timeline_result = {"sequence": merged}
            _append_job_event(room_id, job_id, {"type": "status", "text": "制作処理の結果を保存しました。タイムラインへの反映有無は結果に記録しています。"})
        if timeline_result and sequence_result:
            existing = next((c.get('timeline') or {} for c in _read_contents(room_id) if str(c.get('id')) == str(content_id)), {})
            timeline = dict(existing) if agent_committed else _prepared_timeline(existing, instruction.get('timeline') or {}, timeline_result, sequence_result)
            instruction["timeline"] = timeline
            instruction_path.write_text(json.dumps(instruction, ensure_ascii=False, indent=2), encoding="utf-8")
            # The agent already committed with CAS. A bookkeeping write here would
            # discard metadata and could overwrite a subsequent manual edit.
            if not agent_committed:
                _update_content(room_id, content_id, {"timeline": timeline})
        if mode in {"render_timeline", "export", "blur_render"}:
            # Preview-parity first: the native compositor renders exactly what the
            # editor preview shows. FFmpeg re-creation only when native isn't applicable.
            # One automatic retry: a transient hiccup (decoder/encoder process dying
            # once) must self-heal instead of surfacing to the user — a real defect
            # will fail twice with the same recorded reason.
            try:
                render_result = _native_export_job(room_id, job_id, content_id, instruction, job_dir)
            except Exception as first_exc:  # noqa: BLE001
                _append_job_event(room_id, job_id, {"type": "status", "text": f"書き出しが一度失敗したため自動で再試行します（1回目の理由: {str(first_exc)[:200]}）"})
                render_result = _native_export_job(room_id, job_id, content_id, instruction, job_dir)
            if not render_result:
                render_result = _render_sequence_job(room_id, job_id, content_id, instruction, job_dir)
            if not render_result:
                render_result = _render_blur_job(room_id, job_id, content_id, instruction, job_dir)
        result = {
            "instruction_path": str(instruction_path),
            "task_path": str(task_path),
            "dan_timeline_path": str(dan_timeline_path) if mode == "dan_edit" else None,
            "message": (
                "Video render completed."
                if render_result
                else "Editable sequence prepared." if sequence_result
                else "Dan task package prepared. Execution handoff is ready."
            ),
        }
        if sequence_result:
            result["sequence_created"] = True
            result["sequence_clip_count"] = sum(len(track.get("clips") or []) for track in sequence_result.get("tracks", []))
        if render_result:
            result.update(render_result)
        if 'agent_res' in locals():
            result.update(agent_res)
        _append_job_event(room_id, job_id, {"type": "status", "text": result["message"]})
        _update_job(room_id, job_id, {"status": "done", "result": result, "error": None})
        # The guarded editor agent already committed with CAS. Reapplying its old
        # snapshot here could overwrite a hand edit made immediately after commit.
        _update_content(room_id, content_id, {"status": "ready", **({} if instruction.get('editor_guarded') else _timeline_patch())})
    except Exception as exc:
        # 事故区分をユーザーの言葉で。NameError/ImportError 等はコード側の欠陥で、
        # 指示や素材が悪いわけではない — 生の例外文字列だけを見せると「何が悪かった
        # のか分からない」まま終わる（実際に起きた）。原文は括弧で残す。
        if isinstance(exc, (NameError, ImportError, AttributeError, SyntaxError, UnboundLocalError, KeyError, TypeError)):
            msg = f"システム側の不具合で実行できませんでした。指示や素材の問題ではありません。開発側で修正が必要です（詳細: {exc}）"
        else:
            msg = str(exc)
        logger.exception("production job failed room=%s job=%s", room_id, job_id)
        _append_job_event(room_id, job_id, {"type": "error", "text": msg})
        _update_job(room_id, job_id, {"status": "failed", "error": msg})
        _update_content(room_id, content_id, {"status": "failed"})


def _kind_for(uri: str) -> Literal["video", "image", "audio", "file"]:
    suffix = Path(uri.split("?", 1)[0]).suffix.lower()
    if suffix in VIDEO_SUFFIXES:
        return "video"
    if suffix in IMAGE_SUFFIXES:
        return "image"
    if suffix in AUDIO_SUFFIXES:
        return "audio"
    return "file"


def _resolve_local_uri(uri: str) -> Path:
    value = uri.strip().strip('"')
    if value.startswith("/api/v1/files/"):
        return (UPLOADS_DIR / value.rstrip("/").split("/")[-1]).resolve()
    path = Path(value)
    if not path.is_absolute():
        path = (PROJECT_ROOT / path)
    resolved = path.resolve()
    if not resolved.exists():
        raise HTTPException(status_code=404, detail="Asset file not found")
    if not resolved.is_file():
        raise HTTPException(status_code=400, detail="Asset path is not a file")
    return resolved


def _range_file_response(path: Path, request: Request):
    st = path.stat()
    file_size = st.st_size
    content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    range_header = request.headers.get("range")
    # 画面がこのファイルを手元に写した物と同じ中身か確かめる印（作り直すと変わる）。
    # Cloudflare が ETag を書き換えることがあるので、自前の見出しでも渡す。
    version = f"{file_size:x}-{st.st_mtime_ns:x}"

    if not range_header:
        return FileResponse(path, media_type=content_type, headers={"Accept-Ranges": "bytes", "X-Content-Version": version})

    try:
        units, value = range_header.split("=", 1)
        if units.strip().lower() != "bytes":
            raise ValueError("unsupported range unit")
        start_s, end_s = value.split("-", 1)
        start = int(start_s) if start_s else 0
        end = int(end_s) if end_s else file_size - 1
        start = max(0, min(start, file_size - 1))
        end = max(start, min(end, file_size - 1))
    except Exception:
        raise HTTPException(status_code=416, detail="Invalid Range header")

    chunk_size = end - start + 1

    def iterator():
        with path.open("rb") as file:
            file.seek(start)
            remaining = chunk_size
            while remaining > 0:
                chunk = file.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(
        iterator(),
        status_code=206,
        media_type=content_type,
        headers={
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Content-Length": str(chunk_size),
            "X-Content-Version": version,
            "Access-Control-Expose-Headers": "X-Content-Version, Content-Range",
        },
    )


def _probe_video(path: Path) -> dict[str, Any]:
    try:
        result = subprocess.run(
            [
                _ffprobe(),
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        raw = json.loads(result.stdout or "{}")
    except Exception as exc:
        return {"probe_error": str(exc)}

    video_stream = next((s for s in raw.get("streams", []) if s.get("codec_type") == "video"), {})
    audio_stream = next((s for s in raw.get("streams", []) if s.get("codec_type") == "audio"), {})
    return {
        "duration": float(raw.get("format", {}).get("duration") or 0),
        "size": int(raw.get("format", {}).get("size") or path.stat().st_size),
        "width": int(video_stream.get("width") or 0),
        "height": int(video_stream.get("height") or 0),
        "fps": video_stream.get("r_frame_rate"),
        "video_codec": video_stream.get("codec_name"),
        "audio_codec": audio_stream.get("codec_name"),
        "audio_channels": audio_stream.get("channels"),
        "timecode": video_stream.get("tags", {}).get("timecode") or raw.get("format", {}).get("tags", {}).get("timecode"),
    }


_ALPHA_PIX_PREFIXES = ("yuva", "rgba", "bgra", "argb", "abgr", "gbrap", "ya8", "ya16", "rgba64", "bgra64")
_ALPHA_CACHE: dict[tuple[str, float], bool] = {}
_ALPHA_CONTAINERS = {".mov", ".mkv", ".webm", ".avi", ".mxf"}


def _video_has_alpha(path: Path) -> bool:
    """Does this video carry transparency (ProRes 4444 with alpha, PNG/QuickTime Animation in a .mov…)?
    2026-11-16: 透明な映像（背景が透けた文字・図）を別のクリップとして重ねるため。プレビューの写しと
    書き出しが透明を残す。"""
    if path.suffix.lower() not in _ALPHA_CONTAINERS:
        return False  # H.264 .mp4 etc. never carry alpha: no probe (the asset list asks for every video)
    try:
        key = (str(path), path.stat().st_mtime)
    except OSError:
        return False
    if key in _ALPHA_CACHE:
        return _ALPHA_CACHE[key]
    try:
        r = subprocess.run([_ffprobe(), "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=pix_fmt", "-of", "default=nw=1:nk=1", str(path)],
                           capture_output=True, text=True, timeout=30, check=False)
        pix = (r.stdout or "").strip().splitlines()[0].strip() if (r.stdout or "").strip() else ""
    except Exception:  # noqa: BLE001
        pix = ""
    has = pix.startswith(_ALPHA_PIX_PREFIXES)
    _ALPHA_CACHE[key] = has
    return has


def _asset_has_alpha(asset: dict[str, Any]) -> bool:
    """The ORIGINAL file of a video asset is transparent (the proxy / watching copy never are)."""
    if not isinstance(asset, dict) or asset.get("kind") != "video":
        return False
    if isinstance(asset.get("has_alpha"), bool):
        return bool(asset["has_alpha"])
    local = asset.get("local_path")
    return bool(local) and Path(str(local)).is_file() and _video_has_alpha(Path(str(local)))


def _run_proxy_job(room_id: str, asset_id: str, source_path: str) -> None:
    src = Path(source_path)
    out_dir = _room_dir(room_id)
    proxy = out_dir / f"{asset_id}_proxy.mp4"
    thumb = out_dir / f"{asset_id}_thumb.jpg"
    timeline_fps = _room_frame_rate(room_id)
    fps_filter = f"{timeline_fps:g}"

    try:
        creationflags = 0
        if hasattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS"):
            creationflags = subprocess.BELOW_NORMAL_PRIORITY_CLASS  # type: ignore[attr-defined]

        # The selected sequence rate forces a CONSTANT frame rate. Source phone screen recordings are often
        # variable-frame-rate (VFR), and VFR breaks seek-by-time everywhere: the editor's
        # preview seeks to the wrong frame / freezes, and our OCR/ffmpeg trackers land on the
        # wrong timestamp. A CFR proxy makes seeking reliable across the board.
        #
        # LONG SIDE 1920 + high quality (was 720p CRF28): this proxy is what the native
        # editor shows WHILE SCRUBBING (originals are long-GOP 4K = ~200ms per seek flush,
        # physically unable to track a fast drag; the proxy seeks in ~20ms). At preview-pane
        # size a 1080x1920 cq16 proxy is indistinguishable from the original — the old
        # 406x720 CRF28 one is what read as "proxy-ish mush". Filmora ships the same trick:
        # its MediaProxy cache holds 1080x1920 ~19Mbps files for 4K sources (verified with
        # ffprobe on a real install) — its "4K scrubbing" runs on those.
        #
        # SHORT GOP (keyframe every half second) + no B-frames: any frame is cheap to
        # reach from a keyframe, which is what makes scrub seeks ~20ms.
        # 0.2s GOP (was 0.5s): reverse frame-stepping decodes ≤1/5s of frames — the
        # editor's backward arrow feels instant instead of "walking the group".
        # FFmpeg 5.1 renamed -vsync to -fps_mode and 8 removed -vsync, so the Mac's FFmpeg 9
        # rejected every proxy encode before it started.
        _cfr = ["-fps_mode", "cfr"] if _ffmpeg_major(_ffmpeg()) >= 6 else ["-vsync", "cfr"]
        _common = ["-g", str(max(1, round(timeline_fps * 0.2))), "-bf", "0", *_cfr,
                   "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(proxy)]
        _vf = ["-vf", f"scale=w=1920:h=1920:force_original_aspect_ratio=decrease:force_divisible_by=2,fps={fps_filter}"]
        _encoders = [
            ["-c:v", "h264_nvenc", "-rc", "vbr", "-cq", "16", "-b:v", "0", "-preset", "p4"],
            ["-c:v", "libx264", "-preset", "veryfast", "-crf", "17"],
        ]
        _done = False
        for _enc in _encoders:
            _r = subprocess.run(
                [_ffmpeg(), "-y", "-i", str(src), *_vf, *_enc, *_common],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                check=False,
            )
            if _r.returncode == 0 and proxy.exists() and proxy.stat().st_size > 0:
                _done = True
                break
        if not _done:
            raise RuntimeError("proxy encode failed (nvenc and libx264)")
        # PTS sidecar (Filmora keeps the same table next to its proxies): every source video
        # frame's pts in seconds. The native editor snaps proxy->original switches to these
        # so VFR sources can't flicker by one frame when a scrub settles.
        try:
            _pr = subprocess.run(
                [_ffprobe(), "-v", "error",
                 "-select_streams", "v:0", "-show_entries", "packet=pts_time",
                 "-of", "csv=p=0", str(src)],
                capture_output=True, text=True, creationflags=creationflags, check=False,
            )
            _pts = sorted(float(x) for x in _pr.stdout.split() if x and x != "N/A")
            if _pts:
                _tmp = out_dir / f"{asset_id}_proxy.pts.json.tmp"
                _tmp.write_text(json.dumps({"v": 1, "pts": [round(x, 6) for x in _pts]}))
                _tmp.replace(out_dir / f"{asset_id}_proxy.pts.json")
        except Exception:
            pass  # sidecar is an enhancement, never block the proxy
        subprocess.run(
            [
                _ffmpeg(),
                "-y",
                "-ss",
                "1",
                "-i",
                str(src),
                "-vframes",
                "1",
                "-vf",
                "scale=-2:360",
                str(thumb),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            check=False,
        )
        _update_asset(
            room_id,
            asset_id,
            {
                "status": "proxy_ready",
                "proxy_path": str(proxy),
                "proxy_url": f"/api/v1/production-assets/media?room_id={room_id}&asset_id={asset_id}&variant=proxy",
                "thumbnail_path": str(thumb) if thumb.exists() else None,
                "thumbnail_url": f"/api/v1/production-assets/media?room_id={room_id}&asset_id={asset_id}&variant=thumbnail"
                if thumb.exists()
                else None,
                "metadata": {**_probe_video(src), "proxy_fps": timeline_fps},
                "error": None,
            },
        )
    except Exception as exc:
        _update_asset(room_id, asset_id, {"status": "failed", "error": str(exc)})
        return
    try:
        _make_view_copy(room_id, asset_id)
    except Exception:
        pass  # the view copy is an enhancement; the proxy still works
    try:
        drop_export_proxy(room_id, asset_id)
    except Exception:
        logger.exception("drop proxy failed %s", asset_id)


# 長い録画の高画質の写し（proxy）を持たない（2026-11-18 本人承認）。
# 長い録画は画面で見る時は小さい写し（view）を使い、書き出しは元の録画から読めば足りる。1920・CRF17 の
# 写しは70分で14GBあり、Mac の空きを食っていた（作品ごとに数十GB）。画面用の写しができて、元の録画が
# 読めることを確かめた物だけ、高画質の写しを消して記録から外す（proxy_path を外すと、書き出し・
# 文字起こしなどの「proxy_path か local_path」はどれも元の録画を読む）。
# 元の録画が NAS にある時、NAS が開いていなければ書き出しの前に開き直す（_asset_source_path）。
PROXY_DROP_MIN_SECONDS = 600.0  # 画面用の写しを作る長さ（VIEW_COPY_MIN_SECONDS）と同じ
_NAS_MOUNT = Path.home() / ".dan/mnt/nas"
# 前に試しで開いていた NAS の場所（そこに書かれた素材は、今の NAS の場所で探す）
_OLD_NAS_PREFIXES = ("/private/tmp/nastest/", "/tmp/nastest/")


def _nas_reopen() -> bool:
    """NAS（~/.dan/mnt/nas）が開いていなければ開き直す（scripts/disk_tidy.py の nas_root）。"""
    if (_NAS_MOUNT / "Recordings").is_dir() or (_NAS_MOUNT / "案件").is_dir():
        return True
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_dan_disk_tidy", PROJECT_ROOT / "scripts" / "disk_tidy.py")
        mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        return mod.nas_root() is not None
    except Exception:
        logger.exception("NAS reopen failed")
        return False


def _original_file(asset: dict[str, Any]) -> Path | None:
    """元の録画の今の場所（無ければ None）。NAS の上なら開き直してから見る。"""
    v = asset.get("local_path")
    if not v:
        return None
    candidates = [str(v)]
    for old in _OLD_NAS_PREFIXES:
        if str(v).startswith(old):
            candidates.append(str(_NAS_MOUNT / str(v)[len(old):]))
    for c in candidates:
        p = Path(c)
        if not p.is_file() and str(p).startswith(str(_NAS_MOUNT)):
            _nas_reopen()
        if p.is_file():
            return p
    return None


def drop_export_proxy(room_id: str, asset_id: str, *, dry_run: bool = False) -> dict[str, Any]:
    """長い録画の高画質の写しを消す（条件を満たした時だけ）。返り値は何をしたか・しなかった理由。"""
    asset = next((a for a in _read_assets(room_id) if a.get("id") == asset_id), None)
    if not asset:
        return {"dropped": False, "why": "no asset"}
    proxy = asset.get("proxy_path")
    if not proxy or not Path(str(proxy)).is_file():
        return {"dropped": False, "why": "no proxy file"}
    proxy_p = Path(str(proxy))
    if UPLOADS_DIR.resolve() not in proxy_p.resolve().parents:
        return {"dropped": False, "why": "proxy outside uploads"}
    if asset.get("kind") != "video" or _asset_has_alpha(asset):
        return {"dropped": False, "why": "not a plain video"}
    meta = asset.get("metadata") or {}
    duration = float(meta.get("duration") or 0)
    if duration < PROXY_DROP_MIN_SECONDS and proxy_p.stat().st_size < VIEW_COPY_MIN_PROXY_BYTES:
        return {"dropped": False, "why": "short"}
    view = _usable_file(asset, "view_path")
    if not view:
        return {"dropped": False, "why": "no usable view copy"}
    original = _original_file(asset)
    if not original:
        return {"dropped": False, "why": "original missing"}
    # 元の録画を書き出しと同じ読み方（途中へ飛んで1秒読む）で読めるか、長さが写しと合うかを確かめる
    probe = _media_probe(original)
    pprobe = _media_probe(proxy_p)
    if not probe or "video" not in probe["kinds"] or not pprobe:
        return {"dropped": False, "why": "original unreadable"}
    if abs(probe["duration"] - pprobe["duration"]) > 1.5:
        return {"dropped": False, "why": f"length differs {probe['duration']:.1f} vs {pprobe['duration']:.1f}"}
    mid = max(0.0, probe["duration"] / 2)
    r = subprocess.run([_ffmpeg(), "-v", "error", "-ss", f"{mid:.2f}", "-i", str(original), "-t", "1", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=300, check=False,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        return {"dropped": False, "why": "original decode failed: " + (r.stderr or "")[-200:]}
    size = proxy_p.stat().st_size
    if dry_run:
        return {"dropped": False, "would_drop": True, "bytes": size, "original": str(original)}
    patch: dict[str, Any] = {"proxy_path": None,
                             "proxy_dropped": {"path": str(proxy_p), "bytes": size, "at": time.time()}}
    # 同じ写しを指している素材は、どの部屋でも一緒に外す（同じ素材を複数の部屋で使っている）
    same = [room_id]
    for f in ASSET_ROOT.glob("*/assets.json"):
        rid = f.parent.name
        if rid == room_id:
            continue
        try:
            if str(proxy_p) in f.read_text(encoding="utf-8"):
                same.append(rid)
        except OSError:
            pass
    for rid in same:
        for a in _read_assets(rid):
            if str(a.get("proxy_path") or "") == str(proxy_p):
                p2 = dict(patch)
                # 元の録画の住所が古い（前の NAS の場所）なら、今の場所に直す
                if not Path(str(a.get("local_path") or "")).is_file():
                    p2["local_path"] = str(original)
                _update_asset(rid, a["id"], p2)
    proxy_p.unlink(missing_ok=True)
    proxy_p.with_suffix(".pts.json").unlink(missing_ok=True)
    logger.info("dropped export proxy %s (%.1f GB); exports read %s", proxy_p.name, size / 1e9, original)
    return {"dropped": True, "bytes": size, "original": str(original), "rooms": same}


# VIEW COPY (2026-11-12): the proxy above is near-original quality (1920 long side, CRF17) because
# the native editor scrubs on it and exports may read it. For an 83-min recording that is 14GB —
# far too much for the browser editor to stream, especially from outside the house. Long
# recordings therefore get a second, small copy used only for WATCHING in the browser editor
# (same CFR timing, so every frame lands at the same time as in the proxy). Exports keep reading
# local_path/proxy_path, so the finished video's quality is unchanged.
VIEW_COPY_MIN_SECONDS = 600.0          # only recordings of 10 minutes or longer
VIEW_COPY_MIN_PROXY_BYTES = 1_500_000_000  # ...or whose proxy is already huge
VIEW_COPY_LONG_SIDE = 1280
VIEW_COPY_CRF = 23


def _needs_view_copy(asset: dict[str, Any]) -> bool:
    """2026-11-15: 短い動画も、1280 より大きければ写しを作る。After Effects などで書き出した 1920×1080・
    15Mbps・鍵のコマが1〜2秒おきの動画を、ダンが写し無しで登録していて、5段重ねた冒頭が再生できない
    ほど重くなった（本人「まともに再生できんくらい重い」）。ダンが登録した素材（proxy 無し）も対象。"""
    if asset.get("kind") != "video":
        return False
    src = next((asset.get(k) for k in ("proxy_path", "local_path") if asset.get(k) and Path(str(asset.get(k))).is_file()), None)
    if not src:
        return False
    if _asset_has_alpha(asset):
        return True  # the browser can't decode the transparent original: always a stacked copy
    meta = asset.get("metadata") or {}
    duration = float(meta.get("duration") or 0)
    long_side = max(int(meta.get("width") or 0), int(meta.get("height") or 0))
    return (duration >= VIEW_COPY_MIN_SECONDS or long_side > VIEW_COPY_LONG_SIDE
            or Path(str(src)).stat().st_size >= VIEW_COPY_MIN_PROXY_BYTES)


# 写しの中身を確かめる（2026-11-18 スヤさん2本目の画面用の写しが壊れていた）。
# 2つの処理（世代の違う本体など）が同じ一時ファイルに同時に書き、片方が名前を付け替えた後も
# もう片方が書き続けて、ファイルはあるのに映像も音も無い写しが2日間配られていた。画面は真っ黒、
# 音の写しとタイムラインの絵もその壊れた写しから作ろうとして失敗した。ファイルがあるかだけでなく、
# 中に映像か音が入っているかを見てから使う。結果は（住所・大きさ・更新時刻）ごとに覚えるので、
# 同じファイルを2回調べない。
_MEDIA_OK_CACHE: dict[tuple[str, int, int], bool] = {}


def _media_probe(path: Path) -> dict[str, Any] | None:
    """Streams and duration of a media file, or None when ffprobe can't read any stream."""
    try:
        r = subprocess.run(
            [_ffprobe(), "-v", "error", "-show_entries", "stream=codec_type:format=duration", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(r.stdout or "{}")
    except Exception:
        return None
    kinds = [str(st.get("codec_type") or "") for st in data.get("streams") or []]
    if not kinds:
        return None
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return {"kinds": kinds, "duration": duration}


def _media_ok(path: Path | str | None) -> bool:
    """True when the file exists and holds at least one readable stream (cached per size+mtime)."""
    if not path:
        return False
    p = Path(str(path))
    try:
        st = p.stat()
    except OSError:
        return False
    if not p.is_file() or st.st_size == 0:
        return False
    key = (str(p), st.st_size, st.st_mtime_ns)
    hit = _MEDIA_OK_CACHE.get(key)
    if hit is None:
        hit = _media_probe(p) is not None
        _MEDIA_OK_CACHE[key] = hit
    return hit


# 作り直しで出す写し（view・proxy）は中身を確かめてから使う。元の動画（local_path）は本人の素材で、
# NAS の上にあることもあるので、あるかどうかだけを見る。
_CHECKED_COPY_KEYS = ("view_path", "proxy_path")


def _usable_file(asset: dict[str, Any], key: str) -> Path | None:
    v = asset.get(key)
    if not v:
        return None
    p = Path(str(v))
    if key in _CHECKED_COPY_KEYS:
        return p if _media_ok(p) else None
    return p if p.is_file() else None


class _CopyLock:
    """One encoder per copy across every Dan process (the in-process set can't see the other
    generation). An O_EXCL lock file next to the copy; a lock older than 6 hours is a crash leftover."""

    STALE_S = 6 * 3600

    def __init__(self, path: Path):
        self.path = path
        self.held = False

    def acquire(self) -> bool:
        for _ in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()} {time.time():.0f}".encode())
                os.close(fd)
                self.held = True
                return True
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > self.STALE_S:
                        self.path.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
                return False
        return False

    def release(self) -> None:
        if self.held:
            self.path.unlink(missing_ok=True)
            self.held = False


_view_copy_running: set[str] = set()
_view_copy_lock = threading.Lock()


def _ensure_view_copies_bg(room_id: str, assets: list[dict[str, Any]]) -> None:
    """写しが要るのにまだ無い動画の写しを、裏で1本ずつ作る（どの経路で登録された素材も、一覧を開いた時に拾う）。
    できると view_url が付き、画面は次の読み直しからそちらで再生する。"""
    def _broken_view(a: dict[str, Any]) -> bool:
        v = a.get("view_path")
        return bool(v) and Path(str(v)).is_file() and not _media_ok(v)

    for a in assets:
        if isinstance(a, dict) and _broken_view(a):
            # 壊れた写しは配らない。脇へ退け、失敗の印に関係なく作り直す（作り直しは中身を確かめてから置く）
            bad = Path(str(a["view_path"]))
            logger.warning("broken view copy %s: rebuilding", bad)
            try:
                bad.replace(bad.with_name(bad.stem + ".broken.mp4"))
            except OSError:
                pass
            a["view_error_at"] = None
            try:
                _update_asset(room_id, a["id"], {"view_error_at": None})
            except Exception:
                pass
    todo = [a["id"] for a in assets if isinstance(a, dict) and a.get("id") and a.get("status") not in ("processing", "proxy_pending")
            and not (a.get("view_error_at") and time.time() - float(a.get("view_error_at") or 0) < 86400)
            and (not a.get("view_path") or not Path(str(a.get("view_path"))).is_file()
                 or (a.get("view_alpha") != "stacked" and _asset_has_alpha(a)))
            and _needs_view_copy(a)]
    with _view_copy_lock:
        todo = [aid for aid in todo if aid not in _view_copy_running]
        _view_copy_running.update(todo)
    if not todo:
        return

    def run() -> None:
        for aid in todo:
            try:
                _make_view_copy(room_id, aid)
            except Exception:
                logger.exception("view copy failed %s", aid)
                try:
                    _update_asset(room_id, aid, {"view_error_at": time.time()})
                except Exception:
                    pass
            finally:
                with _view_copy_lock:
                    _view_copy_running.discard(aid)

    threading.Thread(target=run, name=f"view-copy-{room_id[:8]}", daemon=True).start()


def _make_view_copy(room_id: str, asset_id: str, *, force: bool = False) -> Path | None:
    """Encode {asset_id}_view.mp4 (1280 long side, short GOP, no B-frames) from the proxy and
    record view_path/view_url on the asset. Returns the path, or None when not needed.

    2026-11-13: 960・CRF26 では画面で見てぼやけた（本人「プレビューの画質が若干微妙」）。1280・CRF23 にした。
    作り直した時に古い写しの一部をブラウザが覚えたまま混ぜないよう、view_url に作った時刻を付ける。"""
    asset = next((a for a in _read_assets(room_id) if a.get("id") == asset_id), None)
    if not asset or not (force or _needs_view_copy(asset)):
        return None
    alpha = _asset_has_alpha(asset)
    # a transparent video: from the ORIGINAL (a proxy would have lost the alpha)
    src = Path(str(asset.get("local_path") if alpha else (asset.get("proxy_path") or asset.get("local_path"))))
    out_dir = _room_dir(room_id)
    view = out_dir / f"{asset_id}_view.mp4"
    lock = _CopyLock(out_dir / f"{asset_id}_view.lock")
    if not lock.acquire():
        return None  # another Dan process is making this copy right now
    try:
        return _encode_view_copy(room_id, asset_id, asset, alpha, src, out_dir, view)
    finally:
        lock.release()


def _encode_view_copy(room_id: str, asset_id: str, asset: dict[str, Any], alpha: bool,
                      src: Path, out_dir: Path, view: Path) -> Path:
    # 一時ファイルは処理ごとに別の名前（同じ名前に2つが書いて壊れた。2026-11-18）
    tmp = out_dir / f"{asset_id}_view.{os.getpid()}.{threading.get_ident()}.tmp.mp4"
    fps = float((asset.get("metadata") or {}).get("proxy_fps") or _room_frame_rate(room_id))
    cfr = ["-fps_mode", "cfr"] if _ffmpeg_major(_ffmpeg()) >= 6 else ["-vsync", "cfr"]
    scale = f"scale=w={VIEW_COPY_LONG_SIDE}:h={VIEW_COPY_LONG_SIDE}:force_original_aspect_ratio=decrease:force_divisible_by=2,fps={fps:g}"
    _m = asset.get("metadata") or {}
    if alpha and 0 < max(int(_m.get("width") or 0), int(_m.get("height") or 0)) <= VIEW_COPY_LONG_SIDE:
        scale = f"fps={fps:g}"  # small already: don't blow it up
    if alpha:
        # STACKED: colour on the top half, the alpha as grey on the bottom half (H.264 has no alpha).
        # The preview joins the halves back (frontend alpha-unpack.ts). Colour where fully
        # transparent is set to black so the scaled edges don't bleed a stray colour.
        video_args = ["-filter_complex",
                      f"[0:v]{scale},format=rgba,split[c][a];[a]alphaextract,format=gray[al];"
                      f"[c]premultiply=inplace=1,format=yuv420p[cp];[al]format=yuv420p[ap];[cp][ap]vstack,format=yuv420p[v]",
                      "-map", "[v]", "-map", "0:a?"]
    else:
        video_args = ["-vf", scale]
    cmd = [
        _ffmpeg(), "-y", "-i", str(src),
        *video_args,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(VIEW_COPY_CRF),
        "-g", str(max(1, round(fps * 0.5))), "-bf", "0", *cfr,
        "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(tmp),
    ]
    creationflags = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=creationflags, check=False)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("view copy encode failed")
    # 置く前に中身を確かめる: 映像が入っていて、長さが元とほぼ同じ
    got = _media_probe(tmp)
    want = float((asset.get("metadata") or {}).get("duration") or 0) or float((_media_probe(src) or {}).get("duration") or 0)
    if (not got or "video" not in got["kinds"]
            or (want > 0 and abs(got["duration"] - want) > max(2.0, want * 0.01))):
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"view copy is broken: {got} (source {want:.1f}s)")
    tmp.replace(view)
    _update_asset(room_id, asset_id, {
        "has_alpha": alpha,
        "view_alpha": "stacked" if alpha else None,
        "view_path": str(view),
        "view_url": f"/api/v1/production-assets/media?room_id={room_id}&asset_id={asset_id}&variant=view&v={int(view.stat().st_mtime)}",
    })
    return view


def _coerce_asset_for_response(asset: dict[str, Any]) -> dict[str, Any]:
    """assets.json の行を応答モデルに通る形へ補正する。

    別経路（ダン指示エージェント・スクリプト）が書いた行は source_type / original_uri /
    created_at / updated_at を欠くことがあり、1 行でも欠けると一覧全体が 500 になって
    ネイティブエディタが素材ゼロで固まる（2026-09-11 実発生: contact_revision_*）。
    欠損は既定値で埋め、未知の列挙値は "generated" / "registered" に寄せる。
    """
    row = dict(asset)
    now = datetime.now(timezone.utc).isoformat()
    row.setdefault("original_uri", row.get("local_path") or row.get("proxy_path") or "")
    row.setdefault("created_at", row.get("updated_at") or now)
    row.setdefault("updated_at", row.get("created_at") or now)
    if row.get("source_type") not in ("local_path", "nas_path", "cloud_url", "upload", "generated", "agent_workspace"):
        row["source_type"] = "generated"
    if row.get("kind") not in ("video", "image", "audio", "file"):
        row["kind"] = "file"
    if row.get("status") not in ("registered", "processing", "proxy_pending", "proxy_ready", "failed", "missing", "ready"):
        row["status"] = "registered"
    if not isinstance(row.get("metadata"), dict):
        row["metadata"] = {}
    return row


@router.get("", response_model=list[ProductionAsset])
async def list_assets(
    room_id: str = Query(...),
    current_user: TokenData = Depends(get_current_user),
):
    rows = [a for a in _read_assets(room_id) if isinstance(a, dict)]
    try:
        _ensure_view_copies_bg(room_id, rows)
    except Exception:
        logger.exception("view copy check failed")
    return [_coerce_asset_for_response(a) for a in rows]


@router.post("/register", response_model=ProductionAsset)
async def register_asset(
    data: RegisterAssetRequest,
    background_tasks: BackgroundTasks,
    current_user: TokenData = Depends(get_current_user),
):
    clean_uri = data.uri.strip().strip('"').strip("'")
    kind = _kind_for(clean_uri)
    now = datetime.now(timezone.utc).isoformat()
    asset_id = str(uuid.uuid4())
    local_path: str | None = None
    metadata: dict[str, Any] = {}
    status = "registered"

    if data.source_type in {"local_path", "nas_path", "upload", "generated"}:
        resolved = _resolve_local_uri(clean_uri)
        local_path = str(resolved)
        if kind in {"video", "image", "audio"}:
            # 音は長さを知るため（引きずって置いた時のクリップの長さ。2026-11-26 音が5秒で置かれていた）
            # 不変条件: 登録された素材は必ず実寸(width/height)を持つ。
            # クリップの「素材の形を保つ」計算がこの実寸を基準にするため、
            # 欠落するとキャンバス形式切替で素材が歪む(2026-08-21実発生)。
            metadata = _probe_video(resolved)
        if kind == "video":
            status = "processing" if data.make_proxy else "registered"
    elif data.source_type == "cloud_url":
        status = "registered"

    asset = ProductionAsset(
        id=asset_id,
        room_id=data.room_id,
        kind=kind,
        source_type=data.source_type,
        original_uri=clean_uri,
        local_path=local_path,
        filename=Path(clean_uri.split("?", 1)[0]).name,
        status=status,  # type: ignore[arg-type]
        metadata=metadata,
        created_at=now,
        updated_at=now,
    ).model_dump()

    assets = _read_assets(data.room_id)
    assets.append(asset)
    _write_assets(data.room_id, assets)

    if data.make_proxy and kind == "video" and local_path:
        background_tasks.add_task(_run_proxy_job, data.room_id, asset_id, local_path)

    return asset


@router.post("/{asset_id}/proxy", response_model=ProductionAsset)
async def create_proxy(
    asset_id: str,
    background_tasks: BackgroundTasks,
    room_id: str = Query(...),
    current_user: TokenData = Depends(get_current_user),
):
    assets = _read_assets(room_id)
    asset = next((a for a in assets if a.get("id") == asset_id), None)
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    if asset.get("kind") != "video" or not asset.get("local_path"):
        raise HTTPException(status_code=400, detail="Only local video assets can be proxied")
    _update_asset(room_id, asset_id, {"status": "processing"})
    background_tasks.add_task(_run_proxy_job, room_id, asset_id, asset["local_path"])
    return next(a for a in _read_assets(room_id) if a.get("id") == asset_id)


def _contents_using_asset(room_id: str, asset_id: str) -> list[dict[str, Any]]:
    """Contents (projects) whose timeline references this asset — so deleting it doesn't silently
    break a project the user still wants."""
    out: list[dict[str, Any]] = []
    for content in _read_contents(room_id):
        ids: set[str] = {str(a) for a in (content.get("asset_ids") or [])}
        seq = (content.get("timeline") or {}).get("sequence") or {}
        for track in seq.get("tracks", []) or []:
            for clip in track.get("clips", []) or []:
                if clip.get("asset_id"):
                    ids.add(str(clip["asset_id"]))
        if asset_id in ids:
            out.append({"id": content.get("id"), "title": content.get("title") or "(無題)"})
    return out


@router.delete("/{asset_id}")
async def delete_asset(
    asset_id: str,
    room_id: str = Query(...),
    force: bool = Query(False),
    current_user: TokenData = Depends(get_current_user),
):
    """Delete a source asset: removes its record AND its files (local copy, proxy, thumbnail).
    Refuses (409) if a project still uses it, unless `force=true`."""
    assets = _read_assets(room_id)
    asset = next((a for a in assets if a.get("id") == asset_id), None)
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    using = _contents_using_asset(room_id, asset_id)
    if using and not force:
        raise HTTPException(status_code=409, detail={"message": "asset in use", "contents": using})
    _remove_asset_files(asset)
    _write_assets(room_id, [a for a in assets if a.get("id") != asset_id])
    return {"ok": True, "removed_from_contents": using}


_AUDIO_COPY_LOCKS: dict[str, asyncio.Lock] = {}


async def _audio_only_copy(room_id: str, asset: dict[str, Any]) -> Path | None:
    """プレビューで音を鳴らすための、音だけの写し {asset_id}_audio.m4a（映像の写しから音を -c copy で抜く。wav などは AAC に）。

    2026-11-13: プレビューは音を前もって解読して鳴らす（timeline-preview / audio-source.ts）。映像入りの写しから
    音の部分だけを読むと、映像の間に細かく挟まった音を拾うために映像も一緒に読むことになり、家の外の回線では
    音の読み込みが再生に追いつかなかった。83分の録画で約60MB・作るのに約2秒。最初に頼まれた時に作る。"""
    asset_id = str(asset.get("id") or "")
    src = next((p for k in ("view_path", "proxy_path", "local_path") if (p := _usable_file(asset, k))), None)
    if not asset_id or not src:
        return None
    out = _room_dir(room_id) / f"{asset_id}_audio.m4a"
    if out.exists() and out.stat().st_size > 0 and out.stat().st_mtime >= src.stat().st_mtime:
        return out
    lock = _AUDIO_COPY_LOCKS.setdefault(str(out), asyncio.Lock())
    async with lock:
        if out.exists() and out.stat().st_size > 0 and out.stat().st_mtime >= src.stat().st_mtime:
            return out
        tmp = out.with_name(f"{asset_id}_audio.{os.getpid()}.tmp.m4a")

        # mp4 系はそのまま抜く。wav などは AAC にする（30MB の BGM が 1〜2MB になり、開いた時の読み込みを奪わない）
        codec = ["-c:a", "copy"] if src.suffix.lower() in {".mp4", ".m4a", ".mov", ".m4v"} else ["-c:a", "aac", "-b:a", "160k"]

        def _run() -> bool:
            r = subprocess.run([_ffmpeg(), "-y", "-v", "error", "-i", str(src), "-vn", *codec, "-movflags", "+faststart", str(tmp)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if not (r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0):
                return False
            got = _media_probe(tmp)
            return bool(got and "audio" in got["kinds"])

        ok = await asyncio.to_thread(_run)
        if not ok:
            tmp.unlink(missing_ok=True)
            # 作れなくても、前に作った音の写しが読めるならそれを使う（音は元と同じ）
            return out if _media_ok(out) else None
        tmp.replace(out)
        return out


# --- タイムラインのクリップに載せる小さい絵と、音のクリップの波形 ---------------------------------------
# 2026-11-13 本人「Envato などから入れた画像・動画にサムネが無い」「音声クリップに波形を」。
# サムネは作る時に1枚しか作っておらず（ダンが入れた素材・画像は作っていなかった）、波形は無かった。
# どちらも最初に頼まれた時に作って部屋のフォルダに置く。サムネはクリップの使っている所の絵（t 秒、1秒単位）。
_THUMB_SEM: asyncio.Semaphore | None = None
_PEAKS_LOCKS: dict[str, asyncio.Lock] = {}
PEAKS_PER_SEC = 100
THUMB_H = 96
_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif", ".heic"}


def _first_file(asset: dict[str, Any], keys: tuple[str, ...]) -> Path | None:
    for k in keys:
        p = _usable_file(asset, k)
        if p:
            return p
    return None


def _picture_keys(asset: dict[str, Any]) -> tuple[str, ...]:
    """Files to cut a still from: a stacked watching copy (colour over alpha) is not a picture."""
    if asset.get("view_alpha") == "stacked":
        return ("local_path", "proxy_path")
    return ("view_path", "proxy_path", "local_path")


def _is_image_asset(asset: dict[str, Any], src: Path) -> bool:
    return str(asset.get("kind") or "") == "image" or src.suffix.lower() in _IMAGE_EXT


async def _thumb_at(room_id: str, asset: dict[str, Any], t: float | None) -> Path | None:
    global _THUMB_SEM
    asset_id = str(asset.get("id") or "")
    src = _first_file(asset, _picture_keys(asset))
    if not asset_id or not src:
        return None
    image = _is_image_asset(asset, src)
    if image:
        src = _first_file(asset, ("local_path", "proxy_path")) or src
    sec = 0 if image else max(0, int(t if t is not None else 1))
    out_dir = _room_dir(room_id) / "thumbs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{asset_id}_{'img' if image else sec}.jpg"
    if out.exists() and out.stat().st_size > 0 and out.stat().st_mtime >= src.stat().st_mtime:
        return out
    if _THUMB_SEM is None:
        _THUMB_SEM = asyncio.Semaphore(3)
    async with _THUMB_SEM:
        if out.exists() and out.stat().st_size > 0 and out.stat().st_mtime >= src.stat().st_mtime:
            return out
        tmp = out.with_name(out.stem + ".tmp.jpg")

        def _run(seek: float | None) -> bool:
            args = [_ffmpeg(), "-y", "-v", "error"]
            if seek is not None:
                args += ["-ss", f"{seek:.3f}"]
            args += ["-i", str(src), "-frames:v", "1", "-vf", f"scale=-2:{THUMB_H}", "-q:v", "5", str(tmp)]
            r = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0

        ok = await asyncio.to_thread(_run, None if image else float(sec))
        if not ok and not image:  # 素材の長さの外・1秒未満の素材は先頭の絵
            ok = await asyncio.to_thread(_run, 0.0)
        if not ok:
            tmp.unlink(missing_ok=True)
            return None
        tmp.replace(out)
        return out


async def _peaks_for(room_id: str, asset: dict[str, Any]) -> Path | None:
    """音の大きさの山（1秒に100個、0〜255）。83分の録画で約50万バイト、作るのに数秒。"""
    asset_id = str(asset.get("id") or "")
    src = await _audio_only_copy(room_id, asset)
    if src is None:
        src = _first_file(asset, ("local_path", "proxy_path"))
    if not asset_id or src is None:
        return None
    out = _room_dir(room_id) / f"{asset_id}_peaks{PEAKS_PER_SEC}.u8"
    if out.exists() and out.stat().st_mtime >= src.stat().st_mtime:
        return out
    lock = _PEAKS_LOCKS.setdefault(str(out), asyncio.Lock())
    async with lock:
        if out.exists() and out.stat().st_mtime >= src.stat().st_mtime:
            return out

        def _run() -> bool:
            import numpy as np
            rate = 8000
            r = subprocess.run([_ffmpeg(), "-v", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            pcm = np.frombuffer(r.stdout, dtype=np.int16)
            per = rate // PEAKS_PER_SEC
            n = len(pcm) // per
            if n <= 0:
                peaks = np.zeros(0, dtype=np.uint8)
            else:
                blocks = np.abs(pcm[: n * per].astype(np.int32)).reshape(n, per).max(axis=1)
                peaks = np.minimum(255, np.round(blocks / 32768.0 * 255)).astype(np.uint8)
            tmp = out.with_suffix(".tmp")
            tmp.write_bytes(peaks.tobytes())
            tmp.replace(out)
            return True

        ok = await asyncio.to_thread(_run)
        return out if ok else None


FILMSTRIP_SEC = 60      # 1枚の帯に入れる長さ
FILMSTRIP_EVERY = 2     # 何秒ごとの絵か（1枚の帯に30コマ）
FILMSTRIP_H = 90


async def _filmstrip(room_id: str, asset: dict[str, Any], minute: int) -> Path | None:
    """素材の minute 分目の1分間の絵を、2秒ごとに30コマ横に並べた1枚（クリップに載せる絵）。
    クリップごとに1枚ずつ頼むと、600個のクリップで数百回の要求になり、ブラウザの同時接続を埋めて
    プレビューの映像の読み込みを止めていた（2026-11-13 試し）。1分ごとにまとめて1回にする。"""
    global _THUMB_SEM
    asset_id = str(asset.get("id") or "")
    src = _first_file(asset, _picture_keys(asset))
    if not asset_id or not src or _is_image_asset(asset, src):
        return None
    out_dir = _room_dir(room_id) / "thumbs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{asset_id}_strip{minute}.jpg"
    if out.exists() and out.stat().st_size > 0 and out.stat().st_mtime >= src.stat().st_mtime:
        return out
    if _THUMB_SEM is None:
        _THUMB_SEM = asyncio.Semaphore(3)
    async with _THUMB_SEM:
        if out.exists() and out.stat().st_size > 0 and out.stat().st_mtime >= src.stat().st_mtime:
            return out
        tmp = out.with_name(out.stem + ".tmp.jpg")
        n = FILMSTRIP_SEC // FILMSTRIP_EVERY

        meta = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else {}
        dur = float(meta.get("duration") or 0) or float((_probe_video(src) or {}).get("duration") or 0)

        def _run() -> bool:
            # 2秒ごとの位置へそれぞれ飛んで1コマずつ取る（1分を全部解読するより速い）。
            # 素材の終わりより後の位置は最後の絵にする（短い素材で終わりの外へ飛ぶと何も取れず失敗していた）
            want = [minute * FILMSTRIP_SEC + k * FILMSTRIP_EVERY for k in range(n)]
            if dur > 0:
                want = [max(0.0, min(w, dur - 0.1)) for w in want]
            uniq = sorted(set(round(w, 2) for w in want))
            args = [_ffmpeg(), "-y", "-v", "error"]
            for w in uniq:
                args += ["-ss", f"{w:.3f}", "-i", str(src)]
            uses = [uniq.index(round(w, 2)) for w in want]
            parts = ""
            for i in range(len(uniq)):
                c = uses.count(i)
                outs = "".join(f"[u{i}_{j}]" for j in range(c))
                parts += f"[{i}:v:0]trim=end_frame=1,scale=-2:{FILMSTRIP_H},setsar=1,split={c}{outs};"
            seen = [0] * len(uniq)
            order = ""
            for i in uses:
                order += f"[u{i}_{seen[i]}]"
                seen[i] += 1
            filt = parts + order + f"hstack=inputs={n}[out]"
            args += ["-filter_complex", filt, "-map", "[out]", "-frames:v", "1", "-q:v", "6", str(tmp)]
            r = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0

        ok = await asyncio.to_thread(_run)
        if not ok:
            tmp.unlink(missing_ok=True)
            return None
        tmp.replace(out)
        return out


@router.get("/filmstrip")
async def get_asset_filmstrip(room_id: str = Query(...), asset_id: str = Query(...), m: int = Query(0, ge=0)):
    asset = next((a for a in _read_assets(room_id) if a.get("id") == asset_id), None)
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    path = await _filmstrip(room_id, asset, m)
    if not path:
        raise HTTPException(status_code=404, detail="no picture")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/peaks")
async def get_asset_peaks(room_id: str = Query(...), asset_id: str = Query(...)):
    asset = next((a for a in _read_assets(room_id) if a.get("id") == asset_id), None)
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    path = await _peaks_for(room_id, asset)
    if not path:
        raise HTTPException(status_code=404, detail="no audio")
    return FileResponse(path, media_type="application/octet-stream",
                        headers={"Cache-Control": "private, max-age=86400", "X-Peaks-Per-Sec": str(PEAKS_PER_SEC)})


_home_ip: dict[str, Any] = {"ip": None, "at": 0.0}


def _home_public_ip() -> str | None:
    """この Mac mini（家）のインターネット側の住所。10分だけ覚えておく。"""
    now = time.time()
    if _home_ip["ip"] and now - _home_ip["at"] < 600:
        return _home_ip["ip"]
    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=3) as r:
            ip = r.read().decode().strip()
        if ip:
            _home_ip.update(ip=ip, at=now)
    except Exception:
        _home_ip["at"] = now - 540  # 取れなければ1分後にもう一度
    return _home_ip["ip"]


@router.get("/home-route")
async def get_home_route(request: Request):
    """エディターを開いた端末が家の中にいるなら、映像を家の中の直通（scripts/lan_media_server.py）から
    読ませる住所を返す。外にいれば base は null（今までどおり dan.paina.info から読む）。
    家の中かどうかは、端末のインターネット側の住所（Cloudflare が付ける CF-Connecting-IP）が、
    この Mac と同じかで決める。外の端末に家の中の住所を試させない（スマホの電波で待たせない・
    Chrome の「家の中の機械へのアクセス」の確かめを外で出さない）。"""
    route_file = Path.home() / ".dan/lan-media/route.json"
    try:
        route = json.loads(route_file.read_text())
    except Exception:
        return {"base": None}
    if not route.get("alive") or not route.get("base"):
        return {"base": None}
    client = (request.headers.get("cf-connecting-ip") or "").strip()
    if not client:
        return {"base": None}
    home = await asyncio.to_thread(_home_public_ip)
    return {"base": route["base"] if home and client == home else None}


@router.get("/media")
async def get_asset_media(
    request: Request,
    room_id: str = Query(...),
    asset_id: str = Query(...),
    variant: Literal["original", "proxy", "view", "thumbnail", "audio"] = Query("proxy"),
    t: float | None = Query(None),
):
    asset = next((a for a in _read_assets(room_id) if a.get("id") == asset_id), None)
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    if variant == "thumbnail" and (t is not None or not asset.get("thumbnail_path") or not Path(str(asset.get("thumbnail_path"))).is_file()):
        thumb = await _thumb_at(room_id, asset, t)
        if not thumb:
            raise HTTPException(status_code=404, detail="thumbnail is not available")
        return FileResponse(thumb, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
    if variant == "audio":
        audio = await _audio_only_copy(room_id, asset)
        if not audio:
            raise HTTPException(status_code=404, detail="audio is not available")
        return _range_file_response(audio, request)
    key = {
        "original": "local_path",
        "proxy": "proxy_path",
        "view": "view_path",
        "thumbnail": "thumbnail_path",
    }[variant]
    # 画面用の写し・再生用の写しが無くなっていても、元の動画で再生する（2026-11-17 写しの住所が切れて
    # プレビューが空になっていた）。透明な動画の写し（上下に色と透明を重ねた形）は元と形が違うので落とさない。
    order = [key]
    if variant == "view" and asset.get("view_alpha") != "stacked":
        order += ["proxy_path", "local_path"]
    elif variant == "proxy":
        order += ["local_path"]
    path = next((p.resolve() for k in order if (p := _usable_file(asset, k))), None)
    if path is None:
        if not asset.get(key):
            raise HTTPException(status_code=404, detail=f"{variant} is not available")
        if variant == "view":
            _ensure_view_copies_bg(room_id, [asset])
        raise HTTPException(status_code=404, detail="Media file not found")
    if variant == "view" and path != Path(str(asset.get("view_path") or "")).resolve():
        _ensure_view_copies_bg(room_id, [asset])  # 写しを作り直す（できるまでは元で再生）
    return _range_file_response(path, request)


# --- pop-out overlay bake (v4) -------------------------------------------------------------
# One bake per (asset, padded source range, card box, canvas, look) produces a single
# `{key}.pv.mp4` with TWO H.264 tracks (v:0 color / v:1 alpha-as-luma). Everything derives
# from it with no re-matting: the native engine composites it directly (HW decode — the old
# ProRes 4444 .mov was 200+Mbps CPU-only and dragged the whole timeline down), the browser
# preview plays per-track `-c copy` remuxes, and the export alphamerges the two tracks.
# The range is padded so trim/split/move NEVER re-bake (only growing past the pad does).
POPOUT_BAKE_PAD_S = 3.0
_POPOUT_BAKING: dict[str, bool] = {}  # f"{room_id}/{key}" -> in-flight (this process)


def _box_num(box: dict[str, Any], key: str, default: float) -> float:
    """A position-box number; the default only when the key is missing/empty — 0 stays 0
    (``float(box.get("x") or 0.05)`` turned x=0 into 5% and shifted full-frame images)."""
    v = box.get(key)
    if v is None or v == "":
        return float(default)
    try:
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _popout_cache_dir(room_id: str) -> Path:
    d = ASSET_ROOT / room_id / "popout-cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _popout_box_px(box: dict[str, Any] | None, W: int, H: int) -> tuple[int, int, int, int]:
    b = box if isinstance(box, dict) else {}
    ow = max(2, round(_box_num(b, "width", 0.46) * W))
    oh = max(2, round(_box_num(b, "height", 0.145) * H))
    px = round(_box_num(b, "x", 0.27) * W)
    py = round(_box_num(b, "y", 0.835) * H)
    return px, py, ow, oh


def _popout_bake_range(asset: dict[str, Any], ss: float, se: float) -> tuple[float, float]:
    """Padded bake window clamped to the asset, so trims within the pad need no re-bake."""
    bs = max(0.0, ss - POPOUT_BAKE_PAD_S)
    be = se + POPOUT_BAKE_PAD_S
    meta = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else {}
    dur = float(meta.get("duration") or 0)
    if dur > 0:
        be = min(be, dur)
    return round(bs, 3), round(max(be, bs + 0.1), 3)


def _popout_key(asset_id: str, bs: float, be: float, box_px: tuple[int, int, int, int],
                W: int, H: int, intensity: str, shadow: Any) -> str:
    # v7: accurate-seek time base (lipsync) + matte-only twin for the native live
    # compositor. v6 short-GOP, v5 full-range alpha +
    # auto-extended canvas (margins). Bumping re-bakes older caches on next editor open.
    px, py, ow, oh = box_px
    key_src = f"v7|{asset_id}|{bs:.3f}|{be:.3f}|{px},{py},{ow},{oh}|{W}x{H}|{intensity}|{bool(shadow is not False)}"
    return hashlib.sha1(key_src.encode()).hexdigest()[:16]


def _popout_bake_sync(source_path: Path, out_pv: Path, box_px: tuple[int, int, int, int],
                      W: int, H: int, bs: float, be: float, intensity: str, shadow: Any,
                      progress_file: Path | None) -> None:
    """Run the bake script to a temp file, then atomically publish. Blocking — call in a thread."""
    px, py, ow, oh = box_px
    part = out_pv.with_suffix(".part.mp4")
    script = PROJECT_ROOT / "scripts" / "popout_overlay.py"
    args = [sys.executable, str(script), str(source_path), "--out", str(part),
            "--W", str(W), "--H", str(H), "--box", f"{px},{py},{ow},{oh}",
            "--start", f"{bs:.3f}", "--duration", f"{max(0.1, be - bs):.3f}",
            "--intensity", intensity, "--fps", "30",
            "--meta-file", str(out_pv.parent / f"{out_pv.name.split('.')[0]}.json"),
            "--matte-out", str(out_pv.parent / f"{out_pv.name.split('.')[0]}.mt.mp4")]
    if shadow is False:
        args.append("--no-shadow")
    if progress_file is not None:
        args.extend(["--progress-file", str(progress_file)])
    subprocess.run(args, check=True)
    os.replace(part, out_pv)


def _popout_margins(cache_dir: Path, key: str) -> dict[str, float]:
    """Canvas-extension margins the bake recorded ({key}.json), normalized to the base frame.
    The editor composes these into the clip's display position so the extended canvas lands
    exactly where the un-extended one did."""
    try:
        with open(cache_dir / f"{key}.json", encoding="utf-8") as f:
            m = (json.load(f) or {}).get("margins") or {}
    except (OSError, ValueError):
        m = {}
    return {k: float(m.get(k) or 0.0) for k in ("l", "t", "r", "b")}


def _popout_read_progress(progress_file: Path) -> dict[str, Any]:
    try:
        with open(progress_file, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


@router.post("/popout-overlay")
async def generate_popout_overlay(payload: dict = Body(...)):
    """Start (or reuse) the pop-out overlay bake for one clip and return immediately with the
    cache key + bake window; the editor polls /popout-overlay/status and shows a progress bar.
    The card box / intensity / shadow are captured once at apply (template look) — the display
    position is the user's and never triggers a re-bake; neither do trims within the pad."""
    room_id = str(payload.get("room_id") or "")
    asset_id = str(payload.get("asset_id") or "")
    if not room_id or not asset_id:
        raise HTTPException(status_code=400, detail="room_id and asset_id required")
    asset = next((a for a in _read_assets(room_id) if a.get("id") == asset_id), None)
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    source_path = _asset_hires_path(asset)  # matte from the ORIGINAL, not the low-res proxy
    fmt = str(payload.get("format") or "9:16")
    W, H = _output_size(fmt)
    box_px = _popout_box_px(payload.get("position"), W, H)
    ss = max(0.0, float(payload.get("source_start") or 0.0))
    se = max(ss + 0.1, float(payload.get("source_end") or (ss + 4.0)))
    intensity = str(payload.get("intensity") or "mid")
    # contact shadow is opt-in now (user: no black ring / no translucent silhouette)
    shadow = payload.get("shadow") is True
    bs, be = _popout_bake_range(asset, ss, se)
    key = _popout_key(asset_id, bs, be, box_px, W, H, intensity, shadow)
    cache_dir = _popout_cache_dir(room_id)
    out_pv = cache_dir / f"{key}.pv.mp4"
    progress_file = cache_dir / f"{key}.progress.json"
    resp = {"key": key, "bake_start": bs, "bake_end": be, "format": fmt, "bake_v": 6,
            "url": f"/api/v1/production-assets/popout-overlay/media?room_id={room_id}&key={key}"}
    if out_pv.exists() and out_pv.stat().st_size > 0:
        return {**resp, "ready": True, "progress": 100, "cached": True,
                "margins": _popout_margins(cache_dir, key)}
    flight_key = f"{room_id}/{key}"
    prog = _popout_read_progress(progress_file)
    if _POPOUT_BAKING.get(flight_key):
        return {**resp, "ready": False, "progress": int(prog.get("pct") or 0)}

    async def _bake() -> None:
        try:
            await asyncio.to_thread(
                _popout_bake_sync, source_path, out_pv, box_px, W, H, bs, be,
                intensity, shadow, progress_file)
        except Exception as exc:  # noqa: BLE001
            logger.warning("popout overlay generation failed (%s): %s", key, exc)
            try:
                with open(progress_file, "w", encoding="utf-8") as f:
                    json.dump({"done": 0, "total": 1, "pct": 0, "error": str(exc)}, f)
            except OSError:
                pass
        finally:
            _POPOUT_BAKING.pop(flight_key, None)

    _POPOUT_BAKING[flight_key] = True
    asyncio.create_task(_bake())
    return {**resp, "ready": False, "progress": 0}


@router.get("/popout-overlay/status")
async def get_popout_overlay_status(room_id: str = Query(...), key: str = Query(...)):
    safe = re.sub(r"[^0-9a-f]", "", key)[:32]
    cache_dir = ASSET_ROOT / room_id / "popout-cache"
    out_pv = cache_dir / f"{safe}.pv.mp4"
    if out_pv.exists() and out_pv.stat().st_size > 0:
        return {"ready": True, "progress": 100, "margins": _popout_margins(cache_dir, safe)}
    prog = _popout_read_progress(cache_dir / f"{safe}.progress.json")
    if prog.get("error"):
        return {"ready": False, "progress": 0, "error": str(prog["error"])}
    running = _POPOUT_BAKING.get(f"{room_id}/{safe}", False)
    # a progress file without a live bake (e.g. server restarted mid-bake) is stale — tell the
    # editor so it can re-POST instead of watching a frozen bar
    if not running and prog:
        return {"ready": False, "progress": int(prog.get("pct") or 0), "stale": True}
    return {"ready": False, "progress": int(prog.get("pct") or 0), "running": running}


@router.get("/popout-overlay/media")
async def get_popout_overlay(request: Request, room_id: str = Query(...), key: str = Query(...),
                             stream: str = Query("color")):
    """Serve a single-track remux of the bake for the browser preview: `stream=color` (v:0) or
    `stream=alpha` (v:1, matte in luma). Both are plain H.264 → HW-decoded <video> elements;
    the editor merges them on a canvas (no VP9 encode anywhere). Legacy pre-v4 keys still serve
    their .webm so old clips keep previewing until they are auto-upgraded."""
    safe = re.sub(r"[^0-9a-f]", "", key)[:32]
    cache_dir = ASSET_ROOT / room_id / "popout-cache"
    out_pv = cache_dir / f"{safe}.pv.mp4"
    if not out_pv.exists():
        # legacy fallback serves the .webm for the COLOR stream only — it carries its own alpha,
        # and handing it out as the matte would cut the color by its luma (wrong)
        legacy = (cache_dir / f"{safe}.webm").resolve()
        if stream != "alpha" and legacy.exists() and legacy.is_file():
            return _range_file_response(legacy, request)
        raise HTTPException(status_code=404, detail="overlay not found")
    which = "alpha" if stream == "alpha" else "color"
    track = 1 if which == "alpha" else 0
    remux = cache_dir / f"{safe}.{which}.mp4"
    if not remux.exists() or remux.stat().st_size == 0 or remux.stat().st_mtime < out_pv.stat().st_mtime:
        part = cache_dir / f"{safe}.{which}.part.mp4"
        await asyncio.to_thread(subprocess.run, [
            _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(out_pv),
            "-map", f"0:v:{track}", "-c", "copy", "-movflags", "+faststart", str(part)], check=True)
        os.replace(part, remux)
    return _range_file_response(remux.resolve(), request)


# --- SAM 3 tracked blur-mask bake ------------------------------------------------------------
# One bake per (asset, padded source range, target spec) produces `{key}.mask.mp4` — a
# grayscale H.264 mask video (255 = blur here), CFR 30, aligned to the padded window.
# scripts/blur_mask_bake.py runs in the dedicated venv_sam3 env (SAM 3.1 needs py3.12+;
# the sandbox is py3.10). Two engines inside the script: box/points-only -> fast
# tracker-only (~0.5s/frame), text concept -> multiplex PCS (~4s/frame/object).
# The native editor and export consume the mask directly (mask x blur / maskedmerge).
BLUR_BAKE_PAD_S = 1.5
_BLUR_BAKING: dict[str, bool] = {}  # f"{room_id}/{key}" -> in-flight (this process)
VENV_SAM3_PY = PROJECT_ROOT / "venv_sam3" / "Scripts" / "python.exe"


def _blur_cache_dir(room_id: str) -> Path:
    d = ASSET_ROOT / room_id / "blur-cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _blur_read_progress(progress_file: Path) -> dict[str, Any]:
    """blur_mask_bake.py writes {"stage": str, "progress": 0..1}."""
    try:
        with open(progress_file, encoding="utf-8") as f:
            p = json.load(f) or {}
        return {"pct": int(float(p.get("progress") or 0) * 100), "stage": p.get("stage")}
    except (OSError, ValueError):
        return {}


BLUR_WORKER_PORT = 8876


def _blur_job_payload(source_path: Path, out_mask: Path, spec: dict[str, Any],
                      bs: float, be: float, progress_file: Path) -> dict[str, Any]:
    """The bake job in blur_mask_bake CLI vocabulary (shared by the resident worker and
    the classic one-shot subprocess)."""
    job: dict[str, Any] = {
        "src": str(source_path), "out": str(out_mask),
        "start": round(bs, 3), "duration": round(max(0.1, be - bs), 3), "fps": 30,
        "feather": int(spec.get("feather") or 3), "dilate": int(spec.get("dilate") or 2),
        "progress_file": str(progress_file),
    }
    # anchor = the SOURCE second whose frame defines "the object inside the box"
    # (the editor sends the playhead frame the user was looking at). Script wants it
    # relative to the window start.
    if spec.get("anchor") is not None:
        job["anchor"] = round(min(max(0.0, float(spec["anchor"]) - bs), max(0.0, be - bs - 0.05)), 3)
    if spec.get("prompt"):
        job["prompt"] = str(spec["prompt"])
    if spec.get("box"):
        x, y, w, h = [float(v) for v in spec["box"]]
        job["box"] = f"{x:.4f},{y:.4f},{w:.4f},{h:.4f}"
    pts = [f"{float(p[0]):.4f},{float(p[1]):.4f},{'+' if int(p[2]) else '-'}"
           for p in (spec.get("points") or [])]
    if pts:
        job["point"] = pts
    if spec.get("keep_ids"):
        job["keep_ids"] = ",".join(str(int(v)) for v in spec["keep_ids"])
    return job


def _blur_worker_post(path: str, payload: dict[str, Any], timeout: float) -> dict[str, Any] | None:
    """POST to the resident worker; None when it is not reachable (spawn or fall back)."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(
        f"http://127.0.0.1:{BLUR_WORKER_PORT}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        # worker reached but the bake failed — surface it, don't silently re-run cold
        try:
            detail = json.loads(e.read() or b"{}").get("error")
        except ValueError:
            detail = str(e)
        raise RuntimeError(f"blur worker bake failed: {detail}")
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
        return None


def _ensure_blur_worker() -> bool:
    """Spawn the resident worker DETACHED (it must survive sandbox restarts) and wait for
    /health. Returns False when it cannot be started (caller falls back to one-shot)."""
    import urllib.request
    script = PROJECT_ROOT / "scripts" / "blur_mask_worker.py"
    if not VENV_SAM3_PY.exists() or not script.exists():
        return False
    try:
        # `cmd /c start` breaks the parent-child chain: the sandbox restarts with
        # taskkill /T (tree kill) and a directly-spawned worker died with it every time.
        # cmd exits immediately, the worker is orphaned, the tree walk can't reach it.
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            ["cmd", "/c", "start", "/b", "", str(VENV_SAM3_PY), "-u", str(script)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags, close_fds=True)
    except OSError as exc:
        logger.warning("blur worker spawn failed: %s", exc)
        return False
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{BLUR_WORKER_PORT}/health", timeout=2):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def _blur_mask_bake_sync(source_path: Path, out_mask: Path, spec: dict[str, Any],
                         bs: float, be: float, progress_file: Path) -> None:
    """Blocking bake — call in a thread. Three rungs: resident worker (models stay on the
    GPU, ~0s start) -> spawn the worker then retry -> classic one-shot subprocess (pays
    the ~24s model load). Files are published atomically by the bake itself."""
    job = _blur_job_payload(source_path, out_mask, spec, bs, be, progress_file)
    r = _blur_worker_post("/bake", job, timeout=3600)
    if r is None and _ensure_blur_worker():
        r = _blur_worker_post("/bake", job, timeout=3600)
    if r is not None:
        if not r.get("ok"):
            raise RuntimeError(f"blur worker bake failed: rc={r.get('rc')}")
        return
    logger.warning("blur worker unavailable — one-shot subprocess fallback (cold load)")
    script = PROJECT_ROOT / "scripts" / "blur_mask_bake.py"
    if not VENV_SAM3_PY.exists():
        raise RuntimeError(f"venv_sam3 missing ({VENV_SAM3_PY}) — see scripts/blur_mask_bake.py header")
    args = [str(VENV_SAM3_PY), "-u", str(script), job["src"], "--out", job["out"],
            "--start", str(job["start"]), "--duration", str(job["duration"]),
            "--fps", "30", "--feather", str(job["feather"]), "--dilate", str(job["dilate"]),
            "--progress-file", job["progress_file"]]
    if "anchor" in job:
        args += ["--anchor", str(job["anchor"])]
    if job.get("prompt"):
        args += ["--prompt", job["prompt"]]
    if job.get("box"):
        args += ["--box", job["box"]]
    for p in job.get("point") or []:
        args += ["--point", p]
    if job.get("keep_ids"):
        args += ["--keep-ids", job["keep_ids"]]
    subprocess.run(args, check=True)


def _blur_prompt_to_english(prompt: str) -> str:
    """SAM 3's text encoder is trained on ENGLISH noun phrases — translate non-ASCII
    prompts via the flat-rate CLI (never the metered API). Blocking; call in a thread."""
    p = (prompt or "").strip()
    if not p or all(ord(ch) < 128 for ch in p):
        return p
    try:
        from app.agent.cli_runner import run_oneshot_cli
        out = run_oneshot_cli(
            "Translate this Japanese description of a VISUAL object into a SHORT English "
            "noun phrase for an open-vocabulary object detector (examples: 'person in red "
            "shirt', 'license plate', 'coffee cup'). Use the pattern '<noun> in <attribute>' "
            "for clothing/appearance — NEVER the word 'wearing' (it breaks the detector). "
            "Reply with the noun phrase ONLY.\n\n" + p,
            "haiku", 45)
        out = (out or "").strip().strip('"').strip()
        return out or p
    except Exception as exc:  # noqa: BLE001
        logger.warning("blur prompt translation failed (%s); using raw prompt", exc)
        return p


def _ensure_blur_mask_started(room_id: str, asset: dict[str, Any], spec: dict[str, Any],
                              ss: float, se: float) -> dict[str, Any]:
    """Start (or reuse) a tracked blur-mask bake. Sync-safe: usable from the async endpoint
    AND from the Dan assembler (plain thread, no event loop needed). Returns the same shape
    the endpoint responds with; the mask lands in blur-cache/{key}.mask.mp4."""
    source_path = _asset_hires_path(asset)
    asset_id = str(asset.get("id"))
    bs = max(0.0, ss - BLUR_BAKE_PAD_S)
    be = se + BLUR_BAKE_PAD_S
    meta = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else {}
    dur = float(meta.get("duration") or 0)
    if dur > 0:
        be = min(be, dur)
    bs, be = round(bs, 3), round(max(be, bs + 0.1), 3)
    key_src = f"v2|{asset_id}|{bs:.3f}|{be:.3f}|{json.dumps(spec, sort_keys=True)}"
    key = hashlib.sha1(key_src.encode()).hexdigest()[:16]
    cache_dir = _blur_cache_dir(room_id)
    out_mask = cache_dir / f"{key}.mask.mp4"
    progress_file = cache_dir / f"{key}.progress.json"
    resp = {"key": key, "bake_start": bs, "bake_end": be, "fps": 30,
            "path": str(out_mask),
            "url": f"/api/v1/production-assets/blur-mask/media?room_id={room_id}&key={key}"}
    if out_mask.exists() and out_mask.stat().st_size > 0:
        return {**resp, "ready": True, "progress": 100, "cached": True}
    flight_key = f"{room_id}/{key}"
    prog = _blur_read_progress(progress_file)
    if _BLUR_BAKING.get(flight_key):
        return {**resp, "ready": False, "progress": int(prog.get("pct") or 0)}

    def _bake() -> None:
        try:
            _blur_mask_bake_sync(source_path, out_mask, spec, bs, be, progress_file)
        except Exception as exc:  # noqa: BLE001
            logger.warning("blur mask bake failed (%s): %s", key, exc)
            try:
                with open(progress_file, "w", encoding="utf-8") as f:
                    json.dump({"stage": "error", "progress": 0, "error": str(exc)}, f)
            except OSError:
                pass
        finally:
            _BLUR_BAKING.pop(flight_key, None)

    _BLUR_BAKING[flight_key] = True
    threading.Thread(target=_bake, daemon=True, name=f"blur-bake-{key}").start()
    return {**resp, "ready": False, "progress": 0}


@router.post("/blur-mask")
async def generate_blur_mask(payload: dict = Body(...)):
    """Start (or reuse) a tracked blur-mask bake for one clip window and return immediately
    with the cache key; the editor polls /blur-mask/status. Target = box (fast single-object)
    or prompt (noun phrase -> ALL instances; Japanese is auto-translated) or points."""
    room_id = str(payload.get("room_id") or "")
    asset_id = str(payload.get("asset_id") or "")
    if not room_id or not asset_id:
        raise HTTPException(status_code=400, detail="room_id and asset_id required")
    asset = next((a for a in _read_assets(room_id) if a.get("id") == asset_id), None)
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    prompt = str(payload.get("prompt") or "").strip() or None
    if prompt:
        prompt = await asyncio.to_thread(_blur_prompt_to_english, prompt)
    spec = {
        "prompt": prompt,
        "box": payload.get("box"),
        "points": payload.get("points"),
        "keep_ids": payload.get("keep_ids"),
        "feather": payload.get("feather"),
        "dilate": payload.get("dilate"),
        "anchor": payload.get("anchor"),
    }
    if not spec["prompt"] and not spec["box"] and not spec["points"]:
        raise HTTPException(status_code=400, detail="prompt, box or points required")
    ss = max(0.0, float(payload.get("source_start") or 0.0))
    se = max(ss + 0.1, float(payload.get("source_end") or (ss + 4.0)))
    resp = _ensure_blur_mask_started(room_id, asset, spec, ss, se)
    return {**resp, "prompt_used": prompt} if prompt else resp


@router.get("/blur-mask/status")
async def get_blur_mask_status(room_id: str = Query(...), key: str = Query(...)):
    safe = re.sub(r"[^0-9a-f]", "", key)[:16]
    cache_dir = ASSET_ROOT / room_id / "blur-cache"
    out_mask = cache_dir / f"{safe}.mask.mp4"
    if out_mask.exists() and out_mask.stat().st_size > 0:
        return {"ready": True, "progress": 100, "path": str(out_mask)}
    prog = _blur_read_progress(cache_dir / f"{safe}.progress.json")
    try:
        with open(cache_dir / f"{safe}.progress.json", encoding="utf-8") as f:
            err = (json.load(f) or {}).get("error")
    except (OSError, ValueError):
        err = None
    if err:
        return {"ready": False, "progress": 0, "error": str(err)}
    running = _BLUR_BAKING.get(f"{room_id}/{safe}", False)
    if not running and prog:
        return {"ready": False, "progress": int(prog.get("pct") or 0), "stale": True}
    return {"ready": False, "progress": int(prog.get("pct") or 0),
            "stage": prog.get("stage"), "running": running}


@router.get("/blur-mask/media")
async def get_blur_mask_media(request: Request, room_id: str = Query(...), key: str = Query(...)):
    safe = re.sub(r"[^0-9a-f]", "", key)[:16]
    out_mask = (ASSET_ROOT / room_id / "blur-cache" / f"{safe}.mask.mp4").resolve()
    if not out_mask.exists():
        raise HTTPException(status_code=404, detail="mask not found")
    return _range_file_response(out_mask, request)


@router.post("/upload", response_model=ProductionAsset)
async def upload_asset(
    background_tasks: BackgroundTasks,
    room_id: str = Query(...),
    file: UploadFile = File(...),
    current_user: TokenData = Depends(get_current_user),
):
    room_dir = _room_dir(room_id)
    original_name = file.filename or f"asset-{uuid.uuid4()}"
    suffix = Path(original_name).suffix
    saved_name = f"{uuid.uuid4()}{suffix}"
    saved_path = room_dir / saved_name

    size = 0
    with saved_path.open("wb") as out:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            out.write(chunk)

    request = RegisterAssetRequest(
        room_id=room_id,
        uri=str(saved_path),
        source_type="upload",
        make_proxy=True,
    )
    asset = await register_asset(request, background_tasks, current_user)
    asset["filename"] = original_name
    metadata = asset.get("metadata") or {}
    metadata["upload_size"] = size
    asset["metadata"] = metadata
    _update_asset(room_id, asset["id"], {"filename": original_name, "metadata": metadata})
    return asset


class ImportFileRequest(BaseModel):
    room_id: str
    url: str
    name: str | None = None


@router.post("/import-file", response_model=ProductionAsset)
async def import_chat_file(
    data: ImportFileRequest,
    background_tasks: BackgroundTasks,
    current_user: TokenData = Depends(get_current_user),
):
    """チャットに貼ったダンのファイル（/api/v1/files/<名前>）を、この部屋の素材にする（2026-11-26 本人
    「ドラッグアンドドロップでも入れれるようにして」。チャットの添付をタイムラインへ引きずった時）。"""
    value = data.url.strip()
    path = urllib.parse.unquote(urllib.parse.urlparse(value).path if "://" in value else value.split("?", 1)[0])
    if not path.startswith("/api/v1/files/"):
        raise HTTPException(status_code=400, detail="not a Dan file")
    name = path[len("/api/v1/files/"):].strip("/")
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise HTTPException(status_code=400, detail="bad file name")
    root = UPLOADS_DIR.resolve()
    src = (root / name).resolve()
    if src.parent != root or not src.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    if _kind_for(name) not in {"video", "image", "audio"}:
        raise HTTPException(status_code=400, detail="not a video, image or audio file")
    saved = _room_dir(data.room_id) / f"{uuid.uuid4()}{src.suffix.lower()}"
    try:
        os.link(src, saved)
    except OSError:
        shutil.copy2(src, saved)
    request = RegisterAssetRequest(room_id=data.room_id, uri=str(saved), source_type="upload", make_proxy=True)
    asset = await register_asset(request, background_tasks, current_user)
    filename = (data.name or "").strip() or name
    asset["filename"] = filename
    _update_asset(data.room_id, asset["id"], {"filename": filename})
    return asset


def one_work(contents, content_id):
    mine = next((c for c in contents if c.get('id') == content_id), None)
    if mine is None: return contents
    video = mine.get('video_id') or content_id
    return [c for c in contents if c is mine or c.get('id') == video or c.get('video_id') == video]


@router.get("/contents", response_model=list[ProductionContent])
async def list_contents(
    room_id: str = Query(...),
    only: str = Query('', max_length=200),
    current_user: TokenData = Depends(get_current_user),
):
    contents = _read_contents(room_id)
    if only:   # 通話の画面: 開く作品と、ひと組の動画・サムネだけ（部屋の全作品は10MBを超えることがある。2026-12-26）
        contents = one_work(contents, only)
    # 渡すタイムラインには版（_rev）を付けて控える。エディターは保存の時にどの版から直したかを言い、
    # 古い画面の保存でもダンの直しを消さない（app/services/timeline_revs.py）
    from app.services import timeline_revs
    timeline_revs.stamp_contents(room_id, contents)
    return contents


@router.post("/contents/{content_id}/timeline-xml")
def export_timeline_xml(content_id: str, sequence: dict = Body(...), room_id: str = Query(...),
                        current_user: TokenData = Depends(get_current_user)):
    from app.services.timeline_xml import make_xml
    content = next((c for c in _read_contents(room_id) if c['id'] == content_id), None)
    if content is None:
        raise HTTPException(404, "作品が見つかりません")
    assets = {a['id']: a for a in _read_assets(room_id)}
    try:
        return make_xml(sequence, assets, content.get('title') or 'タイムライン')
    except (KeyError, ValueError, TypeError, OverflowError, AttributeError) as exc:
        raise HTTPException(422, "タイムラインのクリップと時刻を確認してください") from exc


@router.get("/contents/{content_id}/edit-feed")
async def content_edit_feed(
    content_id: str,
    room_id: str = Query(...),
    after: int = Query(-1),
    current_user: TokenData = Depends(get_current_user),
):
    """Dan's published timeline steps after `after`, for the open editor to replay as motion.

    after<0 only returns the current position (an editor that just opened does not replay
    history). When steps exist, the live sequence comes with them so the replay ends exactly
    on what is saved."""
    from app.services import timeline_draft as td
    last, rows = td.read_edit_feed(room_id, content_id, after)
    if after < 0 or not rows:
        return {"last": last, "entries": []}
    content = next((c for c in _read_contents(room_id) if str(c.get("id")) == str(content_id)), None)
    sequence = ((content or {}).get("timeline") or {}).get("sequence")
    if isinstance(sequence, dict):
        from app.services import timeline_revs
        timeline_revs.remember(room_id, content_id, sequence)
    import time as _time
    # now: the server clock, so the editor can tell how old a step is without trusting its own
    # clock (Windows vs the Mac). Old steps are applied at once, not replayed as motion.
    return {"last": last, "entries": rows[-40:], "sequence": sequence,
            "updated_at": (content or {}).get("updated_at"), "now": _time.time()}


@router.get("/contents/{content_id}/clip-authors")
async def content_clip_authors(
    content_id: str,
    room_id: str = Query(...),
    clip_ids: str = Query(""),
    current_user: TokenData = Depends(get_current_user),
):
    """Who last changed each clip (みきさんの手 / ダン), when and what — for the editor's selected-clip panel."""
    from app.services import timeline_authors
    ids = [c for c in clip_ids.split(",") if c] or None
    return {"clips": timeline_authors.last_by(room_id, content_id, ids)}


@router.post("/contents", response_model=ProductionContent)
async def create_content(
    data: CreateContentRequest,
    current_user: TokenData = Depends(get_current_user),
):
    now = datetime.now(timezone.utc).isoformat()
    source_asset_ids = data.timeline.get("source_asset_ids") if isinstance(data.timeline, dict) else None
    asset_ids = data.asset_ids or ([str(asset_id) for asset_id in source_asset_ids] if isinstance(source_asset_ids, list) else [])
    content = ProductionContent(
        id=str(uuid.uuid4()),
        room_id=data.room_id,
        title=data.title.strip() or "Untitled content",
        format=data.format,
        asset_ids=asset_ids,
        timeline=data.timeline,
        created_at=now,
        updated_at=now,
    ).model_dump()
    contents = _read_contents(data.room_id)
    contents.append(content)
    _write_contents(data.room_id, contents)
    return content


@router.patch("/contents/{content_id}", response_model=ProductionContent)
async def update_content(
    content_id: str,
    data: SaveContentRequest,
    request: Request,
    room_id: str = Query(...),
    current_user: TokenData = Depends(get_current_user),
):
    from app.services.timeline_draft import ContentsLock
    with ContentsLock(room_id):
        return _update_content_locked(content_id, data, request, room_id)


def _update_content_locked(content_id: str, data: SaveContentRequest, request: Request, room_id: str):
    contents = _read_contents(room_id)
    now = datetime.now(timezone.utc).isoformat()
    for content in contents:
        if content.get("id") == content_id:
            if data.title is not None and data.title.strip():
                content["title"] = data.title.strip()
            authored = None
            if data.timeline is not None:
                # 画面からの保存はみきさんの手（2026-11-15 本人「誰が動かしたか分かるようにしないと」）。
                # エディターは X-Timeline-Actor: owner を付けて送る。付いていない保存（台本・道具）は「画面の外」。
                from app.services import timeline_authors, timeline_revs
                before_seq = ((content.get("timeline") or {}) if isinstance(content.get("timeline"), dict) else {}).get("sequence")
                after_seq = data.timeline.get("sequence") if isinstance(data.timeline, dict) else None
                if isinstance(after_seq, dict):
                    after_seq.pop(timeline_revs.REV_KEY, None)
                # 古い画面からの保存: 画面が直し始めた版と今の版が違えば、画面が知らない直し（ダンの直し・
                # 別の画面の直し）を残してクリップごとに重ねる。2026-11-25 寝ていたタブの保存がダンの直し
                # 72か所を消し、本人が開き直しても直しが見えなかった
                if isinstance(after_seq, dict) and isinstance(before_seq, dict) and data.base_rev \
                        and data.base_rev != timeline_revs.rev_of(before_seq):
                    base = timeline_revs.load(room_id, content_id, data.base_rev)
                    if base is None:
                        raise HTTPException(status_code=409, detail={
                            "stale": True, "message": "画面の中身が古いので、最新のタイムラインを読み直してください"})
                    merged, _stats = timeline_revs.merge(base, after_seq, before_seq)
                    data.timeline["sequence"] = merged
                    after_seq = merged
                if isinstance(after_seq, dict):
                    actor = (timeline_authors.OWNER if (request.headers.get("x-timeline-actor") or "").lower() == "owner"
                             else {"kind": "other", "label": "画面の外からの保存"})
                    # Preserve the values that actually came from the editor even when legacy
                    # placement is normalized below; only record them after the content is saved.
                    from copy import deepcopy
                    authored = (before_seq, deepcopy(after_seq), actor)
                    # picture clips are stored in one form (サイズ・左右・上下・キーフレーム): an old
                    # tab writing boxes is converted here, this work only (other works' drafts keep their hash)
                    from app.services.clip_placement import normalize_contents
                    normalize_contents([{"timeline": data.timeline, "format": content.get("format")}], lambda: _read_assets(room_id))
                content["timeline"] = data.timeline
            if data.asset_ids is not None:
                content["asset_ids"] = data.asset_ids
            if data.status is not None:
                content["status"] = data.status
            content["updated_at"] = now
            _write_contents(room_id, contents)
            if authored is not None:
                timeline_authors.record(room_id, content_id, *authored)
            seq = (content.get("timeline") or {}).get("sequence") if isinstance(content.get("timeline"), dict) else None
            if isinstance(seq, dict):
                from app.services import timeline_revs
                timeline_revs.remember(room_id, content_id, seq)
            return content
    raise HTTPException(status_code=404, detail="Content not found")


@router.delete("/contents/{content_id}")
async def delete_content(
    content_id: str,
    room_id: str = Query(...),
    current_user: TokenData = Depends(get_current_user),
):
    contents = _read_contents(room_id)
    target_content = next((content for content in contents if content.get("id") == content_id), None)
    next_contents = [content for content in contents if content.get("id") != content_id]
    if len(next_contents) == len(contents):
        raise HTTPException(status_code=404, detail="Content not found")
    for content in next_contents:   # 消した動画のサムネは、ひとり立ちで一覧に出てこないよう控えに回す（消さない）
        if content.get("video_id") == content_id:
            content["archived"] = True
    _write_contents(room_id, next_contents)
    from app.services.editor_conversation_lifecycle import purge
    purge(_room_dir(room_id), content_id)
    jobs = _read_jobs(room_id)
    removed_jobs = [job for job in jobs if job.get("content_id") == content_id]
    _write_jobs(room_id, [job for job in jobs if job.get("content_id") != content_id])
    for job in removed_jobs:
        job_id = str(job.get("id") or "")
        if not job_id:
            continue
        job_dir = (_room_dir(room_id) / "jobs" / job_id).resolve()
        try:
            if job_dir.exists() and job_dir.is_dir() and _room_dir(room_id).resolve() in job_dir.parents:
                shutil.rmtree(job_dir)
        except Exception:
            pass

    output_asset_ids = {
        str(output.get("asset_id"))
        for output in ((target_content or {}).get("outputs") or [])
        if isinstance(output, dict) and output.get("asset_id")
    }
    if output_asset_ids:
        assets = _read_assets(room_id)
        kept_assets = []
        for asset in assets:
            if str(asset.get("id")) in output_asset_ids and asset.get("source_type") == "generated":
                _remove_asset_files(asset)
                continue
            kept_assets.append(asset)
        _write_assets(room_id, kept_assets)
    return {"ok": True}


def _load_content_decisions(room_id: str, content_id: str, timeline: dict[str, Any]) -> dict[str, Any] | None:
    """The editing decisions for a content: prefer the copy stored on the timeline; fall back to
    the latest dan_plan job's dan_timeline.json (for contents generated before we stored it)."""
    d = timeline.get("decisions")
    if isinstance(d, dict) and d.get("spine"):
        return d
    jobs = [j for j in _read_jobs(room_id) if j.get("content_id") == content_id]
    jobs.sort(key=lambda j: str(j.get("created_at") or ""), reverse=True)
    for j in jobs:
        jid = str(j.get("id") or "")
        if not jid:
            continue
        p = _room_dir(room_id) / "jobs" / jid / "dan_timeline.json"
        if p.exists():
            try:
                saved = json.loads(p.read_text(encoding="utf-8"))
                dd = saved.get("decisions") if isinstance(saved, dict) else None
                if isinstance(dd, dict) and dd.get("spine"):
                    return dd
            except Exception:
                continue
    return None


def _recut_assemble(room_id: str, content_id: str, decisions: dict[str, Any], asset_ids: list[str], fmt: str) -> dict[str, Any] | None:
    """Re-assemble a content's timeline from stored decisions with (possibly) new cut params.
    Whisper analysis is cached on asset metadata, so this is fast and uses no LLM."""
    assets = _read_assets(room_id)
    wanted = {str(a) for a in asset_ids}
    src_assets = [
        {"id": a.get("id"), "kind": a.get("kind"), "filename": a.get("filename"),
         "local_path": a.get("local_path"), "proxy_path": a.get("proxy_path"), "metadata": a.get("metadata")}
        for a in assets if str(a.get("id")) in wanted
    ]
    transcripts = _run_audio_analysis(room_id, f"recut_{content_id}", src_assets)
    # recut は高速性が売り（docstring どおり LLM を使わない）— テロップは従来経路。
    # スライダーの明示しきい値が最優先なので pause floor も適用しない
    return _assemble_sequence_from_decisions(
        decisions, transcripts, room_id, fmt, llm_captions=False, enforce_pause_floor=False
    )


_CAPTION_CACHE_GUARD = __import__("threading").Lock()
_CAPTION_INFLIGHT: set[str] = set()


@router.post("/caption-cache")
async def caption_cache(
    payload: dict[str, Any] = Body(...),
    current_user: TokenData = Depends(get_current_user),
):
    """Designed-caption PNGs for the NATIVE preview — the exact /caption-frame render the
    export burns in, cached per (canvas, text, words, design). Returns key/path/ready per
    item immediately; missing ones render in a background thread (one browser launch for
    the whole batch) and appear on disk, where the native app picks them up."""
    room_id = str(payload.get("room_id") or "")
    if not room_id:
        raise HTTPException(status_code=400, detail="room_id required")
    out_w = int(payload.get("outW") or 1080)
    out_h = int(payload.get("outH") or 1920)
    items = payload.get("items") if isinstance(payload.get("items"), list) else []
    cache_dir = _room_dir(room_id) / "caption-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    to_render: list[dict[str, Any]] = []
    render_keys: list[str] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        text = str(it.get("text") or "").strip()
        design = it.get("design") if isinstance(it.get("design"), dict) else {}
        words = it.get("words") if isinstance(it.get("words"), list) else []
        key_src = json.dumps(
            {"w": out_w, "h": out_h, "t": text, "d": design, "words": words},
            ensure_ascii=False, sort_keys=True,
        )
        key = hashlib.sha1(key_src.encode()).hexdigest()[:16]
        png = cache_dir / f"{key}.png"
        ready = png.exists() and png.stat().st_size > 0
        results.append({"key": key, "ready": ready})
        if not ready and text:
            with _CAPTION_CACHE_GUARD:
                if key in _CAPTION_INFLIGHT:
                    continue
                _CAPTION_INFLIGHT.add(key)
            render_keys.append(key)
            # animated designs get their MID frame — a designed still beats plain text;
            # the export still burns the full animation
            to_render.append({"png": str(png), "text": text, "time": 0.0,
                              "design": design, "words": words})
    if to_render:
        spec_path = cache_dir / f"_spec_{render_keys[0]}.json"
        spec_path.write_text(
            json.dumps({"outW": out_w, "outH": out_h,
                        "web_base": os.environ.get("DAN_CAPTION_RENDER_BASE", "http://127.0.0.1:3000"),
                        "items": to_render}, ensure_ascii=False),
            encoding="utf-8",
        )

        def _run(spec=spec_path, keys=tuple(render_keys)) -> None:
            try:
                script = PROJECT_ROOT / "scripts" / "render_caption_pngs.py"
                cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.run([sys.executable, str(script), str(spec)],
                               capture_output=True, timeout=600, creationflags=cflags)
            except Exception as exc:  # noqa: BLE001
                logger.warning("caption-cache render failed: %s", exc)
            finally:
                with _CAPTION_CACHE_GUARD:
                    for k in keys:
                        _CAPTION_INFLIGHT.discard(k)
                try:
                    spec.unlink()
                except Exception:  # noqa: BLE001
                    pass

        __import__("threading").Thread(target=_run, daemon=True).start()
    return {"results": results, "rendering": len(to_render)}


@router.post("/contents/{content_id}/recut")
async def recut_content(
    content_id: str,
    payload: dict[str, Any] = Body(default={}),
    room_id: str = Query(...),
    current_user: TokenData = Depends(get_current_user),
):
    """Re-cut (re-assemble) the timeline with adjusted silence threshold / pads, FireCut-style.
    Rebuilds from the stored editing decisions + cached transcript — Dan's semantic decisions
    (what to keep/drop) are unchanged; only the silence/dead-air tightness is re-applied."""
    contents = _read_contents(room_id)
    content = next((c for c in contents if c.get("id") == content_id), None)
    if not content:
        raise HTTPException(status_code=404, detail="Content not found")
    timeline = dict(content.get("timeline") or {})
    decisions = _load_content_decisions(room_id, content_id, timeline)
    if not decisions:
        raise HTTPException(status_code=400, detail="この素材は自動カット情報が無いため再カットできません（ダンで作り直してください）")
    d = dict(decisions)
    if payload.get("silence_threshold") is not None:
        try:
            d["silence_threshold"] = max(0.2, min(3.0, float(payload["silence_threshold"])))
        except Exception:
            pass
    if payload.get("lead") is not None:
        try:
            d["lead"] = max(0.0, min(1.0, float(payload["lead"])))
        except Exception:
            pass
    if payload.get("tail") is not None:
        try:
            d["tail"] = max(0.0, min(1.5, float(payload["tail"])))
        except Exception:
            pass
    fmt = str(timeline.get("format") or content.get("format") or "9:16")
    asset_ids = content.get("asset_ids") or []
    try:
        sequence = await asyncio.to_thread(_recut_assemble, room_id, content_id, d, asset_ids, fmt)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"再カットに失敗しました: {exc}")
    if not sequence:
        raise HTTPException(status_code=500, detail="再カットの組み立てに失敗しました（解析データが無い可能性）")
    timeline["sequence"] = sequence
    timeline["decisions"] = d
    _update_content(room_id, content_id, {"timeline": timeline})
    return {
        "ok": True,
        "cut_params": sequence.get("cut_params"),
        "removed_total": sequence.get("removed_total"),
        "cut_count": len(sequence.get("cut_meta") or []),
        "clip_count": sum(len(t.get("clips") or []) for t in sequence.get("tracks", [])),
        "duration": sequence.get("duration"),
        "sequence": sequence,
    }


def _caption_sync_source_clips(sequence: dict[str, Any]) -> list[dict[str, Any]]:
    """Clips carrying the speech + source mapping used to time a caption: prefer dialogue audio
    clips; fall back to base (non-PiP) video clips. One set only, so words aren't double-counted."""
    audio: list[dict[str, Any]] = []
    video: list[dict[str, Any]] = []
    for track in sequence.get("tracks") or []:
        tt = track.get("type")
        for cl in track.get("clips") or []:
            if not isinstance(cl, dict):
                continue
            if tt == "audio" and cl.get("role") in (None, "dialogue", "main"):
                audio.append(cl)
            elif tt == "video" and str(cl.get("composition") or "") != "pip":
                video.append(cl)
    return audio or video


def _words_for_caption(
    sequence: dict[str, Any], caption: dict[str, Any], analysis_by_asset: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Per-word timeline timings for a caption, by reading the Whisper words of the speech clips
    under it and mapping their asset-seconds to the timeline via each clip's source mapping."""
    cts = float(caption.get("timeline_start") or 0)
    cte = float(caption.get("timeline_end") or cts)
    out: list[dict[str, Any]] = []
    for cl in _caption_sync_source_clips(sequence):
        ts = float(cl.get("timeline_start") or 0)
        te = float(cl.get("timeline_end") or ts)
        if te <= cts or ts >= cte:
            continue
        analysis = analysis_by_asset.get(str(cl.get("asset_id") or ""))
        if not analysis:
            continue
        src0 = float(cl.get("source_start") or 0)
        s_lo = src0 + (max(cts, ts) - ts)
        s_hi = src0 + (min(cte, te) - ts)
        for seg in analysis.get("segments") or []:
            for w in seg.get("words") or []:
                ws = float(w.get("start") or 0)
                we = float(w.get("end") or ws)
                if ws < s_hi and we > s_lo:
                    txt = str(w.get("word") or "").strip()
                    if not txt:
                        continue
                    t0 = ts + (max(ws, s_lo) - src0)
                    t1 = ts + (min(we, s_hi) - src0)
                    out.append({"text": txt, "start": round(t0, 3), "end": round(max(t1, t0 + 0.05), 3)})
    out.sort(key=lambda x: x["start"])
    return out


_AUDIO_ANALYSIS_LOCKS: dict[str, threading.Lock] = {}
_AUDIO_ANALYSIS_LOCKS_GUARD = threading.Lock()


def _ensure_audio_analysis(room_id: str, asset_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Return {asset_id: analysis(segments with words)} using cached metadata.audio_analysis when
    present, else running dan_audio_check --words once and caching it on the asset.
    One run per room at a time: concurrent caption syncs used to start the same whole-recording
    Whisper eight times over (16 processes on one Mac, 2026-11-28); the waiters then read the cache."""
    with _AUDIO_ANALYSIS_LOCKS_GUARD:
        lock = _AUDIO_ANALYSIS_LOCKS.setdefault(room_id, threading.Lock())
    with lock:
        return _ensure_audio_analysis_locked(room_id, asset_ids)


def _ensure_audio_analysis_locked(room_id: str, asset_ids: list[str]) -> dict[str, dict[str, Any]]:
    whisper_model = os.environ.get("DAN_PLAN_WHISPER_MODEL", "medium")
    assets = _read_assets(room_id)
    by_id = {a.get("id"): a for a in assets}
    script = PROJECT_ROOT / "scripts" / "dan_audio_check.py"
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    out: dict[str, dict[str, Any]] = {}
    fresh: dict[str, dict[str, Any]] = {}
    for aid in dict.fromkeys(asset_ids):
        a = by_id.get(aid)
        if not a or a.get("kind") != "video":
            continue
        meta = a.get("metadata") if isinstance(a.get("metadata"), dict) else {}
        src = a.get("proxy_path") or a.get("local_path")
        cached = meta.get("audio_analysis")
        cached_has_words = any((seg.get("words") or []) for seg in ((cached or {}).get("segments") or [])) if isinstance(cached, dict) else False
        if (isinstance(cached, dict) and cached.get("segments") and cached_has_words
                and meta.get("audio_analysis_src") == str(src) and meta.get("audio_analysis_model") == whisper_model):
            out[aid] = cached
            continue
        if not src or not Path(src).exists():
            continue
        out_json = Path(src).with_name(Path(src).stem + "_audiocheck.json")
        try:
            subprocess.run(
                [sys.executable, str(script), str(src), "--words", "--json-only", "--model", whisper_model],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=900, check=False, creationflags=cflags,
                env=_caption_transcribe_env(room_id),
            )
            data = json.loads(out_json.read_text(encoding="utf-8")) if out_json.exists() else {}
        except Exception:
            data = {}
        entry = {"asset_id": aid, "duration": data.get("duration"), "segments": data.get("segments") or []}
        out[aid] = entry
        if not entry["segments"]:
            continue  # a failed or stopped run is not a result: leave the asset as it was
        fresh[aid] = {"audio_analysis": entry, "audio_analysis_src": str(src), "audio_analysis_model": whisper_model}
    if fresh:
        # Whisper takes minutes. Writing back the list read before it ran dropped every asset registered in
        # the meantime (14 of them on 2026-11-28). Read the list again and change only these assets.
        rows = _read_assets(room_id)
        for row in rows:
            upd = fresh.get(row.get("id"))
            if upd:
                row["metadata"] = {**(row.get("metadata") if isinstance(row.get("metadata"), dict) else {}), **upd}
        _write_assets(room_id, rows)
    return out


def _is_caption_generation_request(text: str) -> bool:
    low = text.lower()
    generate_terms = (
        "テロップ", "字幕", "キャプション",
        "caption", "subtitle", "subtitles",
    )
    negative_terms = (
        "不要", "いらない", "入れない",
        "付けない", "つけない", "消して",
        "削除", "なし", "無し", "外して",
    )
    if not any(term.lower() in low for term in generate_terms):
        return False
    if any(term in text for term in negative_terms):
        return False
    # Whole-timeline caption GENERATION only. 「テロップを大きくして」「字幕の誤字を直して」
    # 「1:24の字幕をずらして」 are edits of existing captions and belong to the agent /
    # patch paths (misrouting them re-transcribed and replaced every caption: 2026-07).
    edit_terms = ("直して", "修正", "変えて", "大きく", "小さく", "ずらし", "ずれ", "位置", "タイミング",
                  "誤字", "タイポ", "色", "フォント", "サイズ", "移動", "この", "その", "1つ", "一つ", "だけ")
    if any(term in text for term in edit_terms):
        return False
    generate_verbs = ("付けて", "つけて", "入れて", "生成", "作って", "起こし", "全体", "全部", "通し", "自動")
    return any(v in text for v in generate_verbs)


def _caption_text_len(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def _caption_whisper_model() -> str:
    # 'medium' fits an 8GB GPU (large-v3 needs ~10GB VRAM -> CPU fallback -> minutes/asset);
    # override per machine via the env vars below.
    return (
        os.environ.get("DAN_CAPTION_WHISPER_MODEL")
        or os.environ.get("DAN_PLAN_WHISPER_MODEL")
        or os.environ.get("DAN_WHISPER_MODEL")
        or "medium"
    )


def _caption_glossary(room_id: str | None) -> list[tuple[str, str]]:
    """Optional project glossary for transcript cleanup.

    Supported files:
      - uploads/production-assets/<room_id>/caption_terms.json
      - path in DAN_CAPTION_TERMS_JSON

    Formats:
      {"replacements": [{"from": "ライン", "to": "LINE"}]}
      {"ライン": "LINE"}
    """
    paths: list[Path] = []
    if room_id:
        paths.append(_room_dir(room_id) / "caption_terms.json")
    env_path = os.environ.get("DAN_CAPTION_TERMS_JSON")
    if env_path:
        paths.append(Path(env_path))
    replacements: list[tuple[str, str]] = []
    for path in paths:
        try:
            if not path.exists():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        items: list[tuple[Any, Any]] = []
        if isinstance(data, dict) and isinstance(data.get("replacements"), list):
            for item in data.get("replacements") or []:
                if isinstance(item, dict):
                    items.append((item.get("from"), item.get("to")))
        elif isinstance(data, dict):
            items.extend(data.items())
        for src, dst in items:
            src_s = str(src or "").strip()
            dst_s = str(dst or "").strip()
            if src_s and dst_s and src_s != dst_s:
                replacements.append((src_s, dst_s))
    replacements.sort(key=lambda item: len(item[0]), reverse=True)
    return replacements


def _caption_apply_glossary(text: str, glossary: list[tuple[str, str]] | None = None) -> str:
    clean = re.sub(r"\s+", " ", text).strip()
    for src, dst in glossary or []:
        clean = clean.replace(src, dst)
    return clean


def _caption_transcribe_env(room_id: str | None) -> dict[str, str]:
    env = dict(os.environ)
    if env.get("DAN_WHISPER_INITIAL_PROMPT"):
        return env
    terms: list[str] = []
    for src, dst in _caption_glossary(room_id):
        terms.extend([src, dst])
    terms = [t for t in dict.fromkeys(t.strip() for t in terms) if t]
    if terms:
        env["DAN_WHISPER_INITIAL_PROMPT"] = "日本語の会話です。固有名詞と専門用語: " + "、".join(terms[:80])
    return env


def _caption_join_words(words: list[dict[str, Any]], glossary: list[tuple[str, str]] | None = None) -> str:
    raw = "".join(str(w.get("text") or "").strip() for w in words).strip()
    return _caption_apply_glossary(raw, glossary)


def _caption_display_text(text: str, max_line_chars: int = 13) -> str:
    """A readable two-line Japanese caption. Prefer natural punctuation; fall back to a
    balanced split so long captions don't become one heavy block."""
    clean = re.sub(r"\s+", " ", text).strip()
    if _caption_text_len(clean) <= max_line_chars:
        return clean
    chars = list(clean)
    mid = len(chars) // 2
    candidates: list[int] = [i + 1 for i, ch in enumerate(chars) if ch in "。！？!?、，,・ "]
    for marker in (
        "という", "っていう", "なんです", "ですね", "ですよ", "ます", "です", "ました", "でした",
        "ので", "けど", "から", "まで", "には", "では", "なら", "って",
        "とか", "への", "より", "は", "が", "を", "に", "で", "と", "も", "の", "へ",
    ):
        start = 0
        while True:
            idx = clean.find(marker, start)
            if idx < 0:
                break
            candidates.append(idx + len(marker))
            start = idx + len(marker)
    candidates = [
        i for i in set(candidates)
        if 4 <= i <= len(chars) - 4 and _caption_text_len("".join(chars[:i])) <= max_line_chars + 3
    ]
    def split_penalty(i: int) -> int:
        left = chars[i - 1] if i > 0 else ""
        right = chars[i] if i < len(chars) else ""
        penalty = abs(i - mid)
        if re.match(r"[A-Za-z0-9ァ-ヶー]", left) and re.match(r"[A-Za-z0-9ァ-ヶー]", right):
            penalty += 100
        if right in "んゃゅょっぁぃぅぇぉー":
            penalty += 80
        if right in "かがはをにでともの":
            penalty += 50
        if left in "ゃゅょっぁぃぅぇぉ":
            penalty += 80
        return penalty
    if candidates:
        split = min(candidates, key=split_penalty)
    else:
        fallback = [
            i for i in range(4, len(chars) - 3)
            if _caption_text_len("".join(chars[:i])) <= max_line_chars + 4
        ]
        split = min(fallback, key=split_penalty, default=mid)
    return "".join(chars[:split]).strip(" 、,") + "\n" + "".join(chars[split:]).strip(" 、,")


def _caption_text_chunks(text: str, max_chars: int = 22) -> list[str]:
    clean = re.sub(r"\s+", " ", text).strip()
    chunks: list[str] = []
    while _caption_text_len(clean) > max_chars:
        chars = list(clean)
        candidates: list[int] = [i + 1 for i, ch in enumerate(chars) if ch in "。！？!?、，,・ "]
        for marker in (
            "という", "っていう", "なんです", "ですね", "ですよ", "ですか", "ます", "です",
            "ました", "でした", "ので", "けど", "から", "まで", "には", "では", "なら",
            "って", "とか", "への", "より", "は", "が", "を", "に", "で", "と", "も", "の", "へ",
        ):
            start = 0
            while True:
                idx = clean.find(marker, start)
                if idx < 0:
                    break
                candidates.append(idx + len(marker))
                start = idx + len(marker)
        candidates = [i for i in set(candidates) if 5 <= i <= len(chars) - 5 and _caption_text_len(clean[:i]) <= max_chars]
        if candidates:
            split = max(candidates, key=lambda i: (_caption_text_len(clean[:i]), -abs(i - max_chars)))
        else:
            split = max(5, min(len(chars) - 5, max_chars))
            while split > 5 and chars[split] in "んゃゅょっぁぃぅぇぉーかがはをにでとも":
                split -= 1
        chunk = clean[:split].strip(" 、,")
        if chunk:
            chunks.append(chunk)
        clean = clean[split:].strip(" 、,")
    if clean:
        chunks.append(clean)
    return chunks or [text]


def _caption_default_style() -> dict[str, Any]:
    return {
        "font": "noto-sans",
        "color": "#ffffff",
        "outlineColor": "#000000",
        "outlineWidth": 1.65,
        "fontSize": 1.04,
        "y": 0.14,
        "shadow": {"color": "rgba(0,0,0,0.85)", "blur": 10, "dy": 3},
        "animation": "none",
    }


def _caption_boundary_strength(text: str) -> int:
    compact = re.sub(r"\s+", "", text)
    if not compact:
        return 0
    if re.search(r"[。！？!?]$", compact):
        return 100
    if re.search(r"[、，,]$", compact):
        return 72
    strong_suffixes = (
        "ました", "でした", "します", "できます", "あります", "います",
        "ですね", "ですよ", "です", "ます", "なんです",
    )
    medium_suffixes = (
        "という", "っていう", "なので", "ので", "けど", "から", "なら",
        "ところで", "場合", "とき", "時", "あと", "まず",
    )
    weak_suffixes = ("は", "が", "を", "に", "で", "と", "も", "の", "へ")
    if compact.endswith(strong_suffixes):
        return 86
    if compact.endswith(medium_suffixes):
        return 64
    if compact.endswith(weak_suffixes):
        return 28
    return 0


def _caption_bad_group_boundary(cur: list[dict[str, Any]], nxt: dict[str, Any]) -> bool:
    cur_word = str((cur[-1] or {}).get("text") or "").strip()
    next_word = str(nxt.get("text") or "").strip()
    if not cur_word or not next_word:
        return False
    if next_word[0] in "んゃゅょっぁぃぅぇぉー":
        return True
    if re.match(r"^[ぁ-ん]+$", cur_word[-1:]) and re.match(r"^[ぁ-ん]+$", next_word[:1]):
        return True
    if re.match(r"^[ァ-ヶーA-Za-z0-9]+$", cur_word[-1:]) and re.match(r"^[ァ-ヶーA-Za-z0-9]+$", next_word[:1]):
        return True
    if len(re.sub(r"\s+", "", cur_word)) == 1 and not re.search(r"[。！？!?、，,]$", cur_word):
        return True
    return False


def _caption_should_break(
    cur: list[dict[str, Any]],
    nxt: dict[str, Any],
    *,
    glossary: list[tuple[str, str]] | None,
    max_chars: int,
    max_duration: float,
    min_duration: float,
) -> bool:
    candidate = cur + [nxt]
    text = _caption_join_words(candidate, glossary)
    cur_text = _caption_join_words(cur, glossary)
    cur_len = _caption_text_len(cur_text)
    cand_len = _caption_text_len(text)
    dur = float(candidate[-1]["end"]) - float(candidate[0]["start"])
    cur_dur = float(cur[-1]["end"]) - float(cur[0]["start"])
    gap = float(nxt["start"]) - float(cur[-1]["end"])
    segment_break = nxt.get("segment_index") != cur[-1].get("segment_index")
    if gap > 0.38 and cur_dur >= 0.45:
        return True
    if segment_break and cur_dur >= min_duration:
        return True
    if cand_len > max_chars:
        if _caption_bad_group_boundary(cur, nxt) and cand_len <= max_chars + 9 and dur <= max_duration + 0.8:
            return False
        return True
    if dur > max_duration:
        if _caption_bad_group_boundary(cur, nxt) and cand_len <= max_chars + 7 and dur <= max_duration + 0.8:
            return False
        return True
    strength = _caption_boundary_strength(cur_text)
    if strength >= 100 and cur_len >= 3:
        return True
    if strength >= 80 and cur_len >= 8 and cur_dur >= min_duration:
        return True
    if strength >= 60 and cur_len >= 12 and cur_dur >= min_duration:
        return True
    return False


def _timeline_speech_words(sequence: dict[str, Any], analysis_by_asset: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Words in the already-edited timeline, mapped from source seconds to timeline seconds."""
    out: list[dict[str, Any]] = []
    for cl in _caption_sync_source_clips(sequence):
        aid = str(cl.get("asset_id") or "")
        analysis = analysis_by_asset.get(aid)
        if not analysis:
            continue
        ts = float(cl.get("timeline_start") or 0)
        te = float(cl.get("timeline_end") or ts)
        src0 = float(cl.get("source_start") or 0)
        src1 = float(cl.get("source_end") or src0 + max(0.0, te - ts))
        for seg in analysis.get("segments") or []:
            for w in seg.get("words") or []:
                ws = float(w.get("start") or 0)
                we = float(w.get("end") or ws)
                if we <= src0 or ws >= src1:
                    continue
                text = str(w.get("word") or w.get("text") or "").strip()
                if not text:
                    continue
                t0 = ts + (max(ws, src0) - src0)
                t1 = ts + (min(we, src1) - src0)
                if t1 <= t0:
                    t1 = t0 + 0.05
                out.append({"text": text, "start": round(t0, 3), "end": round(t1, 3)})
    out.sort(key=lambda x: x["start"])
    monotonic: list[dict[str, Any]] = []
    last_end = -1.0
    for word in out:
        start = float(word["start"])
        end = float(word["end"])
        if end <= last_end + 0.02:
            continue
        if start < last_end:
            start = last_end
        end = max(end, start + 0.05)
        monotonic.append({**word, "start": round(start, 3), "end": round(end, 3)})
        last_end = end
    return monotonic


def _group_caption_words(
    words: list[dict[str, Any]],
    *,
    glossary: list[tuple[str, str]] | None = None,
    max_chars: int = 22,
    max_duration: float = 2.75,
    min_duration: float = 0.72,
) -> list[list[dict[str, Any]]]:
    groups: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for w in words:
        if not cur:
            cur = [w]
            continue
        if _caption_should_break(
            cur,
            w,
            glossary=glossary,
            max_chars=max_chars,
            max_duration=max_duration,
            min_duration=min_duration,
        ):
            groups.append(cur)
            cur = [w]
        else:
            cur = cur + [w]
    if cur:
        groups.append(cur)
    # Avoid unreadably short flashes by merging tiny captions when possible.
    merged: list[list[dict[str, Any]]] = []
    for g in groups:
        if merged:
            prev = merged[-1]
            joined = prev + g
            dur = float(joined[-1]["end"]) - float(joined[0]["start"])
            joined_len = _caption_text_len(_caption_join_words(joined, glossary))
            if (
                float(g[-1]["end"]) - float(g[0]["start"]) < min_duration
                and joined_len <= max_chars + 2
                and dur <= max_duration + 0.25
                and _caption_boundary_strength(_caption_join_words(prev, glossary)) < 80
            ):
                merged[-1] = joined
                continue
        merged.append(g)
    balanced: list[list[dict[str, Any]]] = []
    i = 0
    while i < len(merged):
        g = merged[i]
        text_len = _caption_text_len(_caption_join_words(g, glossary))
        if text_len < 5 and i + 1 < len(merged):
            joined = g + merged[i + 1]
            dur = float(joined[-1]["end"]) - float(joined[0]["start"])
            if _caption_text_len(_caption_join_words(joined, glossary)) <= max_chars + 6 and dur <= max_duration + 0.7:
                balanced.append(joined)
                i += 2
                continue
        if text_len < 5 and balanced:
            joined = balanced[-1] + g
            dur = float(joined[-1]["end"]) - float(joined[0]["start"])
            if _caption_text_len(_caption_join_words(joined, glossary)) <= max_chars + 6 and dur <= max_duration + 0.7:
                balanced[-1] = joined
                i += 1
                continue
        balanced.append(g)
        i += 1
    return balanced


_REMOVAL_MAX_SPAN = 30.0  # 安全弁: 1箇所の削除は最長30秒（内容ごと消す事故防止）


def _norm_quote(t: str) -> str:
    drop = set(" 　\t\n、。･・「」()（）!?！？.,")
    return "".join(ch for ch in str(t or "") if ch not in drop)


def _align_quote_to_span(quote: str, words: list[dict[str, Any]]) -> tuple[float, float] | None:
    """verbatim 引用を単語タイムスタンプ列に照合し、源動画の秒区間を返す。
    正規化した文字列同士の difflib 比で最良一致の連続単語範囲を探す
    （しきい値 0.75、見つからなければ None＝その検出は不採用）。"""
    import difflib

    q = _norm_quote(quote)
    if not q or not words:
        return None
    toks = [_norm_quote(str(w.get("word") or w.get("text") or "")) for w in words]
    best_r, best_ij = 0.0, None
    n = len(words)
    for i in range(n):
        acc = ""
        for j in range(i, n):
            acc += toks[j]
            if len(acc) < len(q) * 0.6:
                continue
            if len(acc) > len(q) * 1.6 + 4:
                break
            r = difflib.SequenceMatcher(None, q, acc).ratio()
            if r > best_r:
                best_r, best_ij = r, (i, j)
            if best_r > 0.98:
                break
        if best_r > 0.98:
            break
    if best_ij is None or best_r < 0.75:
        return None
    i, j = best_ij
    try:
        return float(words[i]["start"]), float(words[j]["end"])
    except Exception:
        return None


def _detect_removals_with_llm(
    transcripts: dict[str, Any],
    *,
    brief: str | None = None,
    room_id: str | None = None,
    job_id: str | None = None,
) -> list[dict[str, Any]] | None:
    """言い直し・フィラー・言いかけ断片の削除区間を「専任」のワンショット LLM に
    全文を読ませて検出する。返り値は decisions.cuts と同じ
    {asset_id, start, end}（源動画の秒）のリスト。失敗時 None。

    計画 LLM（構成判断）と同時にやらせると検出が漏れる（動画7で言い直しが
    残存した実測）ため、チェックリスト1本に絞ったパスに分離した。検出は
    quote（一字一句引用）+ segment 指定で受け、単語タイムスタンプへの照合は
    こちらで行う（LLM は言葉の判断だけ、数字は機械の分担）。"""
    try:
        from app.agent.cli_runner import run_oneshot_cli
    except Exception:
        return None
    label = _room_project_label(room_id) if room_id else None
    out: list[dict[str, Any]] = []
    for aid, t in (transcripts or {}).items():
        segs = [s for s in ((t or {}).get("segments") or []) if s.get("words")]
        if not segs:
            continue
        lines = [
            f"{s['id']} [{float(s.get('start') or 0):.2f}-{float(s.get('end') or 0):.2f}] {s.get('text') or ''}"
            for s in segs
        ]
        ctx = f"動画の文脈: {label}\n" if label else ""
        brief_line = f"編集の指示: {brief.strip()}\n" if brief and brief.strip() else ""
        prompt = (
            "あなたは動画編集者です。以下は動画の音声認識全文（セグメント番号・秒付き）です。\n"
            + ctx
            + brief_line
            + "この中から削除すべき「不要部分」だけを漏れなく列挙してください。不要部分とは:\n"
            "1. 言い直し・撮り直し: 同じ内容を言い直している場合の、先に言った方（噛んだ・未完成の方）。残すのは後のテイク\n"
            "2. フィラー: 「えー」「あー」「あの」「まあ」「なんか」等、意味を持たない発話（文意に効いている場合は残す）\n"
            "3. 言いかけて中断した断片\n"
            "ルール:\n"
            "- 意味のある内容は絶対に削除しない。迷ったら列挙しない（精度優先）\n"
            "- quote は認識テキストから一字一句そのままコピーする（言い換え・要約禁止）\n"
            "- segment はその発話が始まるセグメント番号\n"
            "出力は JSON 配列のみ（説明文・コードフェンス不要）。無ければ []:\n"
            '[{"quote": "えーっとですね", "segment": "a1_s03", "reason": "フィラー"}]\n\n'
            "音声認識全文:\n" + "\n".join(lines)
        )
        model = os.environ.get("DAN_CUT_DETECT_MODEL", "sonnet")
        raw = run_oneshot_cli(prompt, model=model, timeout=600)
        if not raw:
            raw = run_oneshot_cli(prompt, model=model, timeout=600)
        if not raw:
            continue
        txt = raw.strip()
        if txt.startswith("```"):
            txt = txt.strip("`")
            if txt.lower().startswith("json"):
                txt = txt[4:]
        a, b = txt.find("["), txt.rfind("]")
        if a < 0 or b < a:
            continue
        try:
            data = json.loads(txt[a : b + 1])
        except Exception:
            continue
        if not isinstance(data, list):
            continue
        seg_index = {str(s["id"]): k for k, s in enumerate(segs)}
        spans: list[tuple[float, float]] = []
        for it in data:
            if not isinstance(it, dict):
                continue
            quote = str(it.get("quote") or "")
            k = seg_index.get(str(it.get("segment") or ""))
            if k is None or not quote.strip():
                continue
            window_words: list[dict[str, Any]] = []
            for s in segs[max(0, k - 1) : k + 2]:
                window_words.extend(s.get("words") or [])
            span = _align_quote_to_span(quote, window_words)
            if not span:
                continue
            t0, t1 = span
            if not (0.0 <= t1 - t0 <= _REMOVAL_MAX_SPAN):
                continue
            spans.append((t0, t1))
        if not spans:
            continue
        # 過検出ガード: 発話全体の4割超を消す提案は不採用（精度優先）
        total_speech = sum(
            max(0.0, float(s.get("end") or 0) - float(s.get("start") or 0)) for s in segs
        )
        removed = sum(t1 - t0 for t0, t1 in spans)
        if total_speech > 0 and removed > total_speech * 0.4:
            logger.warning(
                "removal detect: over-detection (%.1fs of %.1fs speech) — skipped for %s",
                removed, total_speech, aid,
            )
            continue
        spans.sort()
        merged: list[list[float]] = []
        for t0, t1 in spans:
            if merged and t0 <= merged[-1][1] + 0.05:
                merged[-1][1] = max(merged[-1][1], t1)
            else:
                merged.append([t0, t1])
        out.extend(
            {"asset_id": aid, "start": round(a2, 3), "end": round(b2, 3), "source": "auto_detect"}
            for a2, b2 in merged
        )
    return out or None


def _design_captions_with_llm(
    words: list[dict[str, Any]],
    *,
    brief: str | None = None,
    context_terms: list[str] | None = None,
    room_id: str | None = None,
    job_id: str | None = None,
) -> list[dict[str, Any]] | None:
    """テロップの「区切り」と「誤認識修正」をダン（定額CLIワンショット）に設計させる。

    機械的な単語グルーピング（_group_caption_words）は語中改行や ASR 誤字を
    直せない。チャットでダンにテロップを頼んだときと同じく、単語タイム
    スタンプを渡して LLM に自然な句境界と表記修正を判断させる。

    words: [{text, start, end}]（タイムライン秒・順序どおり）
    返り値: [{"text": 表示テキスト, "start": 語index, "end": 語index}] / 失敗時 None
    （失敗時は呼び出し元が従来の機械的グルーピングにフォールバックする）
    """
    if not words:
        return None
    # 部屋のプロジェクト名は固有名詞修正の最重要ヒント（例: 吉川特装HP制作 →
    # ASRが「キッカートク層」と書いた社名を直せる）
    label = _room_project_label(room_id) if room_id else None
    if label:
        context_terms = [label, *(context_terms or [])]
    # 素の Claude に全文を一回で読ませるのが最高品質（バッチ境界は不自然な
    # 区切りを強制する）。長尺だけ意味段落で分割する。
    if len(words) > 1500:
        return _design_captions_paragraph_batched(
            words, brief=brief, context_terms=context_terms, room_id=room_id, job_id=job_id
        )
    return _design_captions_oneshot(
        words, brief=brief, context_terms=context_terms, room_id=room_id, job_id=job_id
    )


def _design_captions_oneshot(
    words: list[dict[str, Any]],
    *,
    brief: str | None = None,
    context_terms: list[str] | None = None,
    room_id: str | None = None,
    job_id: str | None = None,
) -> list[dict[str, Any]] | None:
    """全文ワンショット設計。モデルには走り書きテキストを渡し、テロップ列
    （text のみ）を自由に書かせる。語 index への割り付けはこちらで行う
    （_align_captions_to_words）ので、モデルは index 管理から解放され、
    チャットで頼んだときと同じ「素の Claude」の区切り品質が出る。"""
    try:
        from app.agent.cli_runner import run_oneshot_cli
    except Exception:
        return None
    text_stream = "".join(str(w.get("text") or "") for w in words)
    terms = [t for t in dict.fromkeys((context_terms or [])) if t]
    ctx = (
        "この動画に出る正しい固有名詞・用語（音が近い誤認識はこの表記へ直す）: "
        + " / ".join(terms[:40])
        + "\n"
    ) if terms else ""
    brief_line = f"編集の指示: {brief.strip()}\n" if brief and brief.strip() else ""
    prompt = (
        "あなたは日本語動画のテロップ（字幕）設計者です。以下は動画の音声認識テキスト"
        "（句読点なしの走り書き）です。これを画面に出すテロップの列に区切ってください。\n"
        f"{brief_line}{ctx}"
        "ルール:\n"
        "- 1テロップ= だいたい8〜22文字。文・句の自然な切れ目で区切る（意味のまとまり優先）\n"
        "- 16文字を超えるテロップは text 内の自然な位置（文節の切れ目）に改行 \\n を1つ入れる\n"
        "- テロップの先頭が助詞や複合表現の後半（〜が/〜を/〜について 等）になる区切りは禁止\n"
        "- 表記の修正は次の2種類だけ: ①上記の固有名詞リストと読みが近い誤認識をリストの表記に直す"
        "（カタカナ化・別漢字化された社名・用語、読みの揺れ・濁音違いも一致とみなす） "
        "②明らかな同音異義の誤変換。それ以外は元の表記をそのまま使う（勝手に言い換えない）\n"
        "- 話者の言い回しは変えない。要約・創作をしない。内容は最初から最後まで順番どおり全てカバーする\n"
        "- 「えー」「あの」などの意味のないフィラーだけは省いてよい\n"
        "出力は JSON 配列のみ（説明文・コードフェンス不要）:\n"
        '[{"text": "テロップ1"}, {"text": "テロップ2"}, ...]\n\n'
        "音声認識テキスト:\n" + text_stream
    )
    # haiku は実測で品質不足（誤変換をさらに崩す・句の途中切り）。sonnet を既定に。
    model = os.environ.get("DAN_CAPTION_DESIGN_MODEL", "sonnet")
    raw = run_oneshot_cli(prompt, model=model, timeout=600)
    if not raw:
        # CLI 起動やキュー待ちの揺らぎがあるので1回だけ再試行
        raw = run_oneshot_cli(prompt, model=model, timeout=600)
    if not raw:
        return None
    txt = raw.strip()
    if txt.startswith("```"):
        txt = txt.strip("`")
        if txt.lower().startswith("json"):
            txt = txt[4:]
    a, b = txt.find("["), txt.rfind("]")
    if a < 0 or b <= a:
        return None
    try:
        data = json.loads(txt[a : b + 1])
    except Exception:
        return None
    if not isinstance(data, list) or not data:
        return None
    texts = [str(it.get("text") or "").strip() for it in data if isinstance(it, dict)]
    texts = [t for t in texts if t]
    if not texts:
        return None
    out = _align_captions_to_words(texts, words)
    if not out:
        logger.warning("caption design: alignment failed (%d texts, %d words)", len(texts), len(words))
        return None
    if os.environ.get("DAN_CAPTION_POLISH") == "1":
        out = _caption_design_polish(out)
    else:
        # 既定は書き換えない（素の設計を尊重）。気付けるようにログだけ残す
        bad = sum(
            1 for ch in out
            if any(ch["text"].replace("\n", "").startswith(h) for h in _CAPTION_BAD_HEADS)
            and not ch["text"].replace("\n", "").startswith(("はい", "とにかく", "でも", "ということで"))
        )
        if bad:
            logger.info("caption design: %d/%d chunks start with a particle (kept as-is)", bad, len(out))
    logger.info("caption design: %d chunks from %d words (room=%s)", len(out), len(words), room_id)
    return out


def _align_captions_to_words(
    texts: list[str], words: list[dict[str, Any]]
) -> list[dict[str, Any]] | None:
    """モデルが自由に書いたテロップ列を、順序を保ったまま単語ストリームへ
    貪欲にファジー割り付けする。モデルの誤字修正・フィラー省略があっても
    正規化文字列の類似度ピークで語範囲が決まる。低信頼が2割を超えたら None
    （呼び出し元が機械的グルーピングへフォールバック）。"""
    import difflib

    drop = set(" 　\t\n、。･・!?！？「」『』（）()・…‥,.")

    def norm(s: str) -> str:
        return "".join(ch for ch in str(s or "") if ch not in drop)

    wn = [norm(str(w.get("text") or "")) for w in words]
    out: list[dict[str, Any]] = []
    pos = 0
    poor = 0
    for text in texts:
        target = norm(text)
        if not target:
            continue
        if pos >= len(words):
            break
        acc = ""
        best_r, best_j = -1.0, None
        limit = len(target) * 1.8 + 8
        j = pos
        while j < len(words):
            acc += wn[j]
            r = difflib.SequenceMatcher(None, acc, target).ratio()
            if r > best_r:
                best_r, best_j = r, j
            if len(acc) > limit:
                break
            j += 1
        if best_j is None:
            return None
        if best_r < 0.55:
            poor += 1
        out.append({"text": text, "start": pos, "end": best_j})
        pos = best_j + 1
    if not out:
        return None
    if poor > max(1, int(len(out) * 0.2)):
        logger.warning("caption alignment: %d/%d low-confidence chunks", poor, len(out))
        return None
    # 末尾の取りこぼし（モデルが語尾フィラーを省いた等）は許容するが、
    # 大きく余るのはカバレッジ違反
    if pos < int(len(words) * 0.85):
        logger.warning("caption alignment: coverage %d/%d words", pos, len(words))
        return None
    return out


def _design_captions_paragraph_batched(
    words: list[dict[str, Any]],
    *,
    brief: str | None = None,
    context_terms: list[str] | None = None,
    room_id: str | None = None,
    job_id: str | None = None,
) -> list[dict[str, Any]] | None:
    """1500語超の長尺のみ: まずモデルに意味段落の境界（語index）だけを出させ、
    段落ごとにワンショット設計する。無音位置ではなく意味の切れ目で割るので、
    バッチ境界の不自然な区切りは発生しない。"""
    try:
        from app.agent.cli_runner import run_oneshot_cli
    except Exception:
        return None
    marked: list[str] = []
    for i, w in enumerate(words):
        if i and i % 25 == 0:
            marked.append(f"⟨{i}⟩")
        marked.append(str(w.get("text") or ""))
    prompt = (
        "以下は動画の音声認識テキストで、25語ごとに ⟨index⟩ マーカーが入っています。"
        "話題・段落の切れ目に最も近いマーカー index を昇順の JSON 配列で返してください"
        "（説明不要・配列のみ）。段落は 300〜600 語程度を目安に。\n\n" + "".join(marked)
    )
    model = os.environ.get("DAN_CAPTION_DESIGN_MODEL", "sonnet")
    raw = run_oneshot_cli(prompt, model=model, timeout=240)
    if not raw:
        return None
    a, b = raw.find("["), raw.rfind("]")
    if a < 0 or b <= a:
        return None
    try:
        splits = [int(x) for x in json.loads(raw[a : b + 1])]
    except Exception:
        return None
    splits = sorted({s for s in splits if 0 < s < len(words)})
    bounds = [0, *splits, len(words)]
    paras = [(bounds[k], bounds[k + 1]) for k in range(len(bounds) - 1) if bounds[k + 1] > bounds[k]]
    from concurrent.futures import ThreadPoolExecutor

    def _one(pair: tuple[int, int]):
        s, e = pair
        part = _design_captions_oneshot(
            words[s:e], brief=brief, context_terms=context_terms, room_id=room_id, job_id=job_id
        )
        return s, part

    out_all: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=2) as ex:
        for off, part in ex.map(_one, paras):
            if not part:
                return None
            for ch in part:
                out_all.append({"text": ch["text"], "start": ch["start"] + off, "end": ch["end"] + off})
    return out_all


_CAPTION_BAD_HEADS = (
    "が", "を", "に", "は", "で", "と", "も", "や", "の",
    "とか", "ついて", "という", "ような", "際に", "ということ",
)


def _caption_design_polish(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """LLM設計の決定論的な仕上げ: 助詞・複合表現の後半で始まるチャンクは
    前のチャンクへ併合する（LLMが数%の割合で残す不自然な区切りの後始末）。"""
    polished: list[dict[str, Any]] = []
    for ch in chunks:
        head = ch["text"].replace("\n", "")
        bad = any(
            head.startswith(h) and not head.startswith(("はい", "とにかく", "でも", "ということで"))
            for h in _CAPTION_BAD_HEADS
        )
        if bad and polished:
            prev = polished[-1]
            joined = prev["text"].replace("\n", "") + head
            if len(joined) <= 24 and ch["start"] == prev["end"] + 1:
                mid = len(prev["text"].replace("\n", ""))
                # 併合後が16文字超なら旧チャンク境界を改行位置として使う
                text = joined if len(joined) <= 16 else f"{joined[:mid]}\n{joined[mid:]}"
                polished[-1] = {"text": text, "start": prev["start"], "end": ch["end"]}
                continue
        polished.append(dict(ch))
    return polished


def _room_project_label(room_id: str) -> str | None:
    """この部屋のプロジェクト名（テロップの固有名詞修正ヒント）。失敗は None。"""
    try:
        from app.services.project_service import ProjectService
        rows = (
            ProjectService()
            .supabase.table("projects")
            .select("title")
            .eq("room_id", room_id)
            .limit(1)
            .execute()
            .data
        )
        if rows:
            t = str(rows[0].get("title") or "").strip()
            return t or None
    except Exception:
        pass
    return None


def _caption_clips_from_design(
    design: list[dict[str, Any]],
    words: list[dict[str, Any]],
    *,
    style: dict[str, Any] | None = None,
    make_id=None,
) -> list[dict[str, Any]]:
    """LLM設計のチャンクをテロップクリップにする。表示タイミングの流儀
    （わずかな先行表示・次のテロップ直前まで・最短0.72s・単調増加）は
    機械的グルーピング版と同じ。"""
    captions: list[dict[str, Any]] = []
    last_end = 0.0
    for i, ch in enumerate(design):
        seg = words[ch["start"] : ch["end"] + 1]
        if not seg:
            continue
        next_start = None
        if i + 1 < len(design):
            nxt = words[design[i + 1]["start"] : design[i + 1]["start"] + 1]
            next_start = float(nxt[0]["start"]) if nxt else None
        lead, tail = 0.04, 0.12
        start = max(float(seg[0]["start"]) - lead, last_end)
        end = max(float(seg[-1]["end"]) + tail, start + 0.72)
        if next_start is not None:
            end = min(end, max(start + 0.55, next_start - 0.02))
        cid = make_id() if make_id else f"clip_cap_{i + 1:04d}"
        # LLM が改行位置まで指定した場合はそのまま使う（機械折返しは語中で割れる）
        text = ch["text"]
        display = text if "\n" in text else _caption_display_text(text, max_line_chars=16)
        clip: dict[str, Any] = {
            "id": cid,
            "track": "caption",
            "text": display,
            "timeline_start": round(start, 3),
            "timeline_end": round(end, 3),
            "words": seg,
        }
        if style is not None:
            clip["style"] = style
        captions.append(clip)
        last_end = end
    return captions


def _generate_caption_sequence_from_words(
    sequence: dict[str, Any],
    words: list[dict[str, Any]],
    room_id: str | None = None,
    *,
    brief: str | None = None,
    job_id: str | None = None,
) -> tuple[dict[str, Any], int]:
    glossary = _caption_glossary(room_id)
    # まずダンにテロップ設計させる（チャット品質）。失敗時のみ機械的区切り。
    context_terms = [t for pair in glossary for t in pair]
    if room_id:
        context_terms += [str(a.get("filename") or "") for a in _read_assets(room_id)]
    if room_id and job_id:
        _append_job_event(room_id, job_id, {"type": "status", "text": "テロップをダンが設計しています…"})
    design = _design_captions_with_llm(
        words, brief=brief, context_terms=context_terms, room_id=room_id, job_id=job_id
    )
    if design:
        captions = _caption_clips_from_design(design, words, style=_caption_default_style())
        tracks_d = []
        has_cap = False
        for track in sequence.get("tracks") or []:
            if track.get("type") == "caption":
                tracks_d.append({**track, "clips": captions, "hidden": False})
                has_cap = True
            else:
                tracks_d.append(track)
        if not has_cap:
            tracks_d.append({"id": "caption_1", "type": "caption", "label": "Captions", "clips": captions})
        return {**sequence, "tracks": tracks_d}, len(captions)
    if room_id and job_id:
        _append_job_event(room_id, job_id, {"type": "status", "text": "テロップ設計をスキップ（自動区切りで生成）"})
    groups = _group_caption_words(words, glossary=glossary)
    style = _caption_default_style()
    captions: list[dict[str, Any]] = []
    last_end = 0.0
    cap_index = 1
    for i, group in enumerate(groups, start=1):
        if not group:
            continue
        raw_text = _caption_join_words(group, glossary)
        if not raw_text:
            continue
        next_start = float(groups[i][0]["start"]) if i < len(groups) and groups[i] else None
        lead = 0.04
        tail = 0.12
        group_start = max(float(group[0]["start"]) - lead, last_end)
        end_target = max(float(group[-1]["end"]) + tail, group_start + 0.72)
        if next_start is not None:
            end_target = min(end_target, max(group_start + 0.55, next_start - 0.02))
        chunks = _caption_text_chunks(raw_text, max_chars=22)
        total_len = max(1, sum(_caption_text_len(chunk) for chunk in chunks))
        cursor = group_start
        elapsed_chars = 0
        for j, chunk in enumerate(chunks):
            chunk_len = max(1, _caption_text_len(chunk))
            elapsed_chars += chunk_len
            if j == len(chunks) - 1:
                chunk_end = end_target
            else:
                chunk_end = group_start + (end_target - group_start) * (elapsed_chars / total_len)
                chunk_end = max(chunk_end, cursor + 0.55)
            start = round(cursor, 3)
            end = round(max(chunk_end, cursor + 0.55), 3)
            captions.append({
                "id": f"clip_cap_{cap_index:04d}",
                "track": "caption",
                "text": _caption_display_text(chunk, max_line_chars=16),
                "timeline_start": start,
                "timeline_end": end,
                "style": style,
                "words": group if len(chunks) == 1 else [],
            })
            cap_index += 1
            cursor = end
            last_end = end
    balanced_captions: list[dict[str, Any]] = []
    i = 0
    while i < len(captions):
        cap = dict(captions[i])
        text = str(cap.get("text") or "").replace("\n", "")
        if _caption_text_len(text) < 5:
            if balanced_captions:
                prev = dict(balanced_captions[-1])
                joined = str(prev.get("text") or "").replace("\n", "") + text
                if _caption_text_len(joined) <= 22:
                    prev["text"] = _caption_display_text(joined, max_line_chars=16)
                    prev["timeline_end"] = cap.get("timeline_end")
                    balanced_captions[-1] = prev
                    i += 1
                    continue
            if i + 1 < len(captions):
                nxt = dict(captions[i + 1])
                joined = text + str(nxt.get("text") or "").replace("\n", "")
                if _caption_text_len(joined) <= 22:
                    nxt["text"] = _caption_display_text(joined, max_line_chars=16)
                    nxt["timeline_start"] = cap.get("timeline_start")
                    balanced_captions.append(nxt)
                    i += 2
                    continue
        balanced_captions.append(cap)
        i += 1
    captions = balanced_captions
    tracks = []
    has_caption_track = False
    for track in sequence.get("tracks") or []:
        if track.get("type") == "caption":
            tracks.append({**track, "clips": captions, "hidden": False})
            has_caption_track = True
        else:
            tracks.append(track)
    if not has_caption_track:
        tracks.append({"id": "caption_1", "type": "caption", "label": "Captions", "clips": captions})
    seq2 = {**sequence, "tracks": tracks}
    return seq2, len(captions)


def _generate_caption_sequence(
    sequence: dict[str, Any],
    analysis_by_asset: dict[str, dict[str, Any]],
    room_id: str | None = None,
    *,
    brief: str | None = None,
    job_id: str | None = None,
) -> tuple[dict[str, Any], int]:
    return _generate_caption_sequence_from_words(
        sequence, _timeline_speech_words(sequence, analysis_by_asset), room_id, brief=brief, job_id=job_id
    )


def _timeline_dialogue_wav(room_id: str, sequence: dict[str, Any], work_dir: Path) -> Path | None:
    """Render the EDITED dialogue timeline to one mono wav. This lets Whisper transcribe the
    final cut only (not all raw source footage) and returns timestamps in timeline seconds."""
    clips = _caption_sync_source_clips(sequence)
    if not clips:
        return None
    assets = _assets_by_id(room_id)
    work_dir.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    cursor = 0.0
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for idx, clip in enumerate(clips):
        ts = float(clip.get("timeline_start") or 0)
        te = float(clip.get("timeline_end") or ts)
        if te <= ts:
            continue
        if ts > cursor + 0.02:
            silence = work_dir / f"cap_silence_{idx:04d}.wav"
            subprocess.run([
                _ffmpeg(), "-y", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
                "-t", f"{ts - cursor:.3f}", "-c:a", "pcm_s16le", str(silence),
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, creationflags=cflags)
            if silence.exists() and silence.stat().st_size > 0:
                parts.append(silence)
        asset = assets.get(str(clip.get("asset_id") or ""))
        if not asset:
            cursor = max(cursor, te)
            continue
        src = asset.get("proxy_path") or asset.get("local_path")
        if not src or not Path(src).exists():
            cursor = max(cursor, te)
            continue
        dur = max(0.05, te - ts)
        part = work_dir / f"cap_part_{idx:04d}.wav"
        subprocess.run([
            _ffmpeg(), "-y", "-ss", f"{float(clip.get('source_start') or 0):.3f}",
            "-t", f"{dur:.3f}", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "pcm_s16le", str(part),
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, creationflags=cflags)
        if part.exists() and part.stat().st_size > 0:
            parts.append(part)
        cursor = max(cursor, te)
    if not parts:
        return None
    list_path = work_dir / "caption_audio_list.txt"
    list_path.write_text("\n".join(f"file '{p.as_posix()}'" for p in parts), encoding="utf-8")
    out = work_dir / "caption_dialogue_timeline.wav"
    subprocess.run([
        _ffmpeg(), "-y", "-f", "concat", "-safe", "0", "-i", str(list_path),
        "-c:a", "pcm_s16le", str(out),
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, creationflags=cflags)
    return out if out.exists() and out.stat().st_size > 0 else None


def _timeline_caption_words(room_id: str, job_id: str, sequence: dict[str, Any]) -> list[dict[str, Any]]:
    work_dir = _room_dir(room_id) / "jobs" / job_id / "caption-gen"
    wav = _timeline_dialogue_wav(room_id, sequence, work_dir)
    if not wav:
        return []
    model = _caption_whisper_model()
    script = PROJECT_ROOT / "scripts" / "dan_audio_check.py"
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result = subprocess.run([
        sys.executable, str(script), str(wav), "--words", "--json-only", "--model", model,
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800, check=False, creationflags=cflags,
       env=_caption_transcribe_env(room_id))
    out_json = wav.with_name(wav.stem + "_audiocheck.json")
    if result.returncode != 0 or not out_json.exists():
        return []
    data = json.loads(out_json.read_text(encoding="utf-8"))
    words: list[dict[str, Any]] = []
    for segment_index, seg in enumerate(data.get("segments") or []):
        for w in seg.get("words") or []:
            text = str(w.get("word") or w.get("text") or "").strip()
            if not text:
                continue
            start = round(float(w.get("start") or 0), 3)
            end = round(max(float(w.get("end") or start), start + 0.05), 3)
            words.append({"text": text, "start": start, "end": end, "segment_index": segment_index})
    return words


def _build_caption_generation(room_id: str, job_id: str, instruction: dict[str, Any]) -> dict[str, Any] | None:
    timeline = instruction.get("timeline") if isinstance(instruction.get("timeline"), dict) else {}
    sequence = timeline.get("sequence") if isinstance(timeline.get("sequence"), dict) else None
    if not isinstance(sequence, dict):
        return None
    cap_brief = str(timeline.get("brief") or instruction.get("brief") or instruction.get("revision_text") or "")
    words = _timeline_caption_words(room_id, job_id, sequence)
    if words:
        seq2, count = _generate_caption_sequence_from_words(
            sequence, words, room_id, brief=cap_brief, job_id=job_id
        )
    else:
        asset_ids = [str(c.get("asset_id")) for c in _caption_sync_source_clips(sequence) if c.get("asset_id")]
        analysis = _ensure_audio_analysis(room_id, asset_ids)
        seq2, count = _generate_caption_sequence(sequence, analysis, room_id, brief=cap_brief, job_id=job_id)
    _append_job_event(room_id, job_id, {
        "type": "status",
        "text": f"カット済み音声からテロップを生成しました（{count}件）。",
    })
    return seq2


class CaptionSyncRequest(BaseModel):
    room_id: str
    caption_ids: list[str] | None = None  # None / empty = all captions


@router.post("/contents/{content_id}/caption-sync")
async def caption_sync(
    content_id: str,
    payload: CaptionSyncRequest,
    current_user: TokenData = Depends(get_current_user),
):
    """Attach per-word timings (from the speech under each caption) so karaoke / typewriter sync
    to the actual voice. Uses cached Whisper analysis when available (instant), else runs it."""
    contents = _read_contents(payload.room_id)
    content = next((c for c in contents if c.get("id") == content_id), None)
    if not content:
        raise HTTPException(status_code=404, detail="Content not found")
    timeline = dict(content.get("timeline") or {})
    sequence = timeline.get("sequence")
    if not isinstance(sequence, dict):
        raise HTTPException(status_code=400, detail="シーケンスがありません")
    caps = _sequence_caption_clips(sequence)
    want = set(payload.caption_ids or [])
    targets = [c for c in caps if not want or str(c.get("id")) in want]
    if not targets:
        raise HTTPException(status_code=400, detail="対象のテロップがありません")
    asset_ids = [str(c.get("asset_id")) for c in _caption_sync_source_clips(sequence) if c.get("asset_id")]
    analysis = await asyncio.to_thread(_ensure_audio_analysis, payload.room_id, asset_ids)
    words_by_caption: dict[str, list[dict[str, Any]]] = {}
    for cap in targets:
        cid = str(cap.get("id"))
        words = _words_for_caption(sequence, cap, analysis)
        words_by_caption[cid] = words
    return {"words_by_caption": words_by_caption, "synced": sum(1 for v in words_by_caption.values() if v)}


class ScreenBlurRequest(BaseModel):
    room_id: str
    enabled: bool = True
    targets: list[str] = Field(default_factory=list)   # exact strings to hide
    patterns: list[str] = Field(default_factory=list)  # email / digits / key
    regex: str | None = None
    style: str = "mosaic"
    pad: float = 0.35
    fps: float = 4.0


class TrackBlurRequest(BaseModel):
    room_id: str
    x: float           # normalized 0-1 box the user drew
    y: float
    width: float
    height: float
    anchor: float = 0.0  # time (s) the box was drawn = the frame to read the target text from
    start: float = 0.0   # scan window start (0 = whole clip)
    end: float = 0.0     # scan window end (0 = to the end)
    fps: float = 4.0


def _content_source_video(room_id: str, content: dict[str, Any]) -> str | None:
    assets = _assets_by_id(room_id)
    for aid in content.get("asset_ids") or []:
        a = assets.get(str(aid))
        if a and a.get("kind") == "video":
            src = a.get("proxy_path") or a.get("local_path")
            if src and Path(src).exists():
                return str(src)
    return None


@router.post("/contents/{content_id}/screen-blur")
async def set_screen_blur(
    content_id: str, payload: ScreenBlurRequest, current_user: TokenData = Depends(get_current_user)
):
    """Save the screen-blur spec on the content; it is baked into the next export (post-pass)."""
    contents = _read_contents(payload.room_id)
    content = next((c for c in contents if c.get("id") == content_id), None)
    if not content:
        raise HTTPException(status_code=404, detail="Content not found")
    timeline = dict(content.get("timeline") or {})
    timeline["screen_blur"] = {
        "enabled": bool(payload.enabled), "targets": payload.targets, "patterns": payload.patterns,
        "regex": payload.regex, "style": payload.style, "pad": payload.pad, "fps": payload.fps,
    }
    _update_content(payload.room_id, content_id, {"timeline": timeline})
    return {"ok": True, "screen_blur": timeline["screen_blur"]}


@router.post("/contents/{content_id}/screen-blur/probe")
async def probe_screen_blur(
    content_id: str, payload: ScreenBlurRequest, current_user: TokenData = Depends(get_current_user)
):
    """Detect-only: report which on-screen texts WOULD be blurred (+ a sample of all detected text)
    so the editor can show the user what will be hidden before exporting."""
    contents = _read_contents(payload.room_id)
    content = next((c for c in contents if c.get("id") == content_id), None)
    if not content:
        raise HTTPException(status_code=404, detail="Content not found")
    src = _content_source_video(payload.room_id, content)
    if not src:
        raise HTTPException(status_code=400, detail="解析できる動画素材がありません")
    script = PROJECT_ROOT / "scripts" / "screen_blur.py"
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # 8 frames keeps the interactive probe under the dev proxy's ~30s timeout (OCR ~2.8s/frame on
    # CPU). The probe is only a PREVIEW of what will be hidden; the export post-pass checks the
    # whole video (no timeout) and is authoritative.
    args = [sys.executable, str(script), str(src), "--probe", "--probe-frames", "8"]
    if payload.targets:
        args += ["--targets", ",".join(payload.targets)]
    if payload.patterns:
        args += ["--patterns", ",".join(payload.patterns)]
    if payload.regex:
        args += ["--regex", payload.regex]
    r = await asyncio.to_thread(
        subprocess.run, args, capture_output=True, text=True, timeout=300, creationflags=cflags
    )
    data: dict[str, Any] = {"matched": [], "sample_texts": [], "frames": 0}
    try:
        lines = [ln for ln in (r.stdout or "").strip().splitlines() if ln.strip().startswith("{")]
        if lines:
            data = json.loads(lines[-1])
    except Exception:  # noqa: BLE001
        pass
    return data


def _active_video_clip_at(sequence: dict[str, Any], anchor: float, box_cx: float, box_cy: float) -> dict[str, Any] | None:
    """The video clip the user is actually looking at: among clips active at the anchor timeline
    time, prefer an overlay/PiP whose output rect contains the box centre (higher layer wins),
    else the fullscreen base clip. Returns None if there's no usable sequence."""
    active = [c for c in _sequence_video_clips(sequence)
              if float(c.get("timeline_start") or 0) <= anchor < float(c.get("timeline_end") or 0)]
    if not active:
        return None
    def rect(c: dict[str, Any]) -> tuple[float, float, float, float]:
        p = c.get("position") if isinstance(c.get("position"), dict) else None
        if p:
            return float(p.get("x") or 0), float(p.get("y") or 0), float(p.get("width") or 1), float(p.get("height") or 1)
        return 0.0, 0.0, 1.0, 1.0
    overlays = sorted([c for c in active if _is_overlay_clip(c)], key=lambda c: -(c.get("layer") or 0))
    for c in overlays:
        rx, ry, rw, rh = rect(c)
        if rx <= box_cx <= rx + rw and ry <= box_cy <= ry + rh:
            return c
    base = [c for c in active if not _is_overlay_clip(c)]
    return base[0] if base else active[0]


@router.post("/contents/{content_id}/blur/track")
async def track_blur_region(
    content_id: str, payload: TrackBlurRequest, current_user: TokenData = Depends(get_current_user)
):
    """OCR-track the TEXT inside the drawn box, ACROSS the composition. Finds the clip shown at the
    playhead, uses THAT asset, maps playhead-time -> that clip's source-time, and maps the drawn box
    (output coords) -> source coords via the clip's cover-fit — so we read the right asset, the right
    frame, the right region even when clips have source offsets or a different aspect. Returns the
    output-normalized path keyed by TIMELINE time + the visible time range (which DEFINES the clip)."""
    contents = _read_contents(payload.room_id)
    content = next((c for c in contents if c.get("id") == content_id), None)
    if not content:
        raise HTTPException(status_code=404, detail="Content not found")
    timeline = content.get("timeline") if isinstance(content.get("timeline"), dict) else {}
    sequence = timeline.get("sequence") if isinstance(timeline, dict) else None
    _fmt = str((sequence or {}).get("format") or timeline.get("format") or content.get("format") or "9:16")
    out_w, out_h = _output_size(_fmt)
    if isinstance(sequence, dict):
        # where each picture actually sits (the one form → its box), like the export
        from app.services.clip_placement import render_sequence
        sequence = render_sequence(sequence, _assets_by_id(payload.room_id), _fmt)

    box_cx = payload.x + payload.width / 2.0
    box_cy = payload.y + payload.height / 2.0
    clip = _active_video_clip_at(sequence, payload.anchor, box_cx, box_cy) if isinstance(sequence, dict) else None

    if clip:
        assets = _assets_by_id(payload.room_id)
        asset = assets.get(str(clip.get("asset_id") or ""))
        if not asset:
            raise HTTPException(status_code=400, detail="クリップの素材が見つかりません")
        try:
            src = str(_asset_source_path(asset))
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="解析できる動画素材がありません")
        tl_start = float(clip.get("timeline_start") or 0)
        tl_end = float(clip.get("timeline_end") or 0)
        src_start = float(clip.get("source_start") or 0)
        # The renderer trims a long source to the SLOT length at 1x speed (see _clip_source_range),
        # so source time maps 1:1 and the effective source range is just the timeline span.
        clip_src_end = src_start + max(0.05, tl_end - tl_start)
        src_anchor = src_start + max(0.0, payload.anchor - tl_start)
        t_offset = tl_start - src_start
        # Scan a BOUNDED window around the anchor (not the whole clip) so the interactive call stays
        # responsive — OCR costs ~1s PER FRAME (fixed model cost), so a full-clip scan timed out
        # (300s). Keep the frame count small; the user re-analyses elsewhere if the text spans more.
        scan_lead, scan_window = 1.0, 9.0
        src_scan_start = max(src_start, src_anchor - scan_lead)
        src_end = min(clip_src_end, src_anchor + scan_window)
        pos = clip.get("position") if isinstance(clip.get("position"), dict) else None
        clip_rect = (
            f"{float(pos.get('x') or 0)},{float(pos.get('y') or 0)},{float(pos.get('width') or 1)},{float(pos.get('height') or 1)}"
            if pos else "0,0,1,1"
        )
    else:
        # No sequence (single raw clip) — fall back to the first source, anchor as source time.
        src = _content_source_video(payload.room_id, content)
        if not src:
            raise HTTPException(status_code=400, detail="解析できる動画素材がありません")
        src_anchor, t_offset, clip_rect = payload.anchor, 0.0, "0,0,1,1"
        src_scan_start = max(0.0, payload.anchor - 1.5)
        src_end = (payload.anchor + 18.0) if payload.end <= 0 else min(payload.end, payload.anchor + 18.0)

    script = PROJECT_ROOT / "scripts" / "screen_blur.py"
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    scan_fps = min(max(0.5, payload.fps), 1.5)  # cap: OCR is ~1s/frame, so keep the sample count low
    args = [
        sys.executable, str(script), str(src), "--ocr-track",
        "--box", f"{payload.x},{payload.y},{payload.width},{payload.height}",
        "--anchor", str(src_anchor), "--start", str(src_scan_start), "--end", str(src_end),
        "--out-w", str(out_w), "--out-h", str(out_h), "--clip-rect", clip_rect,
        "--t-offset", str(t_offset), "--fps", str(scan_fps), "--ffmpeg", _ffmpeg(),
    ]
    try:
        r = await asyncio.to_thread(
            subprocess.run, args, capture_output=True, text=True, timeout=90, creationflags=cflags
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="解析がタイムアウトしました（範囲を狭めて再試行してください）")
    data: dict[str, Any] = {"found": False, "boxes": {}}
    try:
        lines = [ln for ln in (r.stdout or "").strip().splitlines() if ln.strip().startswith("{")]
        if lines:
            data = json.loads(lines[-1])
    except Exception:  # noqa: BLE001
        logger.warning("ocr-track parse failed: %s | %s", (r.stdout or "")[-200:], (r.stderr or "")[-200:])
    return data


@router.post("/jobs/{job_id}/cancel")
def cancel_production_job(job_id: str, room_id: str) -> dict[str, Any]:
    """Cancel a running agent job. The draft is discarded; the live timeline stays
    exactly as it was (agent edits are draft-only until commit)."""
    from app.services.timeline_agent import cancel_job
    from app.services.production_worker import cancel
    row=next((j for j in _read_jobs(room_id) if j['id']==job_id),{})
    if row.get('status') not in {'queued','running'}:
        return {'ok':True,'killed':False,'already_finished':True}
    from app.services.timeline_draft import ContentsLock
    # Commit and cancellation use the same lock: a stopped worker cannot publish
    # its draft even if process termination races with its last tool response.
    with ContentsLock(room_id):
        folder=_room_dir(room_id)/'jobs'/job_id
        folder.mkdir(parents=True,exist_ok=True)
        (folder/'cancel-requested').touch()
    killed = cancel(row) if row.get('execution')=='independent' else cancel_job(job_id)
    _update_job(room_id, job_id, {"status": "failed", "error": "canceled by user"})
    _append_job_event(room_id, job_id, {"type": "status", "text": "制作を停止しました。保存済みの編集は維持しています。"})
    return {"ok": True, "killed": killed}


def _repair_terminal_content_status(room_id: str, jobs: list[dict]) -> None:
    """A terminal job must not leave its document permanently edit-locked."""
    latest = {}
    active = set()
    for job in jobs:
        cid = job.get('content_id')
        if not cid:
            continue
        latest[cid] = job
        if job.get('status') in {'queued', 'running'}:
            active.add(cid)
    for content in _read_contents(room_id):
        cid = content.get('id')
        job = latest.get(cid, {})
        if content.get('status') == 'running' and cid not in active and job.get('status') in {'done', 'failed'}:
            _update_content(room_id, cid, {'status': 'ready' if job['status'] == 'done' else 'failed'})


def _recover_stale_running_jobs() -> None:
    """Sandbox restart safety: jobs left 'running' by a dead process would spin
    forever in the UI. Called only at application startup, never on import.
    Another live server/test worker may still own a job in this shared workspace.
    """
    try:
        for room_dir in ASSET_ROOT.iterdir():
            jp = room_dir / "jobs.json"
            if not jp.exists():
                continue
            from app.services.timeline_draft import ContentsLock
            restarts=[]
            with ContentsLock(room_dir.name):
                try:
                    jobs = json.loads(jp.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                changed = False
                for j in jobs:
                    if isinstance(j, dict) and j.get("status") in {"running", "queued"}:
                        if _job_owner_alive(j):
                            continue
                        from app.services.production_worker import saved_draft
                        draft_id=saved_draft(room_dir.name,j)
                        snapshot={}
                        if draft_id:
                            try:snapshot=json.loads((room_dir/'drafts'/(draft_id+'.json')).read_text(encoding='utf-8'))
                            except (OSError,ValueError):pass
                        if snapshot.get('committed_at'):
                            j.update(status='done',error=None,result={'committed':True,'draft_id':draft_id,'summary':'タイムラインへの保存は完了しています。'})
                        elif j.get('execution')=='independent' and j.get('user_id') and j.get('recovery_attempts',0)<2:
                            import psutil
                            # Claim recovery while holding the file lock. A second
                            # server starting concurrently must not launch it again.
                            j.update(status='queued',error=None,recovery_attempts=j.get('recovery_attempts',0)+1,
                                     worker_pid=os.getpid(),worker_started_at=psutil.Process().create_time())
                            if draft_id:j.setdefault('instruction', {})['resume_draft_id']=draft_id
                            restarts.append(j)
                        else:
                            j["status"] = "failed"
                            j["error"] = "server restarted while running"
                        changed = True
                if changed:
                    jp.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
            for j in restarts:
                from app.services.production_worker import launch
                try:launch(room_dir.name,j['id'],j['content_id'],j['instruction'],j['user_id'])
                except Exception as exc:_update_job(room_dir.name,j['id'],{'status':'failed','error':str(exc)})
            _repair_terminal_content_status(room_dir.name, _read_jobs(room_dir.name))
    except Exception:  # noqa: BLE001 — recovery must never block startup
        logger.warning("stale job recovery failed", exc_info=True)


def _job_owner_alive(job: dict) -> bool:
    import psutil
    try:
        if int(job.get('worker_pid') or 0) <= 0 or float(job.get('worker_started_at') or 0) <= 0:
            return False
        owner=psutil.Process(int(job.get('worker_pid') or 0))
        return abs(owner.create_time()-float(job.get('worker_started_at') or 0))<.01
    except (psutil.Error, ValueError, TypeError):
        return False


@router.post("/jobs", response_model=ProductionJob)
async def create_job(
    data: CreateJobRequest,
    background_tasks: BackgroundTasks,
    current_user: TokenData = Depends(get_current_user),
):
    contents = _read_contents(data.room_id)
    if not any(content.get("id") == data.content_id for content in contents):
        raise HTTPException(status_code=404, detail="Content not found")
    now = datetime.now(timezone.utc).isoformat()
    job = ProductionJob(
        id=str(uuid.uuid4()),
        room_id=data.room_id,
        content_id=data.content_id,
        instruction=data.instruction,
        created_at=now,
        updated_at=now,
    ).model_dump()
    import psutil
    job.update(worker_pid=os.getpid(),worker_started_at=psutil.Process().create_time())
    from app.services.timeline_draft import ContentsLock
    with ContentsLock(data.room_id):
        jobs = _read_jobs(data.room_id)
        jobs.append(job)
        _write_jobs(data.room_id, jobs)
    if data.instruction.get('editor_guarded'):
        from app.services.production_worker import launch
        try:
            owner=await asyncio.to_thread(launch,data.room_id,job['id'],data.content_id,data.instruction,current_user.user_id)
            job.update(owner,execution='independent')
        except Exception as exc:
            _update_job(data.room_id,job['id'],{'status':'failed','error':str(exc)})
            raise HTTPException(503,str(exc))
    else:
        background_tasks.add_task(_run_production_job, data.room_id, job["id"], data.content_id, data.instruction, current_user.user_id)
    return job


@router.get("/jobs", response_model=list[ProductionJob])
async def list_jobs(
    room_id: str = Query(...),
    content_id: str | None = Query(None),
    current_user: TokenData = Depends(get_current_user),
):
    jobs = _read_jobs(room_id)
    if content_id:
        jobs = [job for job in jobs if job.get("content_id") == content_id]
    return jobs


@router.get("/jobs/{job_id}/events")
async def list_job_events(
    job_id: str,
    room_id: str = Query(...),
    current_user: TokenData = Depends(get_current_user),
):
    # 起動直後はジョブ登録がまだディスクに見えないことがある（送信直後の
    # 最初のポーリングが404になりUIにエラーが残った）→「まだ無い=空」で200
    path = _job_events_path(room_id, job_id)
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines()[-200:]:
        try:
            value = json.loads(line)
            if isinstance(value, dict):
                events.append(value)
        except Exception:
            continue
    return events


# --- Desktop editor launch ----------------------------------------------------------
# The chat 制作 button used to fire a done:// protocol link, which makes the browser
# show an "open this app?" confirmation every click — the single biggest chunk of the
# perceived launch time, and a silent no-op when dismissed. This backend runs on the
# same machine as the editor, so it can spawn the app directly: no browser dialog,
# no protocol registration dependency, and a definite HTTP answer either way.


def _prepared_timeline(existing, requested, result, sequence):
    timeline = {**existing, **requested, **result, 'sequence': sequence}
    timeline['format'] = sequence.get('format') or timeline.get('format') or '16:9'
    return timeline


class LaunchEditorRequest(BaseModel):
    room_id: str


def _launch_editor_process(url: str) -> bool:
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    exe = Path(os.environ.get("DAN_NATIVE_EDITOR_EXE") or (home / ".done" / "bin" / "native_ui_editor.exe"))
    if not exe.exists():
        logger.warning("launch-editor: exe not found: %s", exe)
        return False
    # keep the same diagnostics trail as done_app_launcher.bat (stderr appended to
    # %TEMP%\done_app.log with a launch marker), but skip cmd/bat: argv is passed
    # straight to the exe, so the & in the done:// query needs no shell quoting.
    log_path = Path(os.environ.get("TEMP") or str(home)) / "done_app.log"
    try:
        with open(log_path, "a", encoding="utf-8", errors="replace") as lg:
            lg.write(f"---- launch (api) {time.strftime('%Y/%m/%d %H:%M:%S')} ----\n")
        stderr_f = open(log_path, "a")
    except OSError:
        stderr_f = subprocess.DEVNULL
    flags = (
        subprocess.DETACHED_PROCESS
        | subprocess.CREATE_NEW_PROCESS_GROUP
        | subprocess.CREATE_NO_WINDOW
    )
    try:
        proc = subprocess.Popen(
            [str(exe), url],
            creationflags=flags,
            cwd=str(exe.parent),
            env={**os.environ, "RUST_BACKTRACE": "1"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_f,
        )
        threading.Thread(target=_bring_editor_to_front, args=(proc.pid,), daemon=True).start()
        return True
    except OSError as e:
        logger.warning("launch-editor: spawn failed: %s", e)
        return False


def _bring_editor_to_front(pid: int, timeout: float = 15.0) -> None:
    """spawn したエディタのウィンドウが出たら前面化する。

    バックグラウンドのサービスプロセスから起動したウィンドウは Windows の
    フォアグラウンド権限を持てず、ブラウザの背面に開いてしまう（ユーザーは
    タスクビューで探すはめになる）。ALT キー注入で SetForegroundWindow の
    制限を解除する定石で前面へ出す。失敗してもタスクバー点滅で存在は伝える。
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    VK_MENU, KEYEVENTF_KEYUP, SW_RESTORE = 0x12, 0x2, 9

    def _find_hwnd() -> int:
        found: list[int] = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _):
            wpid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
            if wpid.value == pid and user32.IsWindowVisible(hwnd):
                found.append(hwnd)
            return True

        user32.EnumWindows(cb, 0)
        return found[0] if found else 0

    deadline = time.time() + timeout
    while time.time() < deadline:
        hwnd = _find_hwnd()
        if hwnd:
            try:
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, SW_RESTORE)
                user32.keybd_event(VK_MENU, 0, 0, 0)
                ok = bool(user32.SetForegroundWindow(hwnd))
                user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
                if not ok:
                    # 前面化を拒否されたら少なくともタスクバーで気づけるように
                    class FLASHWINFO(ctypes.Structure):
                        _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND),
                                    ("dwFlags", wintypes.DWORD), ("uCount", wintypes.UINT),
                                    ("dwTimeout", wintypes.DWORD)]
                    fi = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x3, 6, 0)  # FLASHW_ALL
                    user32.FlashWindowEx(ctypes.byref(fi))
            except Exception:
                logger.warning("launch-editor: foreground failed", exc_info=True)
            return
        time.sleep(0.05)


@router.post("/launch-editor")
def launch_editor(
    data: LaunchEditorRequest,
    request: Request,
    current_user: TokenData = Depends(get_current_user),
):
    _room_dir(data.room_id)  # 400 on malformed room_id
    url = f"done://production?room_id={data.room_id}"
    from app.services.native_editor_auth import prepare_login
    access_token = prepare_login(current_user)
    url += "&token=" + urllib.parse.quote(access_token, safe="")
    return {"launched": _launch_editor_process(url)}


# --- Editor presence ---------------------------------------------------------------
# The native editor writes {room}/editor_state.json (content_id, playhead, selection)
# every time it changes. Chat / voice Dan read it here so "this clip" / "here" resolve
# to the thing the user is actually looking at. One-way, file based, no sockets.

def read_editor_state(room_id: str, max_age_s: float = 600.0) -> dict[str, Any] | None:
    p = _room_dir(room_id) / "editor_state.json"
    try:
        st = p.stat()
        if time.time() - st.st_mtime > max_age_s:
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    data["age_s"] = round(time.time() - st.st_mtime, 1)
    return data


@router.get("/editor-state")
def get_editor_state(room_id: str, current_user: TokenData = Depends(get_current_user)):
    """What the native editor has open right now (None when it is closed / stale)."""
    return {"state": read_editor_state(room_id)}


class EditorStateRequest(BaseModel):
    room_id: str
    content_id: str | None = None
    screen: Literal["library", "editor"] = "library"
    playhead: float | None = None
    playing: bool = False
    selected: list[dict[str, Any]] = Field(default_factory=list)
    # プレビューの上でマウスを置いた・押した所 {x, y（画面に対する割合）, ids（そこにある物、上から）, pressed, inside,
    # age_ms（最後に動かして・押してからの時間）}。通話で「ここ」と指した所（app/services/voice_editor.py）
    pointer: dict[str, Any] | None = None


@router.post("/editor-state")
def post_editor_state(data: EditorStateRequest, current_user: TokenData = Depends(get_current_user)):
    """The web editor tells where the owner is (same file the native editor writes), so chat / voice Dan
    resolve "here" / "this clip" to the playhead and the selection."""
    d = _room_dir(data.room_id)
    d.mkdir(parents=True, exist_ok=True)
    state = {"content_id": data.content_id or "", "editor": data.screen, "playhead": data.playhead,
             "playing": data.playing, "selected": data.selected[:20], "source": "web",
             # when the playhead was this: while playing, the reader adds the time since (voice_editor.moment_of)
             "at": round(time.time(), 2)}
    p = data.pointer if isinstance(data.pointer, dict) else None
    if p is not None:
        try:
            state["pointer"] = {"x": float(p.get("x")), "y": float(p.get("y")),
                                "ids": [str(i) for i in (p.get("ids") or [])][:6], "pressed": bool(p.get("pressed")),
                                "inside": bool(p.get("inside")),
                                "at": round(time.time() - max(0.0, float(p.get("age_ms") or 0)) / 1000.0, 2)}
        except (TypeError, ValueError):
            pass
    tmp = d / "editor_state.json.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(d / "editor_state.json")
    return {"ok": True}


_content_times: dict[str, tuple[int, dict[str, str]]] = {}


def _content_updated_at(room_id: str, content_id: str, stamp: int) -> str | None:
    """contents.json は10MBを超えることがあるので、書き換わった時だけ読む。"""
    held = _content_times.get(room_id)
    if held is None or held[0] != stamp:
        held = (stamp, {str(c.get("id")): str(c.get("updated_at") or "") for c in _read_contents(room_id)})
        _content_times[room_id] = held
    return held[1].get(content_id)


@router.get("/library-stamp")
def library_stamp(room_id: str, content_id: str = Query("", max_length=200), current_user: TokenData = Depends(get_current_user)):
    """When the room's assets / contents last changed. The open library polls this (a few bytes) and reloads the
    full lists only when Dan (or anyone) changed them, so what Dan adds from 「ダンと制作」 shows up at once."""
    d = _room_dir(room_id)
    out = {}
    for name in ("assets.json", "contents.json"):
        try:
            out[name.split(".")[0]] = (d / name).stat().st_mtime_ns
        except OSError:
            out[name.split(".")[0]] = 0
    if content_id:   # 開いている作品が最後に直された時刻。タイムラインの道具を通らない直しも、開いたまま届く（2026-12-28）
        out["content"] = _content_updated_at(room_id, content_id, out["contents"])
    return out


# 作品の絵（2026-11-15 本人「ライブラリのサムネと中身が合っていない。中身を映して、変更に合わせて自動で更新して」）。
# 前は作品に登録された素材の先頭の動画の絵を出していて、タイムラインに無い映像（赤い服の別の撮影）が出ていた。
# ここでは、その作品のタイムラインの頭（最初に絵が出てから0.5秒の所）を、書き出しと同じ描き方で1コマ描く。
# 描いた絵は「そのコマに効くクリップの中身」の指紋で覚えておき、そのコマに関わる編集をした時だけ描き直す。
_cover_locks: dict[str, threading.Lock] = {}
_cover_locks_guard = threading.Lock()


def _cover_times(seq: dict[str, Any]) -> list[float]:
    starts: list[float] = []
    bottom: list[tuple[float, float]] = []
    for i, track in enumerate(seq.get("tracks") or []):
        if track.get("type") == "audio":
            continue
        for clip in track.get("clips") or []:
            if not clip.get("asset_id"):
                continue
            a, z = float(clip.get("timeline_start") or 0), float(clip.get("timeline_end") or 0)
            if z <= a:
                continue
            starts.append(a)
            if i == 0:
                bottom.append((a, z))
    out: list[float] = []
    if starts:
        s = min(starts)
        out.append(s + 0.5)
    bottom.sort()
    for a, z in bottom[:3]:
        out.append(a + min(0.5, (z - a) / 2))
    out.append(0.0)
    seen: list[float] = []
    for t in out:
        if all(abs(t - x) > 1e-3 for x in seen):
            seen.append(round(t, 3))
    return seen


def _content_cover(room_id: str, content_id: str) -> Path | None:
    content = next((c for c in _read_contents(room_id) if c.get("id") == content_id), None)
    seq = ((content or {}).get("timeline") or {}).get("sequence")
    if not isinstance(seq, dict) or not seq.get("tracks"):
        return None
    from app.services import sequence_window

    fps = _sequence_frame_rate(seq)
    assets = _assets_by_id(room_id)
    covers = _room_dir(room_id) / "covers"
    safe = "".join(ch for ch in content_id if ch.isalnum() or ch in "-_")[:64]
    with _cover_locks_guard:
        lock = _cover_locks.setdefault(f"{room_id}/{safe}", threading.Lock())
    with lock:
        for t in _cover_times(seq):
            k = sequence_window.frame_of(t, fps)
            window = sequence_window.trim_sequence(seq, assets, k, k + 1, fps)
            used = sorted({str(c.get("asset_id")) for tr in window.get("tracks") or [] for c in tr.get("clips") or [] if c.get("asset_id")})
            files = [[aid, str((assets.get(aid) or {}).get("local_path") or ""), str((assets.get(aid) or {}).get("updated_at") or "")] for aid in used]
            key = hashlib.sha1(json.dumps([t, window, files], sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:16]
            dest = covers / f"{safe}_{key}.jpg"
            if dest.exists():
                return dest
            covers.mkdir(parents=True, exist_ok=True)
            res = sequence_window.render_frames(room_id, seq, [t], covers / "work")
            if not res.get("ok"):
                continue
            raw = Path(res["paths"][0])
            try:
                from PIL import Image
                with Image.open(raw) as im:
                    im = im.convert("RGB")
                    im.thumbnail((640, 640))
                    tmp = covers / f"{safe}_{key}.tmp.jpg"
                    im.save(tmp, "JPEG", quality=82)
                    tmp.replace(dest)
            finally:
                raw.unlink(missing_ok=True)
            for old in covers.glob(f"{safe}_*.jpg"):
                if old != dest:
                    old.unlink(missing_ok=True)
            return dest
    return None


@router.get("/contents/{content_id}/cover")
async def content_cover(content_id: str, room_id: str = Query(...), current_user: TokenData = Depends(get_current_user)):
    """作品のタイムラインの頭の1コマ（JPEG）。中身が無い・描けない時は 404（画面は印を出す）。"""
    _room_dir(room_id)  # 400 on malformed room_id
    from app.services import thumbnail_doc
    content = next((c for c in _read_contents(room_id) if str(c.get("id")) == str(content_id)), None)
    if thumbnail_doc.is_thumbnail(content):
        # 部品で持つサムネは、その書き出しの絵（今の形を描いた物）
        try:
            tpath = await asyncio.get_running_loop().run_in_executor(None, thumbnail_doc.cover, room_id, content_id)
        except Exception:
            logger.exception("thumbnail cover failed %s", content_id)
            tpath = None
        if not tpath:
            raise HTTPException(status_code=404, detail="no cover")
        return FileResponse(tpath, media_type="image/png", headers={"Cache-Control": "private, max-age=604800"})
    try:
        path = await asyncio.get_running_loop().run_in_executor(None, _content_cover, room_id, content_id)
    except Exception:
        logger.exception("content cover failed %s", content_id)
        path = None
    if not path:
        raise HTTPException(status_code=404, detail="no cover")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})


class EditorRoomRequest(BaseModel):
    room_id: str
    content_id: str | None = None


@router.post("/editor-room")
async def editor_room(data: EditorRoomRequest, current_user: TokenData = Depends(get_current_user)):
    """The room of the editor's 「ダンと制作」 chat: one for the library, one per content (app/services/editor_rooms.py)."""
    _room_dir(data.room_id)  # 400 on malformed room_id
    from app.services import editor_rooms
    return await editor_rooms.ensure_room(current_user.user_id, data.room_id, data.content_id)


# ── エディターのタイムラインに書いた指示を、送った時からダンに動かす・効果音の一覧（app/services/editor_instructions.py）──

class EditorInstructionRequest(BaseModel):
    room_id: str
    annotation: dict[str, Any]


@router.post("/contents/{content_id}/instructions")
async def send_editor_instruction(content_id: str, data: EditorInstructionRequest,
                                  current_user: TokenData = Depends(get_current_user)):
    """クリップへのコメント・ペン・枠・素材の枠の指示1つを、作品の部屋の並行作業として始める。"""
    _room_dir(data.room_id)
    from app.services import editor_instructions
    try:
        return await editor_instructions.send(current_user.user_id, data.room_id, content_id, data.annotation)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/instructions/status")
def editor_instruction_status(job_ids: str = Query(""), current_user: TokenData = Depends(get_current_user)):
    from app.services import editor_instructions
    ids = [j for j in job_ids.split(",") if j.strip()]
    return {"jobs": editor_instructions.states(current_user.user_id, ids)}


@router.get("/sfx-library")
def get_sfx_library(room_id: str = Query(...), current_user: TokenData = Depends(get_current_user)):
    _room_dir(room_id)
    from app.services import editor_instructions
    return {"items": editor_instructions.sfx_library(room_id)}


class UseSfxRequest(BaseModel):
    room_id: str
    source_room_id: str
    source_asset_id: str


@router.post("/sfx-library/use")
def use_sfx_from_library(data: UseSfxRequest, current_user: TokenData = Depends(get_current_user)):
    _room_dir(data.room_id)
    _room_dir(data.source_room_id)
    from app.services import editor_instructions
    try:
        return editor_instructions.use_sfx(data.room_id, data.source_room_id, data.source_asset_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ── 部品で持つサムネ（app/services/thumbnail_doc.py）─────────────────────────────────────────

class ThumbnailSaveRequest(BaseModel):
    doc: dict[str, Any]
    # その形の元にした rev。後にほかの所（ダン・別の画面）で保存されていたら 409 と今の形を返す
    base_rev: int | None = None


@router.get("/contents/{content_id}/thumbnail")
def get_thumbnail_doc(content_id: str, room_id: str = Query(...), current_user: TokenData = Depends(get_current_user)):
    _room_dir(room_id)
    from app.services import thumbnail_doc
    try:
        return {"doc": thumbnail_doc.versioned(room_id, thumbnail_doc.get(room_id, content_id)),
                "activity": thumbnail_doc.activity(room_id, content_id), "now": time.time()}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.put("/contents/{content_id}/thumbnail")
def save_thumbnail_doc(content_id: str, data: ThumbnailSaveRequest, room_id: str = Query(...),
                       current_user: TokenData = Depends(get_current_user)):
    """エディターでの本人の手の直し（つかんで動かす・文字を打ち直す・色を変える）。"""
    _room_dir(room_id)
    from app.services import thumbnail_doc
    try:
        doc = thumbnail_doc.save(room_id, content_id, data.doc, "owner", base_rev=data.base_rev)
    except thumbnail_doc.StaleDoc as stale:
        return JSONResponse(status_code=409, content={"detail": str(stale), "doc": thumbnail_doc.versioned(room_id, stale.current)})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"rev": doc["rev"]}


class ThumbnailMetaRequest(BaseModel):
    title: str | None = None
    plan_note: str | None = None


@router.patch("/contents/{content_id}/thumbnail/meta")
def save_thumbnail_meta(content_id: str, data: ThumbnailMetaRequest, room_id: str = Query(...),
                        current_user: TokenData = Depends(get_current_user)):
    """「並べて決める」の題とメモの欄。部品はそのままで、この2つだけを書く。"""
    _room_dir(room_id)
    from app.services import thumbnail_doc
    try:
        doc = thumbnail_doc.set_meta(room_id, content_id, {"title": data.title, "plan_note": data.plan_note}, "owner")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"rev": doc.get("rev"), "title": doc.get("title") or "", "plan_note": doc.get("plan_note") or ""}


@router.post("/contents/{content_id}/thumbnails")
def create_video_thumbnail(content_id: str, room_id: str = Query(...), current_user: TokenData = Depends(get_current_user)):
    """動画の作品にサムネを1枚足す（まだ無い時のエディターの「サムネを作る」）。もうあれば、その1枚目を返す
    （2026-11-21 本人「今あるサムネを直しているだけなのに、なんでサムネが増えていくんだ」）。"""
    _room_dir(room_id)
    from app.services import thumbnail_doc
    have = thumbnail_doc.thumbnails_of(room_id, content_id)
    if have:
        return have[0]
    video = next((c for c in _read_contents(room_id) if str(c.get("id")) == str(content_id)), None)
    if not video or thumbnail_doc.is_thumbnail(video):
        raise HTTPException(status_code=404, detail="動画の作品が見つかりません")
    doc = {"width": 1920, "height": 1080, "background": "#111111", "parts": [], "title": video.get("title") or ""}
    return thumbnail_doc.create(room_id, "サムネ", doc, video_id=content_id, actor="owner")


class ThumbnailPatternRequest(BaseModel):
    from_id: str | None = None


class ThumbnailOrderRequest(BaseModel):
    ids: list[str]


@router.get("/contents/{content_id}/thumbnail-patterns")
def list_thumbnail_patterns(content_id: str, room_id: str = Query(...), current_user: TokenData = Depends(get_current_user)):
    """動画の案の一覧（先頭が表のサムネ）。下の案の並びに、それぞれの形も一緒に返す。"""
    _room_dir(room_id)
    from app.services import thumbnail_doc
    pats = thumbnail_doc.thumbnails_of(room_id, content_id)
    return {"now": time.time(), "patterns": [{"id": c["id"], "title": c.get("title") or "", "updated_at": c.get("updated_at"),
                          "created_at": c.get("created_at"),
                          "doc": thumbnail_doc.versioned(room_id, ((c.get("timeline") or {}).get("thumbnail")) or {})}
                         for c in pats]}


@router.post("/contents/{content_id}/thumbnail-patterns")
def add_thumbnail_pattern(content_id: str, data: ThumbnailPatternRequest, room_id: str = Query(...),
                          current_user: TokenData = Depends(get_current_user)):
    """エディターの下の「＋」: 案を1つ足す（今の案の写し、または白紙）。"""
    _room_dir(room_id)
    from app.services import thumbnail_doc
    try:
        return thumbnail_doc.add_pattern(room_id, content_id, data.from_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.put("/contents/{content_id}/thumbnail-patterns/order")
def order_thumbnail_patterns(content_id: str, data: ThumbnailOrderRequest, room_id: str = Query(...),
                             current_user: TokenData = Depends(get_current_user)):
    _room_dir(room_id)
    from app.services import thumbnail_doc
    try:
        return {"patterns": [c["id"] for c in thumbnail_doc.set_pattern_order(room_id, content_id, data.ids)]}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/contents/{content_id}/thumbnail")
def remove_thumbnail_pattern(content_id: str, room_id: str = Query(...), current_user: TokenData = Depends(get_current_user)):
    _room_dir(room_id)
    from app.services import thumbnail_doc
    try:
        c = thumbnail_doc.remove_pattern(room_id, content_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "id": c["id"]}


@router.post("/contents/{content_id}/thumbnail/image")
async def upload_thumbnail_image(content_id: str, room_id: str = Query(...), file: UploadFile = File(...),
                                 current_user: TokenData = Depends(get_current_user)):
    """貼り付けた・落とした画像をサムネの部品の絵にする。"""
    _room_dir(room_id)
    from app.services import thumbnail_doc
    data = await file.read()
    if len(data) > 40 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="画像が大きすぎます（40MBまで）")
    try:
        return await asyncio.get_running_loop().run_in_executor(
            None, thumbnail_doc.add_uploaded_image, room_id, content_id, data, file.filename or "")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/contents/{content_id}/thumbnail/export")
async def export_thumbnail(content_id: str, room_id: str = Query(...), current_user: TokenData = Depends(get_current_user)):
    """1280×720 の PNG に書き出す（エディターと同じ描き方）。"""
    _room_dir(room_id)
    from app.services import thumbnail_doc
    try:
        return await asyncio.get_running_loop().run_in_executor(None, thumbnail_doc.export, room_id, content_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


class ThumbnailFinishRequest(BaseModel):
    note: str = ""


class ThumbnailFinishDecide(BaseModel):
    adopted: bool


@router.post("/contents/{content_id}/thumbnail/finish")
def start_thumbnail_finish(content_id: str, data: ThumbnailFinishRequest, room_id: str = Query(...),
                           current_user: TokenData = Depends(get_current_user)):
    """荒く並べた絵（文字より奥の絵）を、構図のまま光と影を整えた1枚にする。裏で1〜2分。"""
    _room_dir(room_id)
    from app.services import thumbnail_doc
    try:
        return thumbnail_doc.finish_start(room_id, content_id, data.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/contents/{content_id}/thumbnail/finish")
def thumbnail_finish_status(content_id: str, room_id: str = Query(...), job_id: str | None = Query(None),
                            current_user: TokenData = Depends(get_current_user)):
    _room_dir(room_id)
    from app.services import thumbnail_doc
    return {"job": thumbnail_doc.finish_status(room_id, content_id, job_id)}


@router.post("/contents/{content_id}/thumbnail/finish/{job_id}/decide")
def thumbnail_finish_decide(content_id: str, job_id: str, data: ThumbnailFinishDecide, room_id: str = Query(...),
                            current_user: TokenData = Depends(get_current_user)):
    _room_dir(room_id)
    from app.services import thumbnail_doc
    try:
        return {"job": thumbnail_doc.finish_decide(room_id, content_id, job_id, data.adopted)}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/contents/{content_id}/thumbnail/export.png")
def thumbnail_export_file(content_id: str, room_id: str = Query(...), current_user: TokenData = Depends(get_current_user)):
    p = _room_dir(room_id) / "thumbnails" / content_id / "export.png"
    if not p.is_file():
        raise HTTPException(status_code=404, detail="まだ書き出していません")
    return FileResponse(p, media_type="image/png", filename=f"thumbnail-{content_id[:8]}.png")
