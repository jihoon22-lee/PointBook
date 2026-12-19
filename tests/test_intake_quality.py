"""합성 자료로 입력 경계와 AI 대조의 오배정·누락 회귀를 검증한다."""

import io
import json
from contextlib import closing
from dataclasses import replace
from itertools import permutations

import pytest
from openpyxl import load_workbook
from sqlalchemy import func, select

from app.ai.rows import parse_rows
from app.models import BalanceRecord, MonthlyDraft, MonthlySnapshot, Person, Team
from app.services.excel_import import import_excel, read_rows
from app.services.name_checks import compare_name_reads
from app.services.paired_images import merge_roster
from app.services.parsing import MAX_REQUEST_ROWS, RawRequestRow, parse_pasted_raw, stored_row
from app.services.vision import ImageRead
from app.services.xlsx import read_request, request_template
from tests.factories import make_person
from tests.monthly_helpers import review_fields
from tests.test_excel_import import _make_xlsx
from tests.test_xlsx import mutate_zip, workbook_data


@pytest.mark.parametrize("carry_header", ["이월 잔액", "이월잔액"])
def test_paste_all_column_orders_keep_amount_and_carry(carry_header):
    titles = ["팀", "이름", "계급", carry_header, "개인번호", "포인트번호", "충전액"]
    data = ["1팀", "합성", "소방교", "3000", "0012", "00000012", "50000"]
    for order in permutations(range(len(titles))):
        header = "\t".join(titles[i] for i in order)
        line = "\t".join(data[i] for i in order)
        (row,) = parse_pasted_raw(header + "\n" + line)
        assert (row.validated().amount, row.carry, row.note) == (50000, "3000", "")
        assert row.source_line == line


@pytest.mark.parametrize("title", ["미지원", "금액", "개인 번호", "포인트 번호"])
def test_ambiguous_headers_do_not_fall_back_to_positional_parsing(auth_client, db, title):
    text = (
        f"팀\t이름\t계급\t{title}\t개인번호\t포인트번호\t충전액\n"
        "1팀\t합성\t소방교\t3000\t0012\t00000012\t50000"
    )
    response = auth_client.post("/monthly/upload", data={"month": "2026-08", "pasted": text})
    assert response.status_code == 400
    assert "열 제목" in response.text and text in response.text
    assert db.scalar(select(func.count(MonthlyDraft.id))) == 0
    assert db.scalar(select(func.count(Person.id))) == 0


def test_incomplete_numbered_header_requires_mapping():
    with pytest.raises(ValueError, match="열 제목"):
        parse_pasted_raw(
            "팀\t이름\t계급\t이월잔액\t개인번호\t포인트번호\t알수없음\n"
            "1팀\t합성\t소방교\t3000\t0012\t00000012\t50000"
        )


def test_paste_aliases_keep_leading_zeroes_and_unmapped_headerless_values():
    (mapped,) = parse_pasted_raw(
        "계정구분\t포인트 번호\t개인 번호\t이름\t충전금액\t이월잔액\n"
        "공용\t00000011\t0011\t합성\t0\t300"
    )
    assert (mapped.validated().account_type, mapped.point_no, mapped.personal_no) == (
        "shared",
        "00000011",
        "0011",
    )
    assert (mapped.amount, mapped.carry) == ("0", "300")
    first, second = parse_pasted_raw(
        "1\t1팀\t합성가\t교\t300\t0011\t00000011\t비고\n2팀\t합성나\t장\t100\t0012\t00000012\t금액"
    )
    assert (first.validated().amount, first.note, second.validated().amount, second.note) == (
        300,
        "비고",
        100,
        "금액",
    )


@pytest.mark.parametrize(("version", "columns"), [("1", "GH"), ("2", "G")])
def test_template_protects_identifiers_through_last_row_and_ignores_blank_styles(version, columns):
    with closing(load_workbook(io.BytesIO(request_template("2026-08", version)))) as workbook:
        sheet = workbook["요청서"]
        last = MAX_REQUEST_ROWS + 4
        for col in columns:
            assert all(sheet[f"{col}{r}"].number_format == "@" for r in range(5, last + 1))
        sheet[f"D{last}"] = "합성"
        sheet[f"F{last}"] = 100
        sheet[f"G{last}"] = "0011"
        if version == "1":
            sheet[f"H{last}"] = "00000011"
        output = io.BytesIO()
        workbook.save(output)
    (row,) = read_request(output.getvalue(), "test.xlsx").rows
    assert row.personal_no == "0011"
    assert row.point_no == ("00000011" if version == "1" else "")
    assert row.note == row.carry == ""
    assert row.source_line.endswith(f"{'J' if version == '1' else 'I'}{last}=")


def test_v2_additional_column_in_a_sparse_row_is_not_hidden_by_number_styles():
    def modify(workbook):
        workbook["요청서"]["J2004"] = "추가"

    data = workbook_data(
        version="2", rows=[[1, "person", "", "합성", "", 10, "0011"]], modify=modify
    )
    with pytest.raises(ValueError, match="행·열 한도"):
        read_request(data, "test.xlsx")


@pytest.mark.parametrize("version", ["1", "2"])
def test_unsafe_cells_are_distinct_and_transient_in_both_templates(version):
    fields = ["sequence", "account_type", "team", "name", "grade", "amount", "personal_no"]
    if version == "1":
        fields.append("point_no")
    fields.extend(["note", "carry"])

    def modify(workbook):
        for column in range(1, len(fields) + 1):
            workbook["요청서"].cell(5, column).value = 12 if column == 7 else "=1+1"

    data = workbook_data(rows=[], version=version, modify=modify)
    (row,) = read_request(data, "test.xlsx").rows
    assert row.source_cells == tuple(fields)
    assert "G5" in row.source_issue and "G5=12" in row.source_line
    assert {"account_type_input", "source_cells"}.isdisjoint(stored_row(row))


LEGACY_HEADER = ("이름", "개인번호", "포인트번호", "금액", "잔액")
FIRST = ("합성가", "0011", "00000011", 50000, 0)


@pytest.mark.parametrize(
    "partial",
    [
        ("합성나", None, "00000012", 30000, 7000),
        (None, "0012", "00000012", 30000, 7000),
        (None, None, "00000012", 0, 0),
        (None, None, None, 0, 7000),
    ],
)
def test_legacy_partial_row_stops_entire_import(client, db, tmp_path, partial):
    path = tmp_path / "legacy.xlsx"
    _make_xlsx(path, [FIRST, partial], header=LEGACY_HEADER)
    with pytest.raises(ValueError, match="3행"):
        import_excel(db, path, "2026-08")
    for model in (Person, Team, MonthlySnapshot, BalanceRecord):
        assert db.scalar(select(func.count(model.id))) == 0


def test_legacy_actual_rows_not_dimension_and_totals(tmp_path):
    path = tmp_path / "legacy.xlsx"
    second = ("합성나", "0012", "00000012", 30000, 7000)
    _make_xlsx(path, [FIRST, second, ("합계", None, None, 80000, 7000)], header=LEGACY_HEADER)
    path.write_bytes(
        mutate_zip(
            path.read_bytes(),
            change=lambda name, data: (
                data.replace(b"A1:E4", b"A1:E2") if name == "xl/worksheets/sheet1.xml" else data
            ),
        )
    )
    rows = read_rows(path)
    assert [r.point_no for r in rows] == ["00000011", "00000012"]
    assert sum(r.amount + r.balance for r in rows) == 87000


@pytest.mark.parametrize("header", [None, LEGACY_HEADER])
def test_legacy_empty_or_missing_header_is_not_success(tmp_path, header):
    path = tmp_path / "legacy.xlsx"
    _make_xlsx(path, [FIRST] if header is None else [], header=header)
    with pytest.raises(ValueError):
        read_rows(path)


CHECK = RawRequestRow(
    name="합성가",
    point_no="00000011",
    personal_no="0011",
    team="1팀",
    grade="소방교",
    amount="50000",
)


@pytest.mark.parametrize(
    "field,value",
    [
        ("amount", "5000"),
        ("amount", "5O000"),
        ("amount", ""),
        ("team", "2팀"),
        ("grade", "소방경"),
        ("personal_no", ""),
        ("personal_no", "11"),
    ],
)
def test_same_point_recheck_retains_original_and_conflicting_candidate(field, value):
    other = replace(CHECK, **{field: value})
    notices = []
    (result,) = compare_name_reads([CHECK], [other], notices=notices)
    assert result.source_issue and result.source_warning and notices
    assert getattr(result, field) == getattr(CHECK, field)
    assert json.loads(result.source_line)["이름 재확인 후보"][0][field] == value


def test_recheck_accepts_formatting_only_changes():
    checked = replace(CHECK, point_no="0000 0011", amount="₩50,000원", grade="교", team=" 1팀 ")
    assert compare_name_reads([CHECK], [checked]) == [CHECK]


def test_roster_recheck_does_not_approve_a_point_number_missing_from_one_read():
    other = replace(CHECK, point_no="")
    (result,) = compare_name_reads([CHECK], [other], roster=True)
    assert result.source_issue and result.point_no == "00000011"


@pytest.mark.parametrize(
    "values", [{"account_type": "person"}, {"amount": "1O0"}, {"personal_no": " " * 51}]
)
def test_omitted_type_never_suppresses_explicit_or_other_invalid_cells(values):
    item = {"point_no": "00000011", "name": "합성", "personal_no": "", "amount": "100", **values}
    (row,) = parse_rows(json.dumps([item]))
    assert row.source_issue


@pytest.mark.parametrize("kind", ["shared", "person"])
def test_omitted_photo_type_waits_for_shared_master_before_required_personal_number(
    auth_client, db, monkeypatch, kind
):
    make_person(
        db,
        None if kind == "shared" else "0011",
        "합성",
        grade="",
        point_no="00000011",
        account_type=kind,
    )
    raw = json.dumps([{"point_no": "00000011", "personal_no": "", "name": "합성", "amount": "100"}])

    async def read_images(documents):
        return [ImageRead(compare_name_reads(parse_rows(raw), parse_rows(raw, roster=True)))]

    monkeypatch.setattr("app.routers.monthly.read_images", read_images)
    response = auth_client.post(
        "/monthly/upload", data={"month": "2026-08"}, files={"file": ("a.png", b"synthetic")}
    )
    f = review_fields(response)
    assert f["account_type_0"] == kind
    assert not f.get("source_warning_0") and not f["source_issue_0"]
    if kind == "shared":
        assert response.status_code == 200 and f["review_token"]
    else:
        assert response.status_code == 400 and not f["review_token"]
        assert "개인번호" in response.text
    assert db.scalar(select(func.count(BalanceRecord.id))) == 0


def test_roster_index_avoids_scanning_the_entire_roster_per_row():
    class Roster(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    payments = [replace(CHECK, name=f"합성{i}", personal_no="", point_no="") for i in range(200)]
    roster = Roster(
        replace(row, personal_no=f"{i:04d}", grade="교") for i, row in enumerate(payments)
    )
    roster.reverse()
    paired = merge_roster(payments, roster)
    assert [row.personal_no for row in paired.rows] == [f"{i:04d}" for i in range(200)]
    assert roster.scans <= 3


def test_unknown_identity_and_charge_headers_cannot_be_skipped_as_bad_data():
    text = "팀\t성명\t계급\t이월잔액\t개인번호\t외부번호\t지급액\n1팀\t합성\t소방교\t3000\t0012\t00000012\t50000"
    with pytest.raises(ValueError, match="열 제목"):
        parse_pasted_raw(text)
