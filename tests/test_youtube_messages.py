"""An offline phone check. No request to YouTube, no personal device in tests."""

import asyncio
from types import SimpleNamespace
from app.services import youtube_messages as ym
from unittest.mock import AsyncMock
import pytest
from playwright.async_api import async_playwright
from app.agent.v2.tools import _execute_browser_tool_impl as act
from tests.test_browser_plan import PageAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "お客様の YouTube 確認コードは 168402 です",
        "Your YouTube verification code is 168402.",
    ],
)
async def test_verify_uses_fresh_visible_message_once(monkeypatch, message):
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(args=["--mute-audio"])
        page = await browser.new_page()
        url = "https://www.youtube.com/verify"
        await page.route(
            "**/*",
            lambda r: r.fulfill(
                content_type="text/html",
                body="""
        <input type="tel" value="00000000000">
        <button id="go" onclick="document.body.innerHTML='<input id=code maxlength=6>'">Get code</button>""",
            ),
        )
        await page.goto(url)
        proxy = PageAdapter(page)
        monkeypatch.setattr(
            "app.tools.browser.get_executor_page", AsyncMock(return_value=proxy)
        )
        fake = AsyncMock()

        async def no_sms(**kw):
            await asyncio.sleep(kw["timeout_seconds"])

        fake.wait_for_otp.side_effect = no_sms
        fake.get_apk_otp_device_status.return_value = {}
        monkeypatch.setattr("app.services.otp_service.get_otp_service", lambda: fake)
        monkeypatch.setattr("app.services.work_locks.current_owner", lambda: "")
        visible = iter(["お客様の YouTube 確認コードは 102030 です", message])

        def parts(*args):
            return [
                ("conversation_name", "Google"),
                ("conversation_snippet", next(visible, message)),
                ("conversation_timestamp", "今"),
            ]

        monkeypatch.setattr(ym.phone_control, "foreground_parts", parts)
        await proxy.get_interactive_elements()
        ref = "@" + await page.get_attribute("#go", "data-dan-ref")
        await act("click", dict(ref=ref, youtube_phone_serial="demo"))
        await proxy.get_interactive_elements()
        ref = "@" + await page.get_attribute("#code", "data-dan-ref")
        result = await act(
            "wait_for_otp_from_app", dict(ref=ref, source="sms", timeout_seconds=1)
        )
        assert await page.input_value("#code") == "168402"
        assert result["success"] and "168402" not in str(result)
        await page.fill("#code", "")
        again = await act(
            "wait_for_otp_from_app", dict(ref=ref, source="sms", timeout_seconds=1)
        )
        assert not again["success"] and await page.input_value("#code") == ""
        assert "resend" not in again["error"]
        await browser.close()


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com.evil.test/verify",
        "http://youtube.com/verify",
        "https://youtube.com/watch",
        "https://youtube.com:1234/verify",
    ],
)
def test_only_youtube_verification(url):
    assert not ym.verify_url(url)


@pytest.mark.parametrize(
    "text",
    [
        "G-168402 が Google の確認コードです。",
        "YouTube 168402",
        "お客様の YouTube 確認コードは 1684025 です",
        "Your YouTube verification code is 168402. https://example.org",
    ],
)
def test_unrelated(text):
    assert ym.youtube_code(text) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["same", "old", "other_contact", "hidden", "switched", "disabled", "ordinary_sms"],
)
async def test_unchanged_and_unavailable(monkeypatch, case):
    serial = None if case == "disabled" else "demo"
    page = SimpleNamespace(
        url="https://www.youtube.com/verify", evaluate=AsyncMock(return_value=True)
    )
    url = page.url
    monkeypatch.setattr("app.services.work_locks.current_owner", lambda: "")
    old = [
        ("conversation_name", "Google"),
        ("conversation_snippet", "YouTube の確認コードは102030です"),
    ]
    parts = old
    monkeypatch.setattr(ym.phone_control, "foreground_parts", lambda *args: parts)
    await ym.prepare(page, serial)
    if case == "other_contact":
        parts = [
            ("conversation_name", "Someone"),
            ("conversation_snippet", "YouTube の確認コードは168402です"),
        ]
    if case == "old":
        parts = [
            ("conversation_name", "Google"),
            ("conversation_snippet", "YouTube の確認コードは168402です"),
            ("conversation_timestamp", "昨日"),
        ]
    if case == "switched":
        page.url = "https://other.example/"
    if case in ("hidden", "ordinary_sms"):
        parts = None
    expected = "975310" if case == "ordinary_sms" else None
    assert await ym.wait(page, url, asyncio.sleep(0.1, result=expected), 1) == expected
    assert ym._attempt is None


@pytest.mark.asyncio
async def test_no_request_when_selected_phone_is_missing(monkeypatch):
    page = AsyncMock()
    page.url = "https://www.youtube.com/verify"
    page.evaluate.return_value = True
    monkeypatch.setattr(
        "app.tools.browser.get_executor_page", AsyncMock(return_value=page)
    )
    monkeypatch.setattr("app.services.work_locks.current_owner", lambda: "")
    monkeypatch.setattr(ym.phone_control, "foreground_parts", lambda *args: None)
    result = await act("click", dict(ref="@e1", youtube_phone_serial="demo"))
    assert result["dispatched"] is False
    page.guarded_click.assert_not_called()
