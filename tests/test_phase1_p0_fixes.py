"""Phase 1 (P0) 회귀 검증: CRLF 검수 토큰, 배지 가시성, 백업 프루닝, 비동기 스레드 오프로드, .env 격리."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from app.config import Settings
from app.models import MonthlyDraft
from app.services import backup as backup_service
from app.services import drafts as drafts_service
from app.services.import_notes import EVIDENCE_MARKER, join_notices, split_notice
from app.services.parsing import RawRequestRow
from tests.factories import make_person
from tests.monthly_helpers import review_fields
from tests.test_backup import make_database


def test_crlf_hidden_notice_and_warning_keep_review_token_and_confirm(auth_client, db):
    """브라우저가 hidden input의 LF를 CRLF로 변환해 전송해도 자동저장·확정이 성공한다."""
    make_person(db, personal_no="1001", name="김합성", grade="", point_no="00012345")
    notice = join_notices(
        "개인번호 명단 대조: 1명 미사용",
        "개인번호 명단 대조: 1명 미사용" + EVIDENCE_MARKER + '[{"name":"이명단"}]',
    )
    warning = "이름 재확인 안내\n원본을 대조하세요."
    assert "\n" in notice and "\n" in warning

    review = auth_client.post(
        "/monthly/review",
        data={
            "month": "2026-09",
            "point_no_0": "00012345",
            "personal_no_0": "1001",
            "name_0": "김합성",
            "team_0": "",
            "grade_0": "",
            "amount_0": "50000",
            "carry_0": "10000",
            "account_type_0": "person",
            "source_warning_0": warning,
            "import_notice": notice,
        },
        follow_redirects=True,
    )
    assert review.status_code == 200
    fields = review_fields(review)
    assert fields["review_token"]
    # 브라우저 FormData 규칙대로 모든 LF를 CRLF로 변환해 전송한다.
    crlf_fields = {
        **fields,
        "import_notice": notice.replace("\n", "\r\n"),
        "source_warning_0": warning.replace("\n", "\r\n"),
        "carry_0": "10000",
    }
    saved = auth_client.post("/drafts/save", data=crlf_fields)
    assert saved.status_code == 200, saved.text
    saved_body = saved.json()
    assert saved_body["draft_review_state"] == "reviewed"

    draft = db.get(MonthlyDraft, saved_body["draft_id"])
    assert draft is not None
    stored = json.loads(draft.payload_json)
    assert "\r" not in stored["import_notice"]
    assert "\r" not in stored["rows"][0]["source_warning"]

    confirmed = auth_client.post(
        "/monthly/confirm",
        data={
            **crlf_fields,
            "draft_id": saved_body["draft_id"],
            "draft_version": str(saved_body["draft_version"]),
            "request_key": saved_body["request_key"],
            "ack_warnings": "yes",
        },
        follow_redirects=False,
    )
    assert confirmed.status_code == 303
    assert confirmed.headers["location"].startswith("/monthly?done=1")


def test_raw_row_and_split_notice_normalize_crlf_and_cr():
    row = RawRequestRow(
        note="첫줄\r\n\r\n셋째줄\r넷째줄",
        source_warning="경고1\r\n경고2\r경고3",
        source_issue="오류1\r\n오류2",
    )
    assert row.note == "첫줄\n\n셋째줄\n넷째줄"
    assert row.source_warning == "경고1\n경고2\n경고3"
    assert row.source_issue == "오류1\n오류2"
    summary, evidence = split_notice("요약\r\n사진 대조 원문: [1]\r\n[2]")
    assert summary == "요약"
    assert evidence == "[1]\n[2]"


def test_default_badge_has_visible_background():
    css = Path("app/static/css/style.css").read_text(encoding="utf-8")
    match = re.search(r"\.badge\s*\{([^}]+)\}", css)
    assert match is not None
    body = match.group(1)
    assert "background:" in body
    assert "color: #fff" in body


def test_backup_prune_short_circuits_within_keep_and_preserves_corrupt_files(tmp_path, monkeypatch):
    source = tmp_path / "pointbook.db"
    make_database(source)
    directory = tmp_path / "backups"
    calls: list[Path] = []
    original = backup_service._is_owned_verified_backup

    def spy(path: Path, owner: str) -> bool:
        calls.append(path)
        return original(path, owner)

    monkeypatch.setattr(backup_service, "_is_owned_verified_backup", spy)
    first = backup_service.backup_database(source=source, directory=directory, keep=3)
    second = backup_service.backup_database(source=source, directory=directory, keep=3)
    third = backup_service.backup_database(source=source, directory=directory, keep=3)
    assert first and second and third
    # keep=3 이하에서는 기존 백업 재검증을 전혀 실행하지 않는다.
    assert calls == []

    # 4번째 백업 시 방금 검증한 fourth는 건너뛰고 기존 3개만 SHA-256 검증한 뒤 가장 오래된 first를 정리한다.
    fourth = backup_service.backup_database(source=source, directory=directory, keep=3)
    assert fourth and fourth.exists()
    assert not first.exists()
    assert second.exists() and third.exists()
    assert fourth not in calls
    assert len(calls) == 3

    # 손상된 DB 파일은 SHA-256 불일치로 검증 목록에서 제외되고 삭제되지 않는다.
    with closing(sqlite3.connect(second)) as conn, conn:
        conn.execute("UPDATE balance_records SET total=999")
    fifth = backup_service.backup_database(source=source, directory=directory, keep=3)
    assert fifth and fifth.exists()
    assert second.exists() and third.exists() and fourth.exists()


def test_async_draft_save_and_confirm_run_db_work_off_event_loop(auth_client, db, monkeypatch):
    """async def 쓰기 라우트의 동기 DB/백업 작업이 이벤트 루프 스레드가 아닌 워커 스레드에서 실행된다."""
    make_person(db, personal_no="2001", name="박합성", grade="", point_no="00023456")
    threads: dict[str, int] = {}
    orig_save = drafts_service.save_draft
    orig_backup = backup_service.backup_database

    def wrapped_save(*args, **kwargs):
        threads["save_worker"] = threading.get_ident()
        return orig_save(*args, **kwargs)

    def wrapped_backup(*args, **kwargs):
        threads["confirm_backup_worker"] = threading.get_ident()
        return orig_backup(*args, **kwargs)

    import app.routers.monthly as monthly_router

    orig_monthly_form = monthly_router.monthly_form

    async def capture_confirm_loop(request):
        threads["confirm_loop"] = threading.get_ident()
        return await orig_monthly_form(request)

    monkeypatch.setattr("app.routers.drafts.save_draft", wrapped_save)
    monkeypatch.setattr("app.routers.monthly.backup_database", wrapped_backup)
    monkeypatch.setattr("app.routers.monthly.monthly_form", capture_confirm_loop)

    review = auth_client.post(
        "/monthly/review",
        data={
            "month": "2026-09",
            "point_no_0": "00023456",
            "personal_no_0": "2001",
            "name_0": "박합성",
            "team_0": "",
            "grade_0": "",
            "amount_0": "50000",
            "carry_0": "1000",
            "account_type_0": "person",
        },
        follow_redirects=True,
    )
    fields = review_fields(review)
    saved = auth_client.post("/drafts/save", data={**fields, "carry_0": "2000"})
    assert saved.status_code == 200
    saved_body = saved.json()

    confirmed = auth_client.post(
        "/monthly/confirm",
        data={
            **fields,
            "carry_0": "2000",
            "draft_id": saved_body["draft_id"],
            "draft_version": str(saved_body["draft_version"]),
            "request_key": saved_body["request_key"],
            "ack_warnings": "yes",
        },
        follow_redirects=False,
    )
    assert confirmed.status_code == 303
    assert "confirm_loop" in threads
    assert "save_worker" in threads
    assert "confirm_backup_worker" in threads
    assert threads["save_worker"] != threads["confirm_loop"]
    assert threads["confirm_backup_worker"] != threads["confirm_loop"]


def test_settings_direct_instantiation_ignores_cwd_dotenv(tmp_path, monkeypatch):
    """작업 디렉터리에 .env가 있더라도 테스트의 Settings() 직접 호출이 외부 키를 읽지 않는다."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("OPENAI_API_KEY=leaked-key\nGEMINI_API_KEY=leaked-gemini\n")
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        Settings(ai_provider="openai").validate_runtime()
