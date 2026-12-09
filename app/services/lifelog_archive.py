"""Keep the old immutable Ogg reachable at its original path when the Mac needs space."""
import filecmp
import os
from pathlib import Path
import shutil
import tempfile
import time

from app.services import lifelog

GIB = 1024 ** 3


def move_one(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists():
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as out:
            tmp = Path(out.name)
            try:
                with source.open('rb') as inp:
                    shutil.copyfileobj(inp, out)
                out.flush()
                os.fsync(out.fileno())
                if not filecmp.cmp(source, tmp, shallow=False):
                    raise OSError('archive verification failed')
                # The archive directory belongs to this Mac's single archive worker.
                tmp.replace(destination)
            finally:
                tmp.unlink(missing_ok=True)
    if not filecmp.cmp(source, destination, shallow=False):
        raise OSError('archive differs from local recording')
    with tempfile.TemporaryDirectory(dir=source.parent) as folder:
        link = Path(folder)/'audio'
        link.symlink_to(destination)
        link.replace(source)


def when_low():
    root = lifelog.AUDIO_ROOT
    mount = Path.home()/'.dan'/'mnt'/'nas'
    if not root.exists() or shutil.disk_usage(root).free >= 30 * GIB or not mount.is_mount():
        return
    archive = mount/'dan-lifelog'/'mac-audio'
    for day in sorted(root.glob('20??-??-??')):
        for source in sorted(day.glob('*.ogg')):
            if (source.is_symlink() or source.stat().st_mtime > time.time() - 30 * 86400
                    or not source.with_suffix('.json').is_file()):
                continue
            if shutil.disk_usage(root).free >= 35 * GIB:
                return
            move_one(source, archive/day.name/source.name)
