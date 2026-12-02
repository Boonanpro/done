"""Inspect exactly what the owner can open and what SMTP would deliver after approval."""
import email
from email import policy
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api import file_routes
from app.services import email_send, inquiry_notify
from app.services.outbound_message_service import OutboundMessageService


def proposed_card(sources, account):
    db = MagicMock()
    query = db.table.return_value
    query.insert.side_effect = lambda params: MagicMock(
        execute=lambda: MagicMock(data=[dict(params, id="sample", updated_at="today")])
    )
    svc = OutboundMessageService(db)
    svc._post_room_message = MagicMock()
    card = svc.create_draft(user_id="owner", room_id="test", channel="email",
                            to="nobody@example.invalid", subject="資料", body="本文",
                            attachments=sources, from_account=account)
    svc._claim_for_send = MagicMock()
    svc._finalize_sent = MagicMock()
    svc.get = MagicMock(return_value=card)
    return svc, card


@pytest.mark.parametrize("account", ["gmail", "gmail2"])
@pytest.mark.asyncio
async def test_approved_attachments_reach_smtp(tmp_path, monkeypatch, account):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(file_routes, "UPLOAD_DIR", uploads)
    original = tmp_path / "申告書.pdf"
    original.write_bytes(b"%PDF-SAMPLE")
    (uploads / "memo.txt").write_bytes(b"other")
    svc, card = proposed_card([str(original), "/api/v1/files/memo.txt"], account)
    svc._post_room_message.assert_called_once()
    files = card["action_data"]["attachments"]
    expected = [(original.name, original.read_bytes()), ("memo.txt", b"other")]
    original.write_bytes(b"later edit")
    for record, (_, data) in zip(files, expected, strict=True):
        preview = await file_routes.get_file(record["url"].split("/")[-1])
        assert Path(preview.path).read_bytes() == data

    smtp = MagicMock()
    monkeypatch.setattr(email_send.smtplib, "SMTP_SSL", smtp)
    for prefix in ("GMAIL", "GMAIL2"):
        monkeypatch.setattr(inquiry_notify.settings, prefix + "_ADDRESS", "from@example.invalid")
        monkeypatch.setattr(inquiry_notify.settings, prefix + "_APP_PASSWORD", "fake")
    monkeypatch.setattr("app.services.external_message_routing.get_external_message_routing_service",
                        lambda: MagicMock(record_outbound=AsyncMock(return_value={})))
    await svc.send("sample", "owner", sent_by="user")
    send = smtp.return_value.__enter__.return_value.sendmail
    send.assert_called_once()
    msg = email.message_from_string(send.call_args.args[2], policy=policy.default)
    assert [(p.get_filename(), p.get_payload(decode=True)) for p in msg.iter_attachments()] == expected
    assert msg["Subject"] == "資料"


@pytest.mark.asyncio
async def test_changed_preview_is_rejected_before_claim(tmp_path, monkeypatch):
    monkeypatch.setattr(file_routes, "UPLOAD_DIR", tmp_path)
    source = tmp_path / "表.pdf"
    source.write_bytes(b"%PDF-original")
    svc, card = proposed_card([str(source)], "gmail")
    snapshot = card["action_data"]["attachments"][0]["url"].split("/")[-1]
    (tmp_path / snapshot).write_bytes(b"%PDF-different")
    with pytest.raises(ValueError, match="変わって"):
        await svc.send("sample", "owner", sent_by="user")
    svc._claim_for_send.assert_not_called()
