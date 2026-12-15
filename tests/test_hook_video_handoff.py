import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import hook_video_feedback_gate as gate


def test_future_video_check_is_not_handoff():
    assert not gate.is_handoff("指示が本当に減ったかは、次の動画で回数を見て確かめます。")
    assert not gate.is_handoff("書き出しが5分を切りました。")


def test_real_handoff_still_detected():
    assert gate.is_handoff("初稿ができました。見てください。")
    assert gate.is_handoff("動画を直しました。左の画面で見てください。")
    assert gate.is_handoff("粗編集が仕上がりました。")
    assert gate.is_handoff("タイムラインに入れました。")
