"""Owner-configured sources. Rows retain the index and digest of the original through filters."""

import csv
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path.home() / "dan-workspace"
CONFIG = Path.home() / ".dan/workspace/data/call-tables.json"


class Changed(Exception):
    pass


def sources():
    return json.loads(CONFIG.read_text()) if CONFIG.is_file() else []


def path(name):
    p = (ROOT / name).resolve()
    if not p.is_relative_to(ROOT.resolve()):
        raise ValueError("source outside workspace")
    return p


def sheet(source, cell, value=None):
    # Use the existing sheet connector in isolation (it changes sys.path on import).
    sid = json.loads(path(source["sheet"]).read_text())["id"]
    request = ["GET", f"/{sid}/values/'{source['tab']}'!{cell}"]
    if value is not None:
        request = ["PUT", request[1], {"values": [[value]]}, {"valueInputOption": "RAW"}]
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            'import json,runpy,sys; fn=runpy.run_path(sys.argv[1])["call"]; print(json.dumps(fn(*json.load(sys.stdin))))',
            str(path(source["connector"])),
        ],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=35,
        check=True,
    )
    return json.loads(proc.stdout).get("values", [])


def read(source):
    if "sheet" in source:
        return sheet(source, "A1:L")
    with path(source["csv"]).open(encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


def digest(rows):
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()


def table(source, rows):
    head = rows[0]
    cols = source.get("columns", head)
    indices = [head.index(c) for c in cols]

    def row(i, r):
        return {"id": str(i), "cells": [r[j] if j < len(r) else "" for j in indices]}

    return {
        "kind": "table",
        "title": source["title"],
        "columns": cols,
        "note": source.get("note", ""),
        "hash": digest(rows),
        "rows": [row(i, r) for i, r in enumerate(rows[1:], 2) if any(r)],
    }


def save(source, view, key, column, value):
    if column not in source["editable"] or not value.strip() or re.match(r"^[=+@\-]", value.strip()):
        raise Changed("この項目や値は通話では保存できません。")
    if column == "確定日時":
        from datetime import datetime

        try:
            datetime.strptime("2026/" + value, "%Y/%m/%d %H:%M")
        except ValueError:
            raise Changed("日付と時刻を12/13 11:00の形で指定してください。")
    if column == "参加リンク" and not re.fullmatch(
        r"https://meet\.google\.com/[a-z]{3}-[a-z]{4}-[a-z]{3}", value
    ):
        raise Changed("参加リンクを確認してください。")
    if "価格" in column and not value.isdigit():
        raise Changed("価格は円単位の数字で指定してください。")
    p = path(source.get("csv") or source["sheet"])
    with p.with_name(source.get("lock", p.name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows = read(source)
        if digest(rows) != view["hash"]:
            raise Changed("表が更新されたので、保存を止めました。もう一度開いてください。")
        i, j = int(key) - 1, rows[0].index(column)
        if not 0 < i < len(rows) or j >= 26:
            raise Changed("対象を確認してください。")
        if len(rows[i]) <= j:
            rows[i].extend([""] * (j + 1 - len(rows[i])))
        rows[i][j] = value
        if "sheet" in source:
            sheet(source, chr(65 + j) + str(i + 1), value)
        else:
            with tempfile.NamedTemporaryFile("w", dir=p.parent, newline="", delete=False) as f:
                csv.writer(f).writerows(rows)
                f.flush()
                os.fsync(f.fileno())
            os.replace(f.name, p)
        saved = read(source)
        if saved[i][j] != value or saved[i][0] != rows[i][0]:
            raise Changed("保存結果を確認できません。表を開き直してください。")
        return table(source, saved)
