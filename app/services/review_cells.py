"""원본 Excel 오류는 같은 행·셀을 직접 수정하거나 번호를 확인했을 때만 해제한다."""

import re
from typing import Any

from starlette.datastructures import FormData

from app.services.parsing import REQUEST_FIELDS, RawRequestRow

CellChecks = dict[str, dict[str, str]]
_NUMBER_FIELDS = ("point_no", "personal_no")


def _cell_messages(row: RawRequestRow) -> list[tuple[str, str]]:
    """구버전 초안에 남은 표준 양식의 오류 좌표를 필드에 대응한다."""
    fields = list(REQUEST_FIELDS.values())
    if not re.search(r" · J[0-9]+=", row.source_line) and not re.search(
        r"!H[0-9]+: 번호", row.source_issue
    ):
        fields.remove("point_no")
    result = []
    for message in re.split(r"(?=요청서![A-J][0-9]+:)", row.source_issue):
        match = re.match(r"요청서!([A-J])[0-9]+:", message)
        if match and (index := ord(match[1]) - ord("A")) < len(fields):
            result.append((fields[index], message.strip()))
    return result


def original_cells(rows: list[RawRequestRow]) -> CellChecks:
    return {
        row.row_id: {field: getattr(row, field, "") for field in row.source_cells}
        for row in rows
        if row.source_cells
    }


def confirmed_numbers(form: FormData) -> set[tuple[str, str]]:
    # 삭제 후 비연속 인덱스가 넘어와도 확인란과 실제 전송된 행 ID를 결합한다.
    return {
        (str(form[f"row_id_{match[2]}"]), match[1])
        for key, value in form.multi_items()
        if value == "yes"
        and (match := re.fullmatch(r"confirm_(point_no|personal_no)_([0-9]+)", key))
        and form.get(f"row_id_{match[2]}")
    }


def _resolved(field: str, before: str, row: RawRequestRow, confirmed: set[tuple[str, str]]) -> bool:
    if field == "sequence":
        return False
    value = str(getattr(row, field)).strip()
    if before.lstrip().startswith("="):
        return not value.startswith("=")
    return value != before.strip() or (field in _NUMBER_FIELDS and (row.row_id, field) in confirmed)


def protect_sheet(
    rows: list[RawRequestRow], saved: dict[str, Any], confirmed: set[tuple[str, str]] | None = None
) -> CellChecks:
    """저장·연결·재개는 원본을 유지하고 명시적인 재검수에서만 확인을 처리한다."""
    if saved.get("source") != "xlsx":
        return {}
    checks: CellChecks = saved.get("cell_checks", {})
    originals = {r["row_id"]: r for r in saved["rows"] if r.get("source_issue")}
    pending: CellChecks = {}
    for row in rows:
        original = originals.get(row.row_id)
        if not original:
            continue
        row.source_line = original["source_line"]
        row.source_issue = original["source_issue"]
        messages = _cell_messages(row)
        issues = checks.get(row.row_id)
        if not issues:
            issues = {k: original.get(k, "") for k, _ in messages}
        if not issues:
            continue
        if confirmed is not None:
            issues = {
                field: before
                for field, before in issues.items()
                if not _resolved(field, before, row, confirmed)
            }
        if issues:
            pending[row.row_id] = issues
            row.source_cells = tuple(issues)
            row.source_issue = (
                " ".join(message for field, message in messages if field in issues)
                or row.source_issue
            )
            if "sequence" in issues:
                row.source_issue += (
                    " 순번의 수식은 원본 파일에서 수정 후 다시 올리세요."
                    if "원본 파일에서" not in row.source_issue
                    else ""
                )
        else:
            row.source_issue = ""
            row.source_cells = ()
    return pending
