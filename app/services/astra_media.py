"""OpenAI Responses API for audio and hosted video reads."""
import logging
from pathlib import Path

from openai import OpenAI

from app.config import settings

MODEL = "gpt-6.3-astra"
MAX_VIDEO_BYTES = 512 * 1024**2
logger = logging.getLogger(__name__)


def read_media(path: str, question: str, *, audio: bool) -> str:
    if not settings.OPENAI_API_KEY:
        raise ValueError("OpenAI の鍵がありません")
    file = Path(path)
    limit = 100 * 1024**2 if audio else MAX_VIDEO_BYTES
    if file.stat().st_size > limit:
        raise ValueError(f"ファイルが{limit // 1024**2}MBを超えます。確認する部分を切り出してください")
    with OpenAI(api_key=settings.OPENAI_API_KEY, max_retries=0, timeout=300) as client:
        uploaded = client.files.create(
            file=file, purpose="user_data",
            expires_after={"anchor": "created_at", "seconds": 3600},
        )
        try:
            media = ({"type": "input_audio"} if audio else
                     {"type": "input_video_reference", "execution": "server"})
            media["file_id"] = uploaded.id
            response = client.responses.create(
                model=MODEL, store=False,
                tools=[] if audio else [{"type": "video_read", "execution": "server"}],
                input=[{"role": "user", "content": [
                    media, {"type": "input_text", "text": question},
                ]}],
            )
            if response.status != "completed" or not response.output_text.strip():
                raise RuntimeError("映像・音声の確認が完了しませんでした")
            return response.output_text.strip()
        finally:
            try:
                client.files.delete(uploaded.id)
            except Exception:
                logger.warning("Temporary OpenAI media will expire automatically")
