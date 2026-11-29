"""Check a promise in the final answer against work that can outlive the room turn."""
import os
import re
import threading

ONGOING = re.compile(
    r"(?:調べ|調査を進め|裏で進め)て(?:い|おり)?ます$"
    r"|(?:いま|今|現在|裏で|バックグラウンドで|並行して)[^。\n]*(?:確認し|検証し|作成し|まとめ|進め|調査し)て(?:い|おり)?ます$"
    r"|(?:調査|確認|検証|作業|編集)中です$"
    r"|(?:裏|バックグラウンド)で[^。\n]*(?:しています|してます|中です)$"
)
LATER = re.compile(
    r"(?:後で|あとで|後ほど|のちほど|終わったら|でき次第|出来次第|揃ったら|そろったら|まとまったら|結果が出たら|終わり次第|完了次第)"
    r"[^。\n]*(?:出し|貼り|返し|伝え|届け|まとめ|送り(?:し)?|送信し|報告し|連絡し|共有し|知らせ(?:し)?|確認し|調べ)ます$"
)
OWNER_NEEDED = re.compile(r"いただければ|もらえれば|(?:許可|承認|お返事|指示)(?:をいただ|が(?:出|あ|来))")


def clauses(body):
    """Keep a follow-on delivery promise with the ongoing work it refers to."""
    claims = []
    previous_ongoing = ""
    for sentence in re.split(r"[。！？!?\n]", body):
        text = sentence.strip().strip("*").strip()
        said = re.sub(r"「[^」]*」|『[^』]*』|“[^”]*”|`[^`]*`", "", text)
        # A third party's investigation and quoted instructions are ordinary answers.
        third_party = re.search(r"(?:先方|相手|お店|警察|メーカー|運営会社|サポート窓口)(?:の方)?[がは]", said)
        ongoing = not third_party and bool(ONGOING.search(said))
        if ongoing:
            claims.append((text, True))
        elif not third_party and LATER.search(said) and not OWNER_NEEDED.search(said):
            claims.append((previous_ongoing + text, bool(previous_ongoing)))
        previous_ongoing = text if ongoing else ""
    return claims


def _matches(claim, label):
    # An unrelated job in the same room is not evidence. A quoted subject can
    # identify a part of a long watch note, without putting the whole note in chat.
    if not label:
        return False
    subjects = re.findall(r"「([^」]+)」", claim)
    return label in claim or any(len(subject) >= 3 and subject in label for subject in subjects)


def _registered(remaining, room):
    from app.services import command_job_state, work_continuity

    def accept(label, running):
        remaining[:] = [(claim, now) for claim, now in remaining
                        if (now and not running) or not _matches(claim, label)]

    for path in command_job_state.ROOT.glob("*.json"):
        job = command_job_state.read(path.stem)
        if (job and job.get("room_id") == room and job.get("engine") in ("parallel", "make")
                and job.get("id") != os.environ.get("DAN_COMMAND_JOB_ID")
                and not job.get("quiet") and not job.get("internal_check")
                and job.get("state") in ("queued", "running")):
            accept(job.get("title"), job["state"] == "running" and not job.get("waiting_for"))
            if not remaining:
                return
    if all(now for _, now in remaining):
        return  # A later wake-up cannot already be researching.
    for row in work_continuity.room_work(room):
        if row["status"] == "ready" or (row["status"] == "waiting" and row["wake_at"] > 0):
            accept(row["goal"], False)
    if remaining:
        from app.services.followups import list_watches
        for watch in list_watches(room):
            if watch.get("status") == "pending":
                accept(watch.get("plain_note"), False)


def backed(claims, room):
    if not claims:
        return True
    if not room:
        return False
    verified = threading.Event()

    def read():
        pending = list(claims)
        try:
            _registered(pending, room)
        except Exception:
            return  # Missing evidence must not turn a promise into a final answer.
        if not pending:
            verified.set()

    # Stop hooks have a 10s platform timeout. A slow database must not silently
    # allow delivery. The hook process and its daemon end together.
    worker = threading.Thread(target=read, daemon=True)
    worker.start()
    worker.join(3)
    return verified.is_set()
