"""
File Upload API Routes
Handles file uploads for chat attachments
"""

import asyncio
import logging
import os
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.api.chat_routes import get_current_user
from app.services.auth_service import TokenData

logger = logging.getLogger(__name__)

router = APIRouter(tags=["files"])
from app.api.resumable_upload_routes import router as resumable_router
router.include_router(resumable_router)

# Upload directory - relative to project root
UPLOAD_DIR = Path(__file__).resolve().parent.parent.parent / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True, parents=True)

# Allowed file extensions
ALLOWED_EXTENSIONS = {
    "image": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic", ".avif"},
    "document": {".pdf", ".txt", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"},
    "archive": {".zip", ".rar", ".7z", ".tar", ".gz"},
    "audio": {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac", ".opus"},
    "video": {".mp4", ".avi", ".mov", ".mkv", ".webm", ".m4v", ".3gp"},
}

MAX_FILE_SIZE = 500 * 1024 * 1024  # 500MB (スマホ動画は100MB超が多いため引き上げ)


class FileUploadResponse(BaseModel):
    id: str
    filename: str
    url: str
    content_type: str
    size: int
    created_at: str


def is_allowed_file(filename: str) -> bool:
    """Check if file extension is allowed"""
    ext = Path(filename).suffix.lower()
    for extensions in ALLOWED_EXTENSIONS.values():
        if ext in extensions:
            return True
    return False


async def _logging_current_user(request: Request) -> TokenData:
    """
    upload エンドポイント診断用: auth 前後の状態をログしてから get_current_user に委譲。
    PWA経由アップロードが Authorization 等を欠いているか確認するため。
    """
    h = request.headers
    has_auth = "authorization" in h
    has_cookie_token = "access_token" in (request.cookies or {})
    logger.info(
        "[upload-auth] ct=%s cl=%s auth=%s cookie=%s cf=%s xff=%s ua=%s",
        h.get("content-type", "")[:80],
        h.get("content-length", "-"),
        "Bearer***" if h.get("authorization", "").startswith("Bearer ") else f"raw='{h.get('authorization','')[:40]}'" if has_auth else "<absent>",
        "yes" if has_cookie_token else "no",
        h.get("cf-ray", "-"),
        h.get("x-forwarded-for", "-"),
        h.get("user-agent", "")[:80],
    )
    try:
        from fastapi.security import HTTPBearer
        bearer = HTTPBearer(auto_error=False)
        creds = await bearer(request)
        return await get_current_user(request, creds)
    except HTTPException as e:
        logger.warning("[upload-auth] FAIL status=%s detail=%s", e.status_code, e.detail)
        raise


@router.post("/upload", response_model=FileUploadResponse)
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    current_user: TokenData = Depends(_logging_current_user),
):
    """
    Upload a file for chat attachment
    """
    logger.info("[upload] OK user=%s", current_user.user_id)
    # Validate file size
    file.file.seek(0, 2)
    file_size = file.file.tell()
    file.file.seek(0)
    
    if file_size > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="File size exceeds 500MB limit")
    
    # Validate file extension
    if not is_allowed_file(file.filename):
        raise HTTPException(
            status_code=400, 
            detail="File type not allowed. Allowed types: images, documents, archives, audio, video"
        )
    
    # Generate unique filename
    file_ext = Path(file.filename).suffix
    unique_filename = f"{uuid.uuid4()}{file_ext}"
    file_path = UPLOAD_DIR / unique_filename
    
    # Save file (チャンク逐次書き込み: 大きい動画でも全体をRAMに載せない)
    try:
        with open(file_path, "wb") as f:
            while True:
                chunk = await file.read(1024 * 1024)  # 1MB ずつ
                if not chunk:
                    break
                f.write(chunk)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save file: {str(e)}")
    
    # Generate URL
    file_url = f"/api/v1/files/{unique_filename}"
    
    return FileUploadResponse(
        id=str(uuid.uuid4()),
        filename=file.filename,
        url=file_url,
        content_type=file.content_type,
        size=file_size,
        created_at=datetime.now(timezone.utc).isoformat()
    )


def _make_poster(video: Path, poster: Path) -> bool:
    """One small still from the video. A little way in first (the first frame is often black), then the very first."""
    exe = shutil.which("ffmpeg")
    if not exe:
        return False
    poster.parent.mkdir(parents=True, exist_ok=True)
    temporary = poster.with_name(f"{uuid.uuid4().hex}.tmp.jpg")
    try:
        for at in ("0.5", "0"):
            try:
                subprocess.run([exe, "-nostdin", "-v", "error", "-y", "-ss", at, "-i", str(video), "-an", "-frames:v", "1",
                                "-vf", "scale='min(960,iw)':-2", "-q:v", "4", str(temporary)], timeout=30, capture_output=True)
            except subprocess.TimeoutExpired:
                return False
            if temporary.exists() and temporary.stat().st_size:
                os.replace(temporary, poster)
                return True
        return False
    finally:
        temporary.unlink(missing_ok=True)


@router.get("/{filename}/poster")
async def get_poster(filename: str):
    """A still of an uploaded video. Phones draw nothing for a video that has not been played (2026-12-25 本人「真っ白で何の動画か分からん」)."""
    root = UPLOAD_DIR.resolve()
    video = (UPLOAD_DIR / filename).resolve()
    if video.parent != root:
        raise HTTPException(status_code=400, detail="Invalid filename")
    if video.suffix.lower() not in ALLOWED_EXTENSIONS["video"] or not video.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    poster = root / ".posters" / f"{video.name}.jpg"
    if not poster.exists() and not await asyncio.to_thread(_make_poster, video, poster):
        raise HTTPException(status_code=404, detail="No picture in this video")
    return FileResponse(poster, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/{filename}")
async def get_file(filename: str):
    """
    Serve uploaded files
    """
    file_path = (UPLOAD_DIR / filename).resolve()

    # Prevent path traversal attacks
    if not file_path.is_relative_to(UPLOAD_DIR.resolve()):
        raise HTTPException(status_code=400, detail="Invalid filename")

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    # APK is a zip container; without an explicit MIME type browsers save it as
    # .zip instead of offering the Android install flow.
    if file_path.suffix.lower() == ".apk":
        return FileResponse(
            file_path,
            media_type="application/vnd.android.package-archive",
            filename=file_path.name,
        )
    # Audio the browser plays in place (2026-12-08 本人「ダウンロードしなくても普通に聴けるようにしろ」): Python names .m4a
    # audio/mp4a-latm, which Chrome does not play and saves instead. Give the types browsers and the chat player know.
    audio_type = _PLAYABLE_AUDIO.get(file_path.suffix.lower())
    if audio_type:
        return FileResponse(file_path, media_type=audio_type)
    return FileResponse(file_path)


_PLAYABLE_AUDIO = {
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".flac": "audio/flac",
    ".weba": "audio/webm",
}
