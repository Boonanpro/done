"""Private, disposable export cache. Only closed, verified products are published."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from zipfile import ZipFile, BadZipFile

log = logging.getLogger(__name__)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def signature(path):
    stat = path.stat()
    return (str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def checksum(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


class Cache:
    def __init__(self, room):
        root = Path(os.environ.get("DAN_METAL_CACHE", Path.home() / "Library/Caches/dan-metal"))
        self.root = root / digest(room)
        self.enabled = not os.environ.get("DAN_EXPORT_NO_CACHE")
        if self.enabled:
            try:
                self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            except OSError:
                self.enabled = False

    @contextmanager
    def writer(self, key):
        # Temporary and final directories share a filesystem. A concurrent producer
        # can win the rename, but no reader can see half an entry.
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".stage-") as temp:
            path = Path(temp)
            yield path
            target = self.root / key
            if not target.exists():
                try:
                    path.rename(target)
                except OSError:
                    if not target.exists():
                        raise

    def unpack(self, key, folder):
        if not self.enabled:
            return None
        entry = self.root / key
        try:
            with ZipFile(entry / "frames.zip") as z:
                meta = json.loads(z.read("spec"))
                folder.mkdir(exist_ok=True)
                for i in range(meta["count"]):
                    name = f"{i:05d}.png"
                    (folder / name).write_bytes(z.read(name))
            os.utime(entry, None)
            return meta
        except (OSError, ValueError, KeyError, BadZipFile, EOFError):
            return None

    def pack(self, key, meta, files):
        if not self.enabled:
            return
        try:
            with self.writer(key) as temp:
                with ZipFile(temp / "frames.zip", "w") as z:
                    z.writestr("spec", json.dumps(dict(meta, count=len(files))))
                    for i, path in enumerate(files):
                        z.write(path, f"{i:05d}.png")
        except OSError:
            log.debug("Artwork cache unavailable", exc_info=True)

    def get_video(self, key, dest):
        if not self.enabled:
            return False
        entry = self.root / key
        try:
            expected = (entry / "sha256").read_text()
            os.link(entry / "video.mp4", dest)
            if checksum(dest) == expected:
                os.utime(entry, None)
                return True
        except (OSError, ValueError):
            pass
        dest.unlink(missing_ok=True)
        return False

    def put_video(self, key, source):
        if not self.enabled:
            return
        try:
            with self.writer(key) as temp:
                os.link(source, temp / "video.mp4")
                (temp / "sha256").write_text(checksum(source))
        except OSError:
            log.debug("Video cache unavailable", exc_info=True)

    def prune(self):
        # Readers already hold an open archive or a job-local link. Never
        # remove job files, user assets or another writer's staging directory.
        if not self.enabled:
            return
        entries = []
        try:
            for entry in self.root.parent.glob("*/*"):
                if not all(re.fullmatch("[a-f0-9]{64}", e.name) and not e.is_symlink()
                           for e in (entry.parent, entry)) or not entry.is_dir():
                    continue
                entries.append((entry.stat().st_mtime, entry,
                                sum(f.stat().st_size for f in entry.iterdir())))
            used = 0
            cutoff = time.time() - 14 * 86400
            for modified, entry, size in sorted(entries, reverse=True):
                used += size
                if modified < cutoff or used > 6 * 1024**3:
                    shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            log.debug("Cache cleanup deferred", exc_info=True)
