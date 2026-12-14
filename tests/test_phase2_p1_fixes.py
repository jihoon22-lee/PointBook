"""Phase 2 (P1) 회귀 검증: 프로필 수동 재편집, v1 붙여넣기, 두 사진 시간 예산, 정정 멱등성, XLSX 보안, OpenAPI 차단."""

from __future__ import annotations

import asyncio
import io
import struct
import zipfile

from openpyxl import Workbook, load_workbook

from app.ai.base import VisionProvider
from app.config import Settings
from app.services import vision
from app.services.parsing import RawRequestRow, parse_pasted_raw
from app.services.request_profiles import choose, prepare
from app.services.xlsx import (
    _slots,
    read_request,
    report_workbook,
    request_template,
    text_cell,
)
from tests.factories import make_person, make_team
from tests.image_fixtures import JPEG


def test_request_profiles_manual_edit_back_to_incoming_is_not_silently_reverted(client, db):
    team1 = make_team(db, "1팀")
    person = make_person(db, personal_no="1001", name="김합성", team=team1, point_no="00012345")
    row = RawRequestRow(
        point_no="00012345",
        personal_no="1001",
        name="김합성",
        team="2팀",
        grade=person.grade,
        amount="50000",
        carry="10000",
    )
    diffs = prepare(row, person)
    assert diffs["team"]["pending"] is True
    # 1) 현재 등록값("1팀") 선택
    choose(row, person, "team", "current")
    assert row.team == "1팀"
    # 2) 사용자가 입력칸을 다시 원 요청값("2팀")으로 직접 수정
    row.team = "2팀"
    diffs_after = prepare(row, person)
    assert row.team == "2팀"
    assert diffs_after["team"]["pending"] is True
    assert diffs_after["team"]["choice"] == ""


def test_request_profiles_manual_name_edit_back_to_incoming_clears_carry(client, db):
    person = make_person(db, personal_no="1002", name="이기존", point_no="00012346")
    row = RawRequestRow(
        point_no="00012346",
        personal_no="1002",
        name="이신규",
        grade=person.grade,
        amount="50000",
        carry="20000",
    )
    prepare(row, person)
    choose(row, person, "name", "current")
    row.carry = "20000"
    row.name = "이신규"
    diffs = prepare(row, person)
    assert row.name == "이신규"
    assert row.carry == ""
    assert diffs["name"]["pending"] is True


def test_parse_pasted_raw_supports_v1_header_and_reordered_point_no_headers():
    v1_text = (
        "순번\t계정 구분\t팀\t이름\t계급\t충전액\t개인번호\t포인트번호\t비고\t이월 잔액\n"
        "1\t일반\t1팀\t김합성\t소방위\t50000\t1001\t00012345\t메모\t10000\n"
        "2\t공용\t\t공용카드\t\t30000\t\t00099999\t\t5000\n"
    )
    rows = parse_pasted_raw(v1_text)
    assert len(rows) == 2
    assert rows[0].source_issue == ""
    assert (rows[0].account_type, rows[0].team, rows[0].name, rows[0].point_no, rows[0].carry) == (
        "person",
        "1팀",
        "김합성",
        "00012345",
        "10000",
    )
    assert (rows[1].account_type, rows[1].name, rows[1].point_no, rows[1].carry) == (
        "shared",
        "공용카드",
        "00099999",
        "5000",
    )

    reordered = "이름\t포인트번호\t개인번호\t충전액\n김순서\t00054321\t2002\t40000\n"
    reordered_rows = parse_pasted_raw(reordered)
    assert len(reordered_rows) == 1
    assert (
        reordered_rows[0].name,
        reordered_rows[0].point_no,
        reordered_rows[0].personal_no,
        reordered_rows[0].amount,
    ) == ("김순서", "00054321", "2002", "40000")

    legacy = "1팀\t박공용\t\t10000\t\t00088888\t\t공용\n"
    legacy_rows = parse_pasted_raw(legacy)
    assert legacy_rows[0].account_type == "shared"


def test_paired_image_recheck_budget_uses_each_images_own_elapsed_time(monkeypatch):
    clock = [0.0]
    recheck_budgets: list[float] = []

    class TimedProvider(VisionProvider):
        supports_name_recheck = True

        def __init__(self, timeout: float = 240.0) -> None:
            self._timeout = timeout

        def limited(self, seconds: float) -> VisionProvider:
            return TimedProvider(min(self._timeout, seconds))

        def extract_table(self, image_bytes: bytes, filename: str) -> list[RawRequestRow]:
            clock[0] += 110.0
            return [RawRequestRow(team="1팀", grade="소방위", name="김합성", amount="50000")]

        def extract_roster(self, image_bytes: bytes, filename: str) -> list[RawRequestRow]:
            clock[0] += 140.0
            return [RawRequestRow(team="1팀", grade="소방위", name="김합성", personal_no="1001")]

        def extract_names(
            self, image_bytes: bytes, filename: str, *, roster: bool = False
        ) -> list[RawRequestRow]:
            recheck_budgets.append(self._timeout)
            return (
                [RawRequestRow(team="1팀", grade="소방위", name="김합성", personal_no="1001")]
                if roster
                else [RawRequestRow(team="1팀", grade="소방위", name="김합성", amount="50000")]
            )

    monkeypatch.setattr(vision.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(vision, "get_provider", lambda: TimedProvider(240.0))
    monkeypatch.setattr(
        vision, "get_settings", lambda: Settings(ai_timeout_seconds=240.0, ai_max_concurrency=2)
    )
    reads = asyncio.run(vision.read_images([(JPEG, "pay.jpg", False), (JPEG, "roster.jpg", True)]))
    assert len(reads) == 2
    assert len(recheck_budgets) == 2
    # 사진1(110초)은 130초, 사진2(140초)는 100초 예산을 각각 확보해야 한다.
    assert recheck_budgets[0] == 130.0
    assert recheck_budgets[1] == 100.0
    assert not reads[0].rows[0].source_warning


def test_adjustment_apply_replay_succeeds_across_month_rollover(auth_client, db, monkeypatch):
    person = make_person(db, personal_no="3001", name="정멱등", point_no="00030001")
    month_box = ["2026-04"]
    monkeypatch.setattr("app.services.ledger.current_month", lambda: month_box[0])
    monkeypatch.setattr("app.routers.ledger.current_month", lambda: month_box[0])

    form_page = auth_client.get(f"/ledger/adjust/{person.id}")
    assert form_page.status_code == 200
    import re

    req_key = re.search(r'name="request_key" value="([^"]+)"', form_page.text).group(1)
    preview = auth_client.post(
        f"/ledger/adjust/{person.id}/preview",
        data={
            "request_key": req_key,
            "month": "2026-04",
            "total": "75000",
            "note": "월말 확인",
            "reason": "초기 잔액 확인",
        },
    )
    assert preview.status_code == 200
    token = re.search(r'name="plan_token" value="([^"]+)"', preview.text).group(1)
    payload = {
        "request_key": req_key,
        "plan_token": token,
        "month": "2026-04",
        "total": "75000",
        "note": "월말 확인",
        "reason": "초기 잔액 확인",
    }
    first = auth_client.post(
        f"/ledger/adjust/{person.id}/apply", data=payload, follow_redirects=False
    )
    assert first.status_code == 303

    # 자정 이후 다음 달로 넘어가도 동일 request_key·제출 월 재전송은 409가 아니라 멱등 리다이렉트된다.
    month_box[0] = "2026-05"
    replay = auth_client.post(
        f"/ledger/adjust/{person.id}/apply", data=payload, follow_redirects=False
    )
    assert replay.status_code == 303
    assert replay.headers["location"] == first.headers["location"]


def test_xlsx_rejects_forged_zip_size_and_out_of_scope_sheet_target_and_isolates_export(db):
    base_xlsx = request_template("2026-09")

    # 1) 중앙 디렉터리 file_size 위조(실제 압축 해제 크기와 불일치) 차단
    forged = bytearray(base_xlsx)
    # Central directory header signature PK\x01\x02의 uncompressed size 필드를 1로 위조한다.
    pos = forged.find(b"PK\x01\x02")
    assert pos != -1
    struct.pack_into("<I", forged, pos + 24, 1)
    import pytest

    with pytest.raises(ValueError, match="크기|압축|구조"):
        read_request(bytes(forged), "forged.xlsx")

    # 2) workbook.xml.rels가 xl/worksheets/ 밖 시트를 가리키면 차단
    buf = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(base_xlsx), "r") as zin,
        zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout,
    ):
        for item in zin.infolist():
            raw = zin.read(item)
            if item.filename == "xl/_rels/workbook.xml.rels":
                raw = raw.replace(b"worksheets/sheet1.xml", b"evil_sheet.xml")
            zout.writestr(item, raw)
        zout.writestr("xl/evil_sheet.xml", zin.read("xl/worksheets/sheet1.xml"))
    with pytest.raises(ValueError, match="표준 요청서"):
        read_request(buf.getvalue(), "rel_bypass.xlsx")

    # 3) _slots(업로드 세마포어)가 모두 점유되어도 report_workbook(내보내기)은 정상 동작한다.
    from app.services import stats

    report = stats.report(db, "2026-09", operation_id=0)
    assert _slots.acquire(blocking=False)
    assert _slots.acquire(blocking=False)
    try:
        exported = report_workbook(report, sort_by="name", direction="asc")
        assert exported.startswith(b"PK\x03\x04")
    finally:
        _slots.release()
        _slots.release()


def test_xlsx_text_cell_marks_formula_prefixes_with_quote_prefix():
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    text_cell(ws, 1, 1, "=SUM(A1:A5)")
    text_cell(ws, 1, 2, "일반텍스트")
    stream = io.BytesIO()
    wb.save(stream)
    loaded = load_workbook(io.BytesIO(stream.getvalue()))
    sheet = loaded.active
    assert sheet is not None
    assert sheet["A1"].value == "=SUM(A1:A5)"
    assert sheet["A1"].data_type == "s"
    assert sheet["A1"].quotePrefix is True
    assert sheet["B1"].quotePrefix is False
    loaded.close()


def test_openapi_and_docs_endpoints_are_disabled(client):
    for path in ("/openapi.json", "/docs", "/redoc"):
        assert client.get(path).status_code == 404
