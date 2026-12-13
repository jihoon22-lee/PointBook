"""Phase 3 (P2) 회귀 검증: Strict CSP/보안 헤더, 본문 한도/비밀번호 제한, LIKE 이스케이프, 팀/초안/이관 검증."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path

import pytest

from app import main as main_module
from app.config import Settings
from app.models import LedgerState
from app.services.ledger_import import LedgerImportError, _money
from tests.factories import make_person


def test_security_headers_include_strict_csp_permissions_policy_and_conditional_hsts(
    client, monkeypatch
):
    resp = client.get("/login")
    assert resp.status_code == 200
    csp = resp.headers.get("content-security-policy", "")
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert resp.headers.get("permissions-policy") == "camera=(), microphone=(), geolocation=()"
    assert "strict-transport-security" not in resp.headers

    # 인라인 onchange 속성이 제거되어 Strict CSP와 양립한다.
    for path in ("app/templates/dashboard.html", "app/templates/people.html"):
        assert "onchange=" not in Path(path).read_text(encoding="utf-8")

    # COOKIE_SECURE=true면 HSTS 헤더를 발행한다.
    monkeypatch.setattr(main_module, "get_settings", lambda: Settings(cookie_secure=True))
    secure_app = main_module.create_app()
    from fastapi.testclient import TestClient

    with TestClient(secure_app) as secure_client:
        sec_resp = secure_client.get("/login")
        assert "max-age=31536000" in sec_resp.headers.get("strict-transport-security", "")


def test_auth_body_limit_and_settings_password_rate_limit_and_whitespace(auth_client, client):
    # /login 64KB 초과 본문 즉시 413 차단
    oversized = auth_client.raw_request(
        "POST",
        "/login",
        content=b"a=" + b"x" * (70 * 1024),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert oversized.status_code == 413

    # 공백만 있는 비밀번호 거부
    blank_pw = auth_client.post(
        "/settings",
        data={
            "current_password": Settings().admin_password,
            "new_password": "        ",
            "confirm_password": "        ",
        },
    )
    assert blank_pw.status_code == 400

    # /settings 현재 비밀번호 오입력 반복 시 429 잠금
    for _ in range(5):
        bad = auth_client.post(
            "/settings",
            data={
                "current_password": "wrong-password",
                "new_password": "new-valid-password",
                "confirm_password": "new-valid-password",
            },
        )
        assert bad.status_code == 400
    locked = auth_client.post(
        "/settings",
        data={
            "current_password": "wrong-password",
            "new_password": "new-valid-password",
            "confirm_password": "new-valid-password",
        },
    )
    assert locked.status_code == 429


def test_people_search_escapes_sql_like_wildcards(auth_client, db):
    make_person(db, personal_no="1001", name="김합성", point_no="00010001")
    make_person(db, personal_no="1002", name="박100%대원", point_no="00010002")
    resp = auth_client.get("/people", params={"q": "%"})
    assert resp.status_code == 200
    assert "박100%대원" in resp.text
    assert "김합성" not in resp.text


def test_team_length_limit_and_ledger_version_bump(auth_client, db):
    before = db.get(LedgerState, 1)
    assert before is not None
    v0 = before.version

    too_long = auth_client.post("/teams", data={"name": "팀" * 51, "color": "#4a7dbd"})
    assert too_long.status_code == 400

    ok = auth_client.post(
        "/teams", data={"name": "정상팀", "color": "#4a7dbd"}, follow_redirects=False
    )
    assert ok.status_code == 303
    db.expire_all()
    after = db.get(LedgerState, 1)
    assert after is not None and after.version == v0 + 1


def test_draft_open_uses_status_notice_and_delete_error_preserves_entries(auth_client, db):
    make_person(db, personal_no="4001", name="최초안", grade="", point_no="00040001")
    review = auth_client.post(
        "/monthly/review",
        data={
            "month": "2026-09",
            "point_no_0": "00040001",
            "personal_no_0": "4001",
            "name_0": "최초안",
            "team_0": "",
            "grade_0": "",
            "amount_0": "50000",
            "carry_0": "0",
            "account_type_0": "person",
        },
        follow_redirects=True,
    )
    assert review.status_code == 200
    assert 'class="alert alert-success" role="status">저장된 입력을 복구했습니다.' in review.text
    assert 'class="alert alert-error" role="alert">저장된 입력을 복구했습니다.' not in review.text

    # 존재하지 않는 초안 열기 오류 시에도 기존 진행 중 초안이 목록에 계속 표시된다.
    missing = auth_client.get("/drafts/nonexistent-draft-id")
    assert missing.status_code == 404
    assert "2026-09" in missing.text
    assert "진행 중인 초안이 없습니다." not in missing.text


@pytest.mark.parametrize("bad_value", [-1, -100.0, float("nan"), float("inf"), float("-inf")])
def test_ledger_import_money_rejects_negative_and_non_finite(bad_value):
    with pytest.raises(LedgerImportError):
        _money(bad_value, "F2")
    assert math.isfinite(0)


def test_compose_common_rejects_root_uid():
    result = subprocess.run(
        ["bash", "-c", "POINTBOOK_UID=0 source scripts/compose-common.sh"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "UID/GID 0" in result.stderr


def test_streaming_size_limit_handles_forged_and_malformed_content_length(client):
    import asyncio

    asgi_app = main_module.create_app()

    async def call_asgi(headers: list[tuple[bytes, bytes]], chunks: list[bytes]) -> int:
        status = 0
        idx = 0

        async def receive():
            nonlocal idx
            if idx < len(chunks):
                body = chunks[idx]
                idx += 1
                return {"type": "http.request", "body": body, "more_body": idx < len(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/login",
            "raw_path": b"/login",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        await asgi_app(scope, receive, send)
        return status

    # 위조된 작은 Content-Length로 64KB 초과 스트림 전송 시 BaseHTTPMiddleware ExceptionGroup을 잡아 413 반환
    forged_status = asyncio.run(
        call_asgi(
            [(b"content-length", b"10"), (b"content-type", b"application/x-www-form-urlencoded")],
            [b"a=" + b"x" * (40 * 1024), b"y" * (40 * 1024)],
        )
    )
    assert forged_status == 413

    # 비정수 Content-Length도 413으로 차단
    malformed_status = asyncio.run(
        call_asgi(
            [(b"content-length", b"abc"), (b"content-type", b"application/x-www-form-urlencoded")],
            [b"a=" + b"x" * (70 * 1024)],
        )
    )
    assert malformed_status == 413
