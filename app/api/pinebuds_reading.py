"""Private, sentence-labelled whisper samples collected on the owner's S25."""
import base64
import binascii
import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.voicelog_routes import _get_user
from app.services.owner import resolve_owner_user_id

ROOT = Path.home() / ".dan" / "pinebuds-reading"
PROMPTS = (Path(__file__).with_name("pinebuds_sentences.txt")).read_text().splitlines()


def owner(request: Request):
    if _get_user(request).user_id != resolve_owner_user_id():
        raise HTTPException(403, "本人のアカウントで開いてください。")


router = APIRouter(prefix="/pinebuds-reading", dependencies=[Depends(owner)])


def connect():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(ROOT / "reading-v1.sqlite")
    db.execute("""CREATE TABLE IF NOT EXISTS samples (
        sentence INTEGER PRIMARY KEY, text TEXT NOT NULL, split TEXT NOT NULL,
        capture TEXT NOT NULL UNIQUE, route TEXT NOT NULL, pcm16le BLOB NOT NULL,
        rate INTEGER NOT NULL DEFAULT 16000, saved_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    return db


@router.get("")
def progress():
    with closing(connect()) as db:
        saved = [row[0] for row in db.execute("SELECT sentence FROM samples ORDER BY sentence")]
    return {"texts": PROMPTS, "saved": saved}


class Sample(BaseModel):
    capture: uuid.UUID
    route: str = Field(max_length=90)
    pcm: str = Field(min_length=1, max_length=900000)


@router.put("/{number}")
def save(number: int, sample: Sample):
    if not 1 <= number <= len(PROMPTS) or "pinebuds" not in sample.route.lower():
        raise HTTPException(422, "イヤホンと読み上げる文を確認してください。")
    try:
        pcm = base64.b64decode(sample.pcm, validate=True)
    except (ValueError, binascii.Error):
        raise HTTPException(422, "録音を読み込めません。")
    if not 9600 <= len(pcm) <= 640000 or len(pcm) % 2 or len(set(pcm[::2])) < 3:
        raise HTTPException(422, "声を録れませんでした。もう一度読んでください。")
    with closing(connect()) as db, db:
        prior = db.execute("SELECT sentence FROM samples WHERE capture=?", (str(sample.capture),)).fetchone()
        if prior and prior[0] != number:
            raise HTTPException(409, "録音と文の番号が一致しません。")
        db.execute("""INSERT INTO samples(sentence,text,split,capture,route,pcm16le)
                      VALUES(?,?,?,?,?,?) ON CONFLICT(sentence) DO NOTHING""",
                   (number, PROMPTS[number-1], "test" if number % 10 == 0 else "train",
                    str(sample.capture), sample.route, pcm))
        actual = db.execute("SELECT capture FROM samples WHERE sentence=?", (number,)).fetchone()
        if actual[0] != str(sample.capture):
            raise HTTPException(409, "この文は保存済みです。画面を開き直してください。")
        complete = db.execute("SELECT count(*) FROM samples").fetchone()[0] == len(PROMPTS)
    if complete:
        resume_training()
    return {"saved": number}


def resume_training():
    """Wake the existing room commitment only after all samples have been committed."""
    from app.services import work_continuity as work
    config = ROOT / "training-task.json"
    if config.exists():
        target = json.loads(config.read_text())
        row = work.get(target["id"])
        if row and row["room_id"] == target["room"] and row["status"] == "waiting":
            work.checkpoint(row["id"], row["room_id"], status="ready",
                            evidence="PineBudsの読み上げ300文をMacに保存済み。",
                            next_step=row["next_step"])
