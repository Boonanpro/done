"""Preserve the approved file contents from the card through SMTP delivery."""
import hashlib
import mimetypes
import uuid
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.encoders import encode_base64
from pathlib import Path

LIMIT = 20 * 1024 * 1024
FILE_URL = "/api/v1/files/"


def read_limited(path, remaining):
    if not path.is_file():
        raise ValueError(f"添付ファイルが見つかりません: {path.name}")
    with path.open("rb") as stream:
        data = stream.read(remaining + 1)
    if len(data) > remaining:
        raise ValueError("添付の合計は20MB以内にしてください。")
    return data


def upload_path(url, root):
    filename = url.removeprefix(FILE_URL)
    if not url.startswith(FILE_URL) or not filename or Path(filename).name != filename:
        raise ValueError("添付のアップロードURLが正しくありません。")
    path = (root / filename).resolve()
    if path.parent != root.resolve():
        raise ValueError("添付の保存先が正しくありません。")
    return path


def stage_files(sources):
    from app.api.file_routes import UPLOAD_DIR, is_allowed_file

    remaining = LIMIT
    files = []
    written = []
    try:
        for source in sources:
            path = upload_path(source, UPLOAD_DIR) if source.startswith(FILE_URL) else Path(source)
            data = read_limited(path, remaining)
            remaining -= len(data)
            suffix = path.suffix.lower() if is_allowed_file(path.name) else ".bin"
            destination = UPLOAD_DIR / f"{uuid.uuid4()}{suffix}"
            written.append(destination)
            destination.write_bytes(data)
            files.append({"name": path.name, "url": FILE_URL + destination.name,
                          "type": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                          "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    except Exception:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return files


def approved_files(records):
    from app.api.file_routes import UPLOAD_DIR

    remaining = LIMIT
    files = []
    for record in records:
        data = read_limited(upload_path(record["url"], UPLOAD_DIR), remaining)
        if hashlib.sha256(data).hexdigest() != record["sha256"]:
            raise ValueError("添付が送信案を確認した時から変わっています。送信案を作り直してください。")
        remaining -= len(data)
        files.append((record["name"], data))
    return files


def mail_body(body, files):
    text = MIMEText(body, "plain", "utf-8")
    if not files:
        return text
    message = MIMEMultipart()
    message.attach(text)
    for name, data in files:
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        part = MIMEBase(*mime.split("/", 1))
        part.set_payload(data)
        encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=name)
        message.attach(part)
    return message
