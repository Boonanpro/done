"""Timeline working copies with validated incremental publication.

Tools edit a draft, then publish a complete operation using compare-and-swap.
Preparation-only drafts stay private until final commit. Human saves are adopted
before another operation; disjoint concurrent edits can also merge at commit.
Published assets remain available to the live timeline and its undo history.

Layout: {room_dir}/drafts/{draft_id}.json
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
import os
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

UPLOAD_ROOT = (Path(__file__).resolve().parents[2] / "uploads").resolve() / "production-assets"
_transaction = ContextVar('timeline_draft_transaction', default=None)


@contextmanager
def edit_transaction(room_id, draft_id):
    """Keep sub-operations in memory; persist once, only after success."""
    if _transaction.get() is not None:
        raise RuntimeError('Nested draft transaction')
    draft = load_draft(room_id, draft_id)
    state = {'key': (room_id, draft_id), 'draft': draft, 'dirty': False}
    token = _transaction.set(state)
    try:
        yield
    except BaseException:
        raise
    else:
        if state['dirty']:
            _transaction.reset(token)
            token = None
            save_draft(state['draft'])
    finally:
        if token is not None:
            _transaction.reset(token)


@contextmanager
def content_edit_lock(room_id: str, content_id: str, timeout: float = 90.0):
    """One AI edit step at a time per work, across processes (2026-11-14: several Dans of one work room run in
    parallel — エディターのピン・ペンの指示ごとに1人。Without this, a step that read the timeline could publish
    after another Dan's step and be refused as a conflict). Held only around read→edit→publish of one tool call.
    The OS drops the lock when its holder dies. Where flock is unavailable (Windows) it does not lock."""
    try:
        import fcntl
    except ImportError:  # Windows: the old behaviour (CAS refuses a stale publish)
        yield True
        return
    path = _room_dir(room_id) / f"edit-{content_id}.lock"
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR)
    got = False
    try:
        deadline = time.time() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except BlockingIOError:
                if time.time() > deadline:
                    break
                time.sleep(0.05)
        yield got
    finally:
        if got:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _room_dir(room_id: str) -> Path:
    return UPLOAD_ROOT / room_id


def _drafts_dir(room_id: str) -> Path:
    d = _room_dir(room_id) / "drafts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def sequence_hash(sequence: dict[str, Any]) -> str:
    """Canonical content hash used for compare-and-swap at commit time."""
    blob = json.dumps(sequence, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


class ContentsLock:
    """Exclusive file lock around contents.json read-modify-write. Lock file +
    O_EXCL with retries — works across processes on Windows without extra deps."""

    def __init__(self, room_id: str, timeout: float = 10.0):
        self.path = _room_dir(room_id) / "contents.lock"
        self.timeout = timeout
        self._fd: int | None = None

    def __enter__(self):
        deadline = time.time() + self.timeout
        while True:
            try:
                self._fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self._fd, str(os.getpid()).encode())
                return self
            except FileExistsError:
                # stale lock (holder died): break locks older than 30s
                try:
                    if time.time() - self.path.stat().st_mtime > 30:
                        self.path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise TimeoutError(f"contents.json lock timeout: {self.path}")
                time.sleep(0.1)

    def __exit__(self, *exc):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


def _read_contents_raw(room_id: str) -> list[dict[str, Any]]:
    p = _room_dir(room_id) / "contents.json"
    if not p.exists():
        return []
    return json.loads(p.read_text(encoding="utf-8"))


def _write_contents_raw(room_id: str, contents: list[dict[str, Any]]) -> None:
    p = _room_dir(room_id) / "contents.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(contents, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def _find_content(contents: list[dict[str, Any]], content_id: str) -> dict[str, Any] | None:
    for c in contents:
        if str(c.get("id")) == str(content_id):
            return c
    return None


def _content_sequence(content: dict[str, Any]) -> dict[str, Any] | None:
    timeline = content.get("timeline") if isinstance(content.get("timeline"), dict) else None
    seq = timeline.get("sequence") if isinstance(timeline, dict) else None
    return seq if isinstance(seq, dict) else None


def empty_sequence(fmt: str | None = None) -> dict[str, Any]:
    """A blank timeline: what a newly created work starts with, so Dan's tools can build on it."""
    return {"format": fmt or "16:9", "frame_rate": 30, "duration": 0.0, "tracks": []}


def ensure_sequence(room_id: str, content_id: str) -> bool:
    """Give a work that has no timeline yet an empty one. True when one was added."""
    with ContentsLock(room_id):
        contents = _read_contents_raw(room_id)
        content = _find_content(contents, content_id)
        if content is None or _content_sequence(content) is not None:
            return False
        timeline = content.get("timeline") if isinstance(content.get("timeline"), dict) else {}
        timeline["sequence"] = empty_sequence(timeline.get("format") or content.get("format"))
        content["timeline"] = timeline
        _write_contents_raw(room_id, contents)
        return True


def draft_path(room_id: str, draft_id: str) -> Path:
    return _drafts_dir(room_id) / f"{draft_id}.json"


def create_draft(room_id: str, content_id: str, job_id: str = "") -> dict[str, Any]:
    """Snapshot the content's sequence into a new draft. Returns the draft dict."""
    with ContentsLock(room_id):
        contents = _read_contents_raw(room_id)
        content = _find_content(contents, content_id)
        if content is None:
            raise ValueError(f"content not found: {content_id}")
        seq = _content_sequence(content)
        if seq is None:
            raise ValueError(f"content has no sequence: {content_id}")
        draft = {
            "draft_id": uuid.uuid4().hex[:12],
            "room_id": room_id,
            "content_id": content_id,
            "job_id": job_id,
            "base_hash": sequence_hash(seq),
            "created_at": time.time(),
            "sequence": json.loads(json.dumps(seq)),  # deep copy
            "base_sequence": json.loads(json.dumps(seq)),
            "generated_asset_ids": [],
            "log": [],
        }
    # 作った時点でタイムラインが抱えている問題（人が同じ段に効果音を重ねた等）は
    # 人の判断。それを理由にこの下書きのAIの編集の反映を止めない
    try:
        draft["baseline_problems"] = sorted(set(_sequence_problems(room_id, draft["sequence"])))
    except Exception:  # noqa: BLE001 — 検証の失敗で下書きの作成を止めない
        pass
    p = draft_path(room_id, draft["draft_id"])
    p.write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
    return draft


def load_draft(room_id: str, draft_id: str) -> dict[str, Any]:
    state = _transaction.get()
    if state and state['key'] == (room_id, draft_id):
        return state['draft']
    p = draft_path(room_id, draft_id)
    if not p.exists():
        raise ValueError(f"draft not found: {draft_id}")
    return json.loads(p.read_text(encoding="utf-8"))


def save_draft(draft: dict[str, Any]) -> None:
    state = _transaction.get()
    if state and state['key'] == (draft['room_id'], draft['draft_id']):
        state.update(draft=draft, dirty=True)
        return
    p = draft_path(draft["room_id"], draft["draft_id"])
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def track_generated_asset(draft: dict[str, Any], asset_id: str) -> None:
    ids = draft.setdefault("generated_asset_ids", [])
    if asset_id not in ids:
        ids.append(asset_id)
    save_draft(draft)


def commit_draft(room_id: str, draft_id: str, validate, *, checkpoint=False, include_changes=False) -> dict[str, Any]:
    """Validate then apply the draft to the live content with compare-and-swap.

    `validate` is a callable(sequence, room_id) -> list[str] of problems; commit
    is refused while any problem remains. Returns {ok, conflict, problems}.
    On success the draft file is marked committed (kept for audit/undo)."""
    draft = load_draft(room_id, draft_id)
    if draft.get('presentation_only'):
        return {'ok':False,'conflict':False,'problems':['別の見本を提示する作業から元タイムラインは変更できません']}
    from app.services.lane_switches import separate_draft_placements
    separate_draft_placements(draft["sequence"], draft.get("published_sequence") or draft.get("base_sequence") or {})
    problems = validate(draft["sequence"], room_id)
    if draft.get("base_sequence") is not None:
        from app.services.timeline_scope import violations
        problems += violations(draft.get("published_sequence") or draft["base_sequence"],
                               draft["sequence"], draft.get("edit_scope"))
    if problems:
        return {"ok": False, "conflict": False, "problems": problems}
    with ContentsLock(room_id):
        if draft.get('job_id') and (_room_dir(room_id)/'jobs'/draft['job_id']/'cancel-requested').exists():
            return {"ok":False,"conflict":False,"problems":["制作はユーザーにより停止されました"]}
        contents = _read_contents_raw(room_id)
        content = _find_content(contents, draft["content_id"])
        if content is None:
            return {"ok": False, "conflict": False, "problems": ["content disappeared"]}
        live_seq = _content_sequence(content)
        live_hash = sequence_hash(live_seq) if live_seq else ""
        if live_hash != draft["base_hash"]:
            from app.services.timeline_revs import DraftConflict, merge_draft
            from app.services.timeline_scope import violations
            base = draft.get("published_sequence") or draft.get("base_sequence")
            try:
                if base is None or live_seq is None or sequence_hash(base) != draft["base_hash"]:
                    raise DraftConflict()
                merged = merge_draft(base, draft["sequence"], live_seq)
            except DraftConflict:
                return {"ok": False, "conflict": True, "problems": [
                    "同じ箇所が同時に編集されたため、ダンの変更は保存していません。"]}
            # The owner may have locked a clip or changed timing since the draft started.
            existing = set(validate(live_seq, room_id))
            problems = [p for p in validate(merged, room_id) if p not in existing]
            problems += violations(live_seq, merged, draft.get("edit_scope"))
            if problems:
                return {"ok": False, "conflict": True, "problems": problems}
            draft["sequence"].clear()
            draft["sequence"].update(merged)
            if checkpoint and existing:
                draft["baseline_problems"] = sorted(set(draft.get("baseline_problems", [])) | existing)
        if live_seq != draft["sequence"]:
            from app.services.visual_lane_layout import compact_draft
            packing = compact_draft(draft, live_seq or {})
            if not packing['ok']:
                return {"ok": False, "conflict": False, "problems": [packing['error']]}
        # picture clips are stored in one form (サイズ・左右・上下・キーフレーム): whatever this draft
        # still holds in the old box form converts here — this work only, in place (the draft's
        # base hash below is taken after it)
        from app.services.clip_placement import normalize_contents
        from app.api.production_asset_routes import _read_assets
        normalize_contents([{"timeline": {"sequence": draft["sequence"]}, "format": content.get("format")}],
                           lambda: _read_assets(room_id))
        # single-writer swap
        before_seq = live_seq or {}
        content.setdefault("timeline", {})["sequence"] = draft["sequence"]
        # 開いている画面が作品の読み直しに気づけるように（ダンが足した素材の絵・使用素材が出る）
        content["updated_at"] = datetime.now(timezone.utc).isoformat()
        fmt = draft['sequence'].get('format') or content['timeline'].get('format') or content.get('format')
        if fmt:
            content['timeline']['format'] = fmt
            content['format'] = fmt
        _write_contents_raw(room_id, contents)
        changes = describe_changes(before_seq, draft["sequence"])
        _append_edit_feed(room_id, draft, changes)
        # 誰がどのクリップを動かしたかを残す（2026-11-15 本人「誰が動かしたか分かるようにしないと」）
        from app.services import timeline_authors
        log = draft.get("log") or []
        timeline_authors.record(room_id, draft["content_id"], before_seq, draft["sequence"],
                                draft.get("actor") or timeline_authors.actor_for_job(draft.get("job_id")),
                                tool=(log[-1] or {}).get("tool") if log else None)
    if checkpoint:
        draft['base_hash'] = sequence_hash(draft['sequence'])
        draft['published_sequence'] = json.loads(json.dumps(draft['sequence']))
        draft['published_at'] = time.time()
    else:
        draft["committed_at"] = time.time()
    save_draft(draft)
    return {"ok": True, "conflict": False, "problems": [],
            "sequence_hash": sequence_hash(draft["sequence"]),
            **({"changes": changes} if include_changes else {})}


def describe_changes(before, after):
    """Per-clip difference: changed keys only, with the lane (track index) the clip sits on."""
    def indexed(seq):
        return {c['id']: dict(c, lane=n) for n, t in enumerate((seq or {}).get('tracks', []))
                for c in t.get('clips', []) if c.get('id') is not None}
    old, new = indexed(before), indexed(after)
    result = []
    for cid in sorted(old.keys() | new.keys(), key=str):
        a, b = old.get(cid, {}), new.get(cid, {})
        if a == b:
            continue
        c = b or a
        keys = [k for k in a.keys() | b.keys() if a.get(k) != b.get(k)]
        result.append({'clip_id': cid, 'text': c.get('text'), 'start': c.get('timeline_start'),
                       'end': c.get('timeline_end'), 'removed': not bool(b),
                       'before': {k: a.get(k) for k in keys}, 'after': {k: b.get(k) for k in keys}})
    return result


_FEED_KEEP = 60


def edit_feed_path(room_id: str, content_id: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in str(content_id))
    return _room_dir(room_id) / "edit_feed" / f"{safe}.jsonl"


def _append_edit_feed(room_id: str, draft: dict[str, Any], changes: list[dict[str, Any]]) -> None:
    """Record each published AI step so an open editor can replay it as visible motion.

    Called under ContentsLock right after the live write, so entries are in commit order.
    Display-only: a failure here must never fail the commit."""
    try:
        if not changes:
            return
        log = draft.get("log") or []
        p = edit_feed_path(room_id, draft["content_id"])
        p.parent.mkdir(parents=True, exist_ok=True)
        lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
        last = 0
        if lines:
            try:
                last = int(json.loads(lines[-1]).get("n") or 0)
            except ValueError:
                last = 0
        entry = {"n": max(last + 1, int(time.time() * 1000)), "t": time.time(),
                 "job_id": draft.get("job_id"), "tool": (log[-1] or {}).get("tool") if log else None,
                 "changes": changes}
        lines = (lines + [json.dumps(entry, ensure_ascii=False)])[-_FEED_KEEP:]
        tmp = p.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, p)
    except Exception:  # noqa: BLE001
        pass


def read_edit_feed(room_id: str, content_id: str, after: int) -> tuple[int, list[dict[str, Any]]]:
    p = edit_feed_path(room_id, content_id)
    if not p.exists():
        return 0, []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    last = int(rows[-1].get("n") or 0) if rows else 0
    return last, [r for r in rows if int(r.get("n") or 0) > after]


def publish_checkpoint(room_id: str, draft_id: str) -> dict[str, Any]:
    """Publish one complete tool transaction, never its intermediate sub-operations.

    Each step is validated against its base and against the live sequence if it changed.
    """
    draft = load_draft(room_id, draft_id)
    if not draft.get('live_updates'):
        return {'ok': True, 'published': False}
    if sequence_hash(draft['sequence']) == draft['base_hash']:
        return {'ok': True, 'published': False}
    baseline = set(draft.get('baseline_problems', []))
    result = commit_draft(room_id, draft_id,
        lambda seq, room: [x for x in _sequence_problems(room, seq) if x not in baseline],
        checkpoint=True)
    return {**result, 'published': result['ok']}


def _sequence_problems(room_id: str, seq: dict[str, Any]) -> list[str]:
    from app.services import timeline_commands as tc
    p = _room_dir(room_id) / 'assets.json'
    assets = {str(a['id']): a for a in json.loads(p.read_text(encoding='utf-8'))} if p.exists() else {}
    return tc.validate_sequence(seq, assets, asset_dir=str(_room_dir(room_id)))


def refresh_checkpoint(room_id: str, draft_id: str) -> bool:
    """Adopt a human save before the next AI operation when no unpublished edit exists."""
    draft = load_draft(room_id, draft_id)
    if not draft.get('live_updates'):
        return False
    with ContentsLock(room_id):
        content = _find_content(_read_contents_raw(room_id), draft['content_id'])
        live = _content_sequence(content) if content else None
        if live is None or sequence_hash(live) == draft['base_hash']:
            return False
        if sequence_hash(draft['sequence']) != draft['base_hash']:
            raise ValueError('手編集と未反映のAI編集が重なっています。最新のタイムラインと下書きを確認してください。')
        draft['sequence'] = json.loads(json.dumps(live))
        draft['base_sequence'] = json.loads(json.dumps(live))
        draft['base_hash'] = sequence_hash(live)
        draft['published_sequence'] = json.loads(json.dumps(live))
        # 人が保存した時点の問題（同じ段に効果音を重ねた等）は人の判断。それを理由に
        # 次のAIの編集の反映を止めない（止めると手編集と下書きが重なって編集が詰まる）
        try:
            draft['baseline_problems'] = sorted(set(draft.get('baseline_problems') or [])
                                                | set(_sequence_problems(room_id, live)))
        except Exception:  # noqa: BLE001 — 検証の失敗で人の保存の取り込みを止めない
            pass
        save_draft(draft)
    return True


def discard_draft(room_id: str, draft_id: str, delete_generated_assets) -> None:
    """Drop the draft; garbage-collect assets that were generated for it.
    `delete_generated_assets` is a callable(room_id, list[str])."""
    try:
        draft = load_draft(room_id, draft_id)
    except ValueError:
        return
    gen = draft.get("generated_asset_ids") or []
    # Published checkpoints and native undo history may still reference these.
    if gen and not draft.get("committed_at") and not draft.get('published_at'):
        try:
            delete_generated_assets(room_id, gen)
        except Exception:  # noqa: BLE001 — GC must not mask the discard
            pass
    draft["discarded_at"] = time.time()
    save_draft(draft)
