"""Security contract checks for Android/mobile integration."""

import pytest

from app.config import settings
from app.middleware.rate_limit import _LOGIN_PATHS


def test_qr_login_routes_are_login_rate_limited() -> None:
    assert "/api/auth/qr-login/create" in _LOGIN_PATHS
    assert "/api/auth/qr-login/redeem" in _LOGIN_PATHS
    assert "/api/auth/device-unlock/redeem" in _LOGIN_PATHS


def test_qr_login_session_ttl_is_bounded_to_30_90_days() -> None:
    # 30 days = 43_200 min, 90 days = 129_600 min
    assert 43_200 <= settings.qr_login_session_ttl_minutes <= 129_600


@pytest.mark.asyncio
async def test_download_apk_returns_android_mime_and_attachment(
    client, tmp_path, monkeypatch
) -> None:
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    apk_file = tmp_path / "AI-DOCS_1.0.99.apk"
    apk_file.write_bytes(b"PK\x03\x04fake-apk-bytes")
    monkeypatch.setattr(settings, "releases_dir", str(tmp_path))

    test_app = create_app()
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as c:
        r = await c.get("/download/AI-DOCS_1.0.99.apk")
        assert r.status_code == 200
        assert r.headers["content-type"] == "application/vnd.android.package-archive"
        assert "AI-DOCS_1.0.99.apk" in r.headers.get("content-disposition", "")
        assert r.content == b"PK\x03\x04fake-apk-bytes"

        # Traversal must be rejected
        bad = await c.get("/download/../etc/passwd")
        assert bad.status_code == 404
