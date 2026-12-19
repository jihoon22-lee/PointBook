"""표준 월간 입력과 보고서 XLSX. 외부 실행·수식 평가 없이 한도 안에서 처리한다."""

import asyncio
import io
import posixpath
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC
from threading import BoundedSemaphore, Lock
from typing import Any

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.cell import column_index_from_string, coordinate_from_string, get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.worksheet import Worksheet

from app._version import __version__
from app.services.dates import KST, validate_month
from app.services.parsing import (
    ACCOUNT_TYPE_LABELS,
    MAX_REQUEST_ROWS,
    REQUEST_FIELDS,
    RawRequestRow,
)
from app.services.stats import Report

FORM_MARKER = "PointBook 월간 요청서"
FORM_VERSION = "2"
HEADERS_V1 = tuple(REQUEST_FIELDS)
HEADERS = tuple(header for header in HEADERS_V1 if header != "포인트번호")
FORM_HEADERS = {"1": HEADERS_V1, "2": HEADERS}
MAX_ZIP_BYTES = 10 * 1024 * 1024
MAX_UNPACKED_BYTES = 30 * 1024 * 1024
MAX_MEMBER_BYTES = 10 * 1024 * 1024
MAX_PARSE_SECONDS = 8.0
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_pool_lock = Lock()
_pool: ThreadPoolExecutor | None = None
_slots = BoundedSemaphore(2)
_export_slots = BoundedSemaphore(2)


def _get_pool() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pointbook-xlsx")
        return _pool


def shutdown_xlsx() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.shutdown(wait=False, cancel_futures=True)
            _pool = None


@dataclass
class XlsxRequest:
    month: str
    rows: list[RawRequestRow]


def text_cell(sheet: Worksheet, row: int, column: int, value: object) -> None:
    cell = sheet.cell(row, column)
    text = (
        ""
        if value is None
        else "".join(
            f"\\u{ord(char):04x}" if ord(char) < 32 and char not in "\t\n\r" else char
            for char in str(value)
        )
    )
    cell.value = text
    cell.data_type = "s"
    cell.number_format = "@"
    if text.startswith(_FORMULA_PREFIXES):
        cell.quotePrefix = True


def _value(sheet: Worksheet, row: int, column: int, value: object) -> None:
    if type(value) is int and abs(value) <= 999_999_999_999_999:
        sheet.cell(row, column, value).number_format = "#,##0;[Red]-#,##0"
    elif value is not None:
        text_cell(sheet, row, column, value)


def _header(sheet: Worksheet, row: int, values: tuple[str, ...]) -> None:
    for column, value in enumerate(values, 1):
        text_cell(sheet, row, column, value)
        cell = sheet.cell(row, column)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="254A73")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        sheet.column_dimensions[get_column_letter(column)].width = 19
    sheet.freeze_panes = f"A{row + 1}"
    sheet.auto_filter.ref = f"A{row}:{get_column_letter(len(values))}{max(row + 1, sheet.max_row)}"


def _bytes(workbook: Workbook) -> bytes:
    stream = io.BytesIO()
    try:
        workbook.save(stream)
        return stream.getvalue()
    finally:
        workbook.close()


def request_template(month: str, version: str = FORM_VERSION) -> bytes:
    month = validate_month(month)
    if version not in FORM_HEADERS:
        raise ValueError("지원하지 않는 요청서 양식 버전입니다.")
    headers = FORM_HEADERS[version]
    width = len(headers)
    workbook = Workbook()
    sheet = workbook.active
    if sheet is None:
        raise RuntimeError("Excel 워크시트를 생성하지 못했습니다.")
    sheet.title = "요청서"
    for row, key, value in [
        (1, FORM_MARKER, version),
        (2, "처리 월", month),
        (3, "입력 안내", "번호는 텍스트로 보존하고 이월은 모르면 빈칸으로 두세요."),
    ]:
        text_cell(sheet, row, 1, key)
        text_cell(sheet, row, 2, value)
    # 번호는 마지막 허용 행까지 선행 0을 보존한다. 나머지 빈 셀은 기존 20행만 만든다.
    for column, header in enumerate(headers, 1):
        count = MAX_REQUEST_ROWS if header in {"개인번호", "포인트번호"} else 20
        number_format = "0" if column in {1, 6, width} else "@"
        for row in range(5, 5 + count):
            sheet.cell(row, column).number_format = number_format
    _header(sheet, 4, headers)
    choices = DataValidation(type="list", formula1='"person,shared"', allow_blank=False)
    choices.errorTitle, choices.error = "계정 구분", "person 또는 shared를 선택하세요."
    choices.showErrorMessage = True
    sheet.add_data_validation(choices)
    choices.add(f"B5:B{MAX_REQUEST_ROWS + 4}")
    guide = workbook.create_sheet("안내")
    for row, value in enumerate(
        [
            f"PointBook 월간 요청서 v{version}",
            "요청서!B2의 처리 월과 웹의 선택 월을 일치시킵니다.",
            "4행 제목과 1행 양식 버전을 바꾸지 않습니다. 5행부터 최대 2000명입니다.",
            (
                "포인트번호는 구분자를 제외한 8자리 문자열입니다. 선행 0을 보존하세요."
                if version == "1"
                else "포인트번호 없이 작성합니다. 이름·개인번호가 모두 일치하는 기존 인원은 자동 연결하고 중복·미일치는 웹에서 확인합니다. 신규 번호는 외부에서 발급받습니다."
            ),
            "계정 구분은 person(일반), shared(공용). 일반의 개인번호는 웹 확정 전까지 확인합니다.",
            "개인번호·이름 중복은 허용하며 공용의 개인번호·팀은 생략할 수 있습니다.",
            "충전액은 0 이상 정수이며 필수입니다. 이월 미입력은 웹 검수에서 채웁니다.",
            "수식·매크로·외부 링크를 사용하지 않습니다. 빈 행 전체만 건너뜁니다.",
            "업로드 뒤 원문 검수·초안·전체 인원 대조를 거쳐 확정합니다.",
            "다운로드 보고서는 이 입력 양식이 아니며 다시 업로드할 수 없습니다.",
        ],
        1,
    ):
        text_cell(guide, row, 1, value)
    guide.column_dimensions["A"].width = 105
    return _bytes(workbook)


def _check_time(started: float) -> None:
    if time.monotonic() - started > MAX_PARSE_SECONDS:
        raise ValueError("Excel 처리 시간이 한도를 넘었습니다. 표준 양식과 행 수를 확인하세요.")


def _read_bounded(archive: zipfile.ZipFile, item: zipfile.ZipInfo, remaining: int) -> bytes:
    """중앙 디렉터리 file_size 위조(ZIP 폭탄)를 막기 위해 실제 해제 바이트 수를 직접 제한한다."""
    limit = min(MAX_MEMBER_BYTES, remaining)
    with archive.open(item, "r") as stream:
        content = stream.read(limit + 1)
    if len(content) > limit or len(content) != item.file_size:
        raise ValueError("Excel 압축 항목의 크기·압축률 한도를 넘었습니다.")
    return content


def _resolve_worksheet_targets(rels_root: Any, names_by_lower: dict[str, str]) -> set[str]:
    targets: set[str] = set()
    for element in rels_root.iter():
        if element.tag.rsplit("}", 1)[-1] != "Relationship":
            continue
        rel_type = element.attrib.get("Type", "").lower()
        if not rel_type.endswith("/worksheet"):
            continue
        raw_target = element.attrib.get("Target", "").replace("\\", "/")
        normalized = posixpath.normpath(
            raw_target.lstrip("/")
            if raw_target.startswith("/")
            else posixpath.join("xl", raw_target)
        )
        lowered = normalized.lower()
        if (
            ".." in normalized.split("/")
            or not lowered.startswith("xl/worksheets/")
            or not lowered.endswith(".xml")
            or lowered not in names_by_lower
        ):
            raise ValueError("표준 요청서와 안내 시트만 사용할 수 있습니다.")
        targets.add(names_by_lower[lowered])
    return targets


def _validate_worksheet_xml(root: Any) -> None:
    rows = 0
    last_row = 0
    last_column = 0
    coordinates: set[str] = set()
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "row":
            rows += 1
            row_number = int(element.attrib.get("r", "0"))
            if row_number <= last_row:
                raise ValueError("Excel 행 번호가 중복되거나 순서가 잘못되었습니다.")
            last_row = row_number
            last_column = 0
            if rows > MAX_REQUEST_ROWS + 4 or row_number > MAX_REQUEST_ROWS + 4:
                raise ValueError("Excel 행 수 한도(2000명)를 넘었습니다.")
        elif tag == "c":
            coordinate = element.attrib.get("r", "")
            column, row = coordinate_from_string(coordinate or "A1")
            if row != last_row or coordinate in coordinates:
                raise ValueError("Excel 셀 위치가 중복되거나 행과 일치하지 않습니다.")
            coordinates.add(coordinate)
            column_number = column_index_from_string(column)
            if column_number <= last_column:
                raise ValueError("Excel 열 순서가 잘못되었습니다.")
            last_column = column_number
            if column_number > 10 or row > MAX_REQUEST_ROWS + 4:
                raise ValueError("Excel 열·행이 표준 양식 범위를 벗어났습니다.")


def _check_archive_item(
    archive: zipfile.ZipFile,
    item: zipfile.ZipInfo,
    unpacked_total: int,
    names_by_lower: dict[str, str],
) -> tuple[int, Any | None, set[str] | None]:
    if item.flag_bits & 1 or item.compress_type not in {
        zipfile.ZIP_STORED,
        zipfile.ZIP_DEFLATED,
    }:
        raise ValueError("암호화 또는 지원하지 않는 압축 형식입니다.")
    if item.file_size > MAX_MEMBER_BYTES or item.file_size > max(item.compress_size, 1) * 200:
        raise ValueError("Excel 압축 항목의 크기·압축률 한도를 넘었습니다.")
    lowered = item.filename.lower()
    if not lowered.endswith((".xml", ".rels")):
        return unpacked_total, None, None
    content = _read_bounded(archive, item, MAX_UNPACKED_BYTES - unpacked_total)
    root = SafeET.fromstring(content)
    if lowered.endswith(".rels") and any(
        element.attrib.get("TargetMode", "").lower() == "external" for element in root.iter()
    ):
        raise ValueError("외부 링크가 포함된 Excel은 입력할 수 없습니다.")
    if lowered == "[content_types].xml" and b"macroenabled" in content.lower():
        raise ValueError("매크로 형식은 입력할 수 없습니다.")
    resolved = (
        _resolve_worksheet_targets(root, names_by_lower)
        if lowered == "xl/_rels/workbook.xml.rels"
        else None
    )
    return unpacked_total + len(content), root, resolved


def _archive_check(data: bytes, started: float) -> None:
    if not data or len(data) > MAX_ZIP_BYTES or not data.startswith(b"PK\x03\x04"):
        raise ValueError("표준 .xlsx 파일(최대 10MB)을 선택해 주세요.")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        items = archive.infolist()
        names = [item.filename for item in items]
        names_by_lower = {name.lower(): name for name in names}
        if len(items) > 200 or len(names_by_lower) != len(names):
            raise ValueError("Excel 압축 항목 수 또는 중복 항목이 허용 범위를 벗어났습니다.")
        if sum(item.file_size for item in items) > MAX_UNPACKED_BYTES:
            raise ValueError("Excel 압축 해제 크기가 30MB 한도를 넘었습니다.")
        sheets = {
            name
            for name in names
            if name.lower().startswith("xl/worksheets/") and name.lower().endswith(".xml")
        }
        if not 1 <= len(sheets) <= 2:
            raise ValueError("표준 요청서와 안내 시트만 사용할 수 있습니다.")
        if any(
            "vbaproject" in name.lower()
            or "externallinks" in name.lower()
            or "activex" in name.lower()
            for name in names
        ):
            raise ValueError("매크로·외부 링크·ActiveX가 포함된 파일은 입력할 수 없습니다.")
        unpacked_total = 0
        parsed_roots: dict[str, Any] = {}
        resolved_sheets: set[str] | None = None
        for item in items:
            _check_time(started)
            unpacked_total, root, resolved = _check_archive_item(
                archive, item, unpacked_total, names_by_lower
            )
            if root is not None:
                parsed_roots[item.filename] = root
            if resolved is not None:
                resolved_sheets = resolved
        if resolved_sheets is not None:
            if not 1 <= len(resolved_sheets) <= 2 or not resolved_sheets <= sheets:
                raise ValueError("표준 요청서와 안내 시트만 사용할 수 있습니다.")
            sheets = resolved_sheets
        for sheet_name in sheets:
            _check_time(started)
            _validate_worksheet_xml(parsed_roots[sheet_name])


def _raw(value: Any) -> str:
    if value is None:
        return ""
    if type(value) is float and value.is_integer():
        return str(int(value))
    return str(value)


def _parse_request_row(cells: tuple[Any, ...], number: int, version: str) -> RawRequestRow:
    headers = FORM_HEADERS[version]
    # 실제 행에 저장되지 않은 마지막 빈 셀도 표준 양식의 자리와 원문을 유지한다.
    values = [""] * len(headers)
    formula_issues = []
    number_issues = []
    source_cells = []
    for index, cell in enumerate(cells):
        values[index] = _raw(cell.value)
        header = headers[index]
        is_formula = cell.data_type == "f"
        nontext_number = (
            header in {"개인번호", "포인트번호"}
            and cell.value is not None
            and cell.data_type != "s"
        )
        if is_formula:
            formula_issues.append(
                f"요청서!{cell.coordinate}: 수식 셀을 실제 값으로 바꾸어 입력하세요."
            )
        if nontext_number:
            number_issues.append(
                f"요청서!{cell.coordinate}: 번호가 문자열이 아닙니다. 선행 0을 추정하지 않았으므로 원본 번호를 확인하세요."
            )
        if is_formula or nontext_number:
            source_cells.append(REQUEST_FIELDS[header])
    account_type = ACCOUNT_TYPE_LABELS.get(values[1].strip(), values[1])
    return RawRequestRow(
        account_type=account_type,
        team=values[2],
        name=values[3],
        grade=values[4],
        amount=values[5],
        personal_no=values[6],
        point_no=values[7] if version == "1" else "",
        note=values[-2],
        carry=values[-1],
        source_line=f"요청서!{number}행 · "
        + " · ".join(
            f"{get_column_letter(index)}{number}={value}" for index, value in enumerate(values, 1)
        ),
        source_issue=" ".join(formula_issues + number_issues),
        source_cells=tuple(source_cells),
    )


def read_request(data: bytes, filename: str) -> XlsxRequest:
    started = time.monotonic()
    if not filename.lower().endswith(".xlsx"):
        raise ValueError("표준 .xlsx 요청서만 입력할 수 있습니다. .xls/.xlsm은 지원하지 않습니다.")
    workbook = None
    try:
        _archive_check(data, started)
        workbook = load_workbook(
            io.BytesIO(data), read_only=True, data_only=False, keep_links=False
        )
        if set(workbook.sheetnames) not in ({"요청서"}, {"요청서", "안내"}):
            raise ValueError(
                "표준 요청서 시트 이름을 확인하세요. 보고서는 입력 양식으로 사용할 수 없습니다."
            )
        sheet = workbook["요청서"]
        # 오래된 dimension을 버리고 행마다 실제 열 수를 검사한다. 번호 서식만 있는
        # 빈 행까지 전체 시트를 두 번 읽거나, 폭을 미리 잘라 추가 열을 숨기지 않는다.
        sheet.reset_dimensions()
        version = str(sheet["B1"].value)
        if sheet["A1"].value != FORM_MARKER or version not in FORM_HEADERS:
            raise ValueError(
                "PointBook 월간 요청서 v1/v2 양식이 아닙니다. 표준 템플릿을 내려받으세요."
            )
        month = validate_month(str(sheet["B2"].value or ""))
        headers = FORM_HEADERS[version]
        width = len(headers)
        result = []
        for number, cells in enumerate(sheet.iter_rows(min_row=1, min_col=1), 1):
            _check_time(started)
            if number > MAX_REQUEST_ROWS + 4 or len(cells) > width:
                raise ValueError("요청서의 행·열 한도를 넘었습니다.")
            if number == 4 and tuple(cell.value for cell in cells) != headers:
                raise ValueError("요청서!4행의 열 제목이 표준 양식과 다릅니다.")
            if number <= 4 or all(cell.value is None or cell.value == "" for cell in cells):
                continue
            result.append(_parse_request_row(cells, number, version))
        if not result:
            raise ValueError("요청서에 입력한 인원이 없습니다.")
        return XlsxRequest(month, result)
    except DefusedXmlException as exc:
        raise ValueError("안전하지 않은 XML 선언이 포함된 Excel입니다.") from exc
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(
            "Excel 파일의 압축·XML·셀 구조를 읽을 수 없습니다. 표준 양식을 확인하세요."
        ) from exc
    finally:
        if workbook is not None:
            workbook.close()


async def extract_request(data: bytes, filename: str) -> XlsxRequest:
    if not _slots.acquire(blocking=False):
        raise ValueError("다른 Excel 파일을 처리 중입니다. 잠시 뒤 다시 시도하세요.")
    loop = asyncio.get_running_loop()
    try:
        worker = _get_pool().submit(read_request, data, filename)
    except Exception:
        _slots.release()
        raise
    worker.add_done_callback(lambda _future: _slots.release())
    wrapped = asyncio.wrap_future(worker, loop=loop)
    wrapped.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    try:
        return await asyncio.wait_for(asyncio.shield(wrapped), timeout=MAX_PARSE_SECONDS + 2)
    except TimeoutError as exc:
        raise ValueError("Excel 처리 시간이 한도를 넘었습니다. 잠시 뒤 다시 시도하세요.") from exc


def _report_workbook(
    report: Report,
    *,
    sort_by: str,
    direction: str,
    team_name: str = "",
    person_id: int | None = None,
) -> bytes:
    if len(report.rows) + len(report.unclassified_rows) > 10000:
        raise ValueError("보고서는 최대 10,000행입니다. 조회 범위를 줄여 주세요.")
    started = time.monotonic()
    workbook = Workbook()
    summary = workbook.active
    if summary is None:
        raise RuntimeError("Excel 보고서 시트를 생성하지 못했습니다.")
    summary.title = "요약"
    summary_values = [
        ("PointBook 월간 보고서", __version__),
        ("기준 월", report.month),
        ("잔액 범위", "총 잔액" if report.scope == "observed" else "기준 월까지 마지막 관측"),
        (
            "계정 구분",
            {"person": "일반", "shared": "공용", "all": "일반·공용 전체"}[report.account_type],
        ),
        ("현재 팀 필터", team_name or "전체"),
        ("개인 필터", str(person_id) if person_id else "전체"),
        ("정렬", f"{sort_by}/{direction}"),
        ("변경 이력 기준 번호", report.operation_id or 0),
        (
            "생성 시각 (한국 시간)",
            report.generated_at.replace(tzinfo=UTC).astimezone(KST).isoformat(),
        ),
        ("월간 처리 인원", report.summary.workforce_count),
        ("선택월 잔액 관측 인원", report.summary.observed_count),
        ("확인된 잔액 인원", report.summary.known_balance_count),
        ("기준시점 잔액 미확인", report.summary.unknown_count),
        ("계정 유형 분류 불가", len(report.unclassified_rows)),
        (
            "월간 충전 합계",
            report.summary.total_amount if report.summary.processed_count else "월간 기록 없음",
        ),
        (
            "월간 순사용 합계",
            report.summary.total_usage if report.summary.processed_count else "월간 기록 없음",
        ),
        (
            "확인된 잔액 합계",
            report.summary.total_balance
            if report.summary.known_balance_count
            else "확인된 관측 없음",
        ),
        (
            "범위 안내",
            "팀·계급과 팀별 합계는 현재 인원 정보 기준입니다. 유형은 각 기록을 따르며 미확인 잔액은 합계에서 제외합니다.",
        ),
        (
            "기존 장부 재직 기준",
            "일반 인원은 해당 월 충전액이 0원이면 비재직, 지급액이 있으면 재직입니다. 공용계정은 항상 재직입니다.",
        ),
        ("월간 재직 인원", report.summary.active_count),
        ("월간 비재직 전환 인원", report.summary.deactivated_count),
        ("재직·비재직 전환 인원", report.summary.workforce_count),
        (
            "인원 집계 기준",
            "일반 인원의 해당 월 재직자와 해당 월 실제 비재직 전환한 인원입니다. 기존 비재직·공용계정은 제외합니다.",
        ),
        (
            "팀별 시트",
            "재직 통계 · 선택한 잔액 범위 · 충전·순사용은 월간 기록의 재직 상태, 잔액은 잔액 관측의 재직 상태 기준",
        ),
        (
            "팀별 전체 시트",
            "재직·비재직 전체 · 기준 월까지 마지막 확인 잔액 · 충전·순사용은 조회 월 실제 기록",
        ),
        ("전체 팀 재직 상태 미확인", report.team_status_unknown_count),
        ("전체 팀 계정 유형 미확인", len(report.holding_unclassified_rows)),
        ("큰 정수", "16자리 이상 정수는 Excel 자릿수 손실을 막기 위해 문자열로 보존합니다."),
        ("용도", "조회 보고서입니다. 월간 요청서 입력 양식으로 사용하지 않습니다."),
    ]
    for summary_row, pair in enumerate(summary_values, 1):
        for column, summary_value in enumerate(pair, 1):
            _value(summary, summary_row, column, summary_value)
    summary.column_dimensions["A"].width, summary.column_dimensions["B"].width = 30, 90
    headers = (
        "포인트번호",
        "계정 구분",
        "개인번호",
        "이름",
        "현재 팀",
        "현재 계급",
        "상태",
        "월간 이월",
        "월간 충전",
        "월간 순사용",
        "선택 범위 잔액",
        "관측 월",
        "관측 구분",
        "월간 비고",
        "잔액 비고",
        "월간 계정 유형",
        "현재 참고 이름",
        "현재 참고 잔액",
    )
    for title, rows in [("인원", report.rows), ("분류 미확인", report.unclassified_rows)]:
        sheet = workbook.create_sheet(title)
        for index, row in enumerate(rows, 2):
            _check_time(started)
            values = (
                row.point_no,
                row.account_type,
                row.personal_no,
                row.name,
                row.team_name,
                row.grade,
                row.status,
                row.carry_balance,
                row.amount,
                row.usage,
                row.total,
                row.observation_month,
                row.balance_kind,
                row.activity_note,
                row.note,
                (row.activity_profile or {}).get("account_type"),
                row.current_reference_name,
                row.current_reference_total,
            )
            for column, cell_value in enumerate(values, 1):
                _value(sheet, index, column, cell_value)
        _header(sheet, 1, headers)
    for title, team_rows, balance_label in [
        ("팀별", report.active_teams, "선택 범위 잔액"),
        ("팀별 전체", report.holding_teams, "기준 월까지 보유 잔액"),
    ]:
        teams = workbook.create_sheet(title)
        for index, team in enumerate(team_rows, 2):
            for column, value in enumerate(
                (
                    team.name,
                    team.count,
                    team.workforce_count,
                    team.observed_count,
                    team.total_amount if team.processed_count else None,
                    team.total_usage if team.processed_count else None,
                    team.total_balance if team.observed_count else None,
                    team.unknown_count,
                ),
                1,
            ):
                _value(teams, index, column, value)
        _header(
            teams,
            1,
            (
                "현재 팀",
                "조회 인원",
                "월간 처리 인원",
                "잔액 관측 인원",
                "월간 충전",
                "월간 순사용",
                balance_label,
                "미확인 인원",
            ),
        )
    return _bytes(workbook)


def report_workbook(
    report: Report,
    *,
    sort_by: str,
    direction: str,
    team_name: str = "",
    person_id: int | None = None,
) -> bytes:
    if not _export_slots.acquire(blocking=False):
        raise ValueError("다른 Excel 보고서를 생성 중입니다. 잠시 뒤 다시 시도하세요.")
    try:
        return _report_workbook(
            report, sort_by=sort_by, direction=direction, team_name=team_name, person_id=person_id
        )
    finally:
        _export_slots.release()
