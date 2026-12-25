"""Make one asset's watching copy: make_view_copy.py <room_id> <asset_id> (started by editor_media.start_view_copy)."""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api import production_asset_routes as routes  # noqa: E402


def main(room_id: str, asset_id: str) -> int:
    if hasattr(os, "nice"):
        os.nice(10)  # never slow the owner's playback or an export
    try:
        routes._make_view_copy(room_id, asset_id)
    except Exception as exc:  # noqa: BLE001
        print(exc, file=sys.stderr)
        routes._update_asset(room_id, asset_id, {"view_error_at": time.time()})
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2]))
