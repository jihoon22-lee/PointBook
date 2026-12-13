"""Phase 4 (P3) 회귀·경계 검증: 접근성·설정 경고 및 integrity/drafts/ledger/db 경계 커버리지."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from app import db as db_module
from app.config import Settings
from app.models import AdminUser, BalanceAdjustment, BalanceRecord, LedgerOperation, MonthlyDraft
from app.services import drafts as drafts_service
from app.services import integrity as integrity_service
from app.services.balance import create_monthly_snapshot
from app.services.ledger import LedgerConflict
from app.services.parsing import RawRequestRow
from tests.factories import make_person


def test_openai_provider_missing_key_security_warning():
    missing = Settings(
        app_env="production",
        admin_password="strong-password-1234",
        secret_key="x" * 40,
        ai_provider="openai",
        openai_api_key="",
    )
    assert any("OPENAI_API_KEY" in msg for msg in missing.security_warnings())

    configured = Settings(
        app_env="production",
        admin_password="strong-password-1234",
        secret_key="x" * 40,
        ai_provider="openai",
        openai_api_key="sk-test-key",
    )
    assert not any("OPENAI_API_KEY" in msg for msg in configured.security_warnings())


def test_accessibility_aria_attributes_and_contrast_css(auth_client, client):
    people = auth_client.get("/people")
    assert people.status_code == 200
    assert 'aria-label="주 메뉴"' in people.text
    assert 'href="/people" class="active" aria-current="page"' in people.text

    bad_login = client.post(
        "/login",
        data={
            "csrf_token": _csrf(client, "/login"),
            "username": "nobody",
            "password": "wrong-password",
        },
    )
    assert bad_login.status_code == 400
    assert 'class="alert alert-error" role="alert"' in bad_login.text

    integrity = auth_client.get("/ledger/integrity")
    assert integrity.status_code == 200
    assert 'class="alert alert-success" role="status"' in integrity.text

    css = Path("app/static/css/style.css").read_text(encoding="utf-8")
    assert ".badge-active { background: #15803d; }" in css
    assert ".badge-inactive { background: #525c68; }" in css
    assert "body:has(.login-wrap) .footer { color: #cbd5e1; }" in css
    assert ":focus-visible" in css


def _csrf(client, path: str) -> str:
    import re

    resp = client.get(path)
    match = re.search(r'name="csrf_token" value="([^"]+)"', resp.text)
    assert match is not None
    return match.group(1)


def test_integrity_blocking_detection_repair_plan_and_preserve_cleanup(client, db, monkeypatch):
    assert integrity_service.person_label(None, 99) == "연결 인원 없음(#99)"

    # 정상 장부에서는 복구 대상 없음 오류
    with pytest.raises(ValueError, match="복구 대상이 없습니다"):
        integrity_service.repair_plan(db, reason="검사", request_key=uuid.uuid4().hex)

    person = make_person(db, personal_no="5001", name="김정합", point_no="00050001")
    rec = BalanceRecord(
        person_id=person.id,
        carry_balance=1000,
        amount=2000,
        usage=0,
        total=3000,
        profile_data='["not-a-dict"]',
    )
    create_monthly_snapshot(db, "2026-06", [rec], commit=True)

    # 잘못된 profile_data JSON과 잘못된 BalanceAdjustment 월 형식을 blocking으로 탐지
    op = LedgerOperation(
        request_key=uuid.uuid4().hex,
        kind="adjustment",
        payload_hash="a" * 64,
        reason="테스트",
        detail_json="{}",
        result_url="/ledger",
    )
    db.add(op)
    db.flush()
    db.add(
        BalanceAdjustment(
            person_id=person.id,
            month="bad-mon",
            total=1000,
            profile_data="{}",
            operation_id=op.id,
        )
    )
    db.commit()

    report = integrity_service.inspect_ledger(db)
    assert len(report.blocking) >= 2
    with pytest.raises(ValueError, match="자동 계산 복구 대상이 아닙니다"):
        integrity_service.repair_plan(
            db, reason="복구", request_key=uuid.uuid4().hex, report=report
        )

    # preserve_before_repair 실패 시 사본 파일 정리
    def boom_copy(src: Path, dst: Path) -> None:
        dst.write_bytes(b"corrupt")
        raise RuntimeError("disk error")

    monkeypatch.setattr(integrity_service, "copy_database", boom_copy)
    with pytest.raises(RuntimeError, match="disk error"):
        integrity_service.preserve_before_repair()
    preserved_dir = db_module.current_database_path().parent / "repair-preserved"
    assert not list(preserved_dir.glob("before-repair-*.db"))


def test_integrity_apply_repair_conflicts(client, db, monkeypatch):
    person = make_person(db, personal_no="5002", name="박복구", point_no="00050002")
    person.current_carry_balance = 1000
    person.current_amount = 2000
    rec = BalanceRecord(
        person_id=person.id,
        carry_balance=1000,
        amount=2000,
        usage=0,
        total=9999,  # 잘못된 계산값
    )
    create_monthly_snapshot(db, "2026-07", [rec], commit=True)

    plan = integrity_service.repair_plan(db, reason="계산 복구", request_key=uuid.uuid4().hex)
    with pytest.raises(LedgerConflict):
        integrity_service.apply_repair(db, plan, "invalid-token", actor_id=1)

    # 레코드/인원이 사라진 상태면 LedgerConflict 발생
    monkeypatch.setattr(integrity_service, "preserve_before_repair", lambda: Path("/tmp/none"))
    monkeypatch.setattr(integrity_service, "matches_plan", lambda _t, _p: True)
    plan_missing_rec = integrity_service.LedgerPlan(
        kind="repair",
        request_key=uuid.uuid4().hex,
        payload={"reason": "테스트", "scope": "calculated_fields"},
        base_version=plan.base_version,
        changes=[{"record_id": 999999, "person_id": person.id, "before": {}, "after": {}}],
    )
    with pytest.raises(LedgerConflict, match="복구 대상이 변경되었습니다"):
        integrity_service.apply_repair(db, plan_missing_rec, "ok", actor_id=1)
    db.rollback()

    plan_missing_person = integrity_service.LedgerPlan(
        kind="repair",
        request_key=uuid.uuid4().hex,
        payload={"reason": "테스트", "scope": "calculated_fields"},
        base_version=plan.base_version,
        changes=[],
        current_changes=[{"person_id": 999999, "before": {}, "after": {}}],
    )
    with pytest.raises(LedgerConflict, match="현재 잔액 복구 대상이 변경되었습니다"):
        integrity_service.apply_repair(db, plan_missing_person, "ok", actor_id=1)
    db.rollback()


def test_drafts_service_boundaries_and_cleanup_loop(client, db, monkeypatch):
    with pytest.raises(drafts_service.DraftError, match="입력 출처"):
        drafts_service.draft_payload("2026-08", [], source="invalid")
    with pytest.raises(drafts_service.DraftError, match="월·행 수"):
        drafts_service.draft_payload("2" * 21, [])

    monkeypatch.setattr(drafts_service, "MAX_DRAFT_BYTES", 64)
    with pytest.raises(drafts_service.DraftError, match="저장 한도"):
        drafts_service.draft_payload("2026-08", [RawRequestRow(name="김한도", amount="1000")])
    monkeypatch.setattr(drafts_service, "MAX_DRAFT_BYTES", 16 * 1024 * 1024)

    admin = db.query(AdminUser).first()
    assert admin is not None
    key = uuid.uuid4().hex
    payload = drafts_service.draft_payload(
        "2026-08",
        [RawRequestRow(name="김초안", personal_no="1111", amount="1000")],
        source="manual",
    )
    first = drafts_service.save_draft(db, owner_id=admin.id, payload=payload, request_key=key)
    # 동일 request_key + 동일 payload 재전송은 기존 초안 반환
    same = drafts_service.save_draft(db, owner_id=admin.id, payload=payload, request_key=key)
    assert same.id == first.id

    # 동일 request_key + 다른 payload는 409 충돌
    different = drafts_service.draft_payload(
        "2026-08",
        [RawRequestRow(name="김변경", personal_no="1111", amount="2000")],
        source="manual",
    )
    with pytest.raises(drafts_service.DraftError) as exc_info:
        drafts_service.save_draft(db, owner_id=admin.id, payload=different, request_key=key)
    assert exc_info.value.status == 409

    # 비이미지 초안은 명단 재대조 거부
    with pytest.raises(drafts_service.DraftError, match="다시 대조할 명단 원문이 없습니다"):
        drafts_service.recover_draft_roster(
            db,
            owner_id=admin.id,
            request_key=key,
            draft_id=first.id,
            version=str(first.version),
        )

    # 확정된 초안은 삭제 거부
    draft_row = db.get(MonthlyDraft, first.id)
    assert draft_row is not None
    draft_row.status = "confirmed"
    db.commit()
    with pytest.raises(drafts_service.DraftError, match="초안 삭제 대상이 아닙니다"):
        drafts_service.delete_draft(
            db, draft_id=first.id, owner_id=admin.id, version=str(draft_row.version)
        )

    # cleanup_loop: clean_expired 예외 후 다음 주기로 계속 진행하고 CancelledError로 종료
    calls = {"sleep": 0, "clean": 0}

    async def fake_sleep(_seconds: float) -> None:
        calls["sleep"] += 1
        if calls["sleep"] >= 2:
            raise asyncio.CancelledError

    def failing_clean() -> None:
        calls["clean"] += 1
        raise RuntimeError("transient error")

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(drafts_service, "clean_expired", failing_clean)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(drafts_service.cleanup_loop())
    assert calls["clean"] == 1


def test_ledger_router_missing_targets_and_repair_error_paths(auth_client, db, monkeypatch):
    from app.routers import ledger as ledger_router

    assert (
        auth_client.get("/ledger/operations/no-such-key", follow_redirects=False).status_code == 303
    )
    assert auth_client.get("/ledger/correct/999999", follow_redirects=False).status_code == 303
    assert auth_client.get("/ledger/adjust/999999", follow_redirects=False).status_code == 303

    missing_preview = auth_client.post(
        "/ledger/correct/999999/preview",
        data={
            "month": "2026-08",
            "carry": "0",
            "amount": "1000",
            "note": "",
            "reason": "테스트",
            "request_key": uuid.uuid4().hex,
        },
    )
    assert missing_preview.status_code == 404

    # 건강한 DB에서 복구 미리보기/반영 시 400
    bad_preview = auth_client.post(
        "/ledger/repair/preview",
        data={"reason": "테스트", "request_key": uuid.uuid4().hex},
    )
    assert bad_preview.status_code == 400

    bad_apply = auth_client.post(
        "/ledger/repair/apply",
        data={"reason": "테스트", "request_key": uuid.uuid4().hex, "plan_token": "x"},
    )
    assert bad_apply.status_code == 400

    # LedgerConflict -> 409, 예상 외 Exception -> 500
    def raise_conflict(*_a, **_kw):
        raise LedgerConflict("충돌")

    def raise_unexpected(*_a, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(ledger_router, "repair_plan", raise_conflict)
    assert (
        auth_client.post(
            "/ledger/repair/preview",
            data={"reason": "테스트", "request_key": uuid.uuid4().hex},
        ).status_code
        == 409
    )
    assert (
        auth_client.post(
            "/ledger/repair/apply",
            data={"reason": "테스트", "request_key": uuid.uuid4().hex, "plan_token": "x"},
        ).status_code
        == 409
    )

    monkeypatch.setattr(ledger_router, "repair_plan", raise_unexpected)
    assert (
        auth_client.post(
            "/ledger/repair/apply",
            data={"reason": "테스트", "request_key": uuid.uuid4().hex, "plan_token": "x"},
        ).status_code
        == 500
    )


def test_db_schema_validation_errors(tmp_path):
    empty_engine = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    try:
        with pytest.raises(RuntimeError, match="필수 DB 테이블이 없습니다"):
            db_module.validate_schema(empty_engine)
    finally:
        empty_engine.dispose()

    broken_engine = create_engine(f"sqlite:///{tmp_path / 'broken.db'}")
    try:
        db_module.run_migrations(broken_engine)
        with broken_engine.begin() as conn:
            conn.execute(text("ALTER TABLE teams ADD COLUMN unexpected_col TEXT"))
        with pytest.raises(RuntimeError, match="컬럼이 현재 스키마와 일치하지 않습니다"):
            db_module.validate_schema(broken_engine)
    finally:
        broken_engine.dispose()

    bad_type_engine = create_engine(f"sqlite:///{tmp_path / 'bad_type.db'}")
    try:
        db_module.run_migrations(bad_type_engine)
        with bad_type_engine.begin() as conn:
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(text("DROP TABLE ledger_state"))
            conn.execute(
                text("CREATE TABLE ledger_state (id INTEGER PRIMARY KEY, version TEXT NOT NULL)")
            )
        with pytest.raises(RuntimeError, match="컬럼 타입·NULL 계약이 일치하지 않습니다"):
            db_module.validate_schema(bad_type_engine)
        with bad_type_engine.begin() as conn:
            conn.execute(text("DROP TABLE ledger_state"))
            conn.execute(
                text("CREATE TABLE ledger_state (id INTEGER NOT NULL, version INTEGER NOT NULL)")
            )
        with pytest.raises(RuntimeError, match="기본키가 일치하지 않습니다"):
            db_module.validate_schema(bad_type_engine)
        with bad_type_engine.begin() as conn:
            conn.execute(text("DROP TABLE ledger_state"))
            conn.execute(
                text(
                    "CREATE TABLE ledger_state (id INTEGER NOT NULL PRIMARY KEY, version INTEGER NOT NULL)"
                )
            )
        with pytest.raises(RuntimeError, match="도메인 제약이 일치하지 않습니다"):
            db_module.validate_schema(bad_type_engine)
    finally:
        bad_type_engine.dispose()
