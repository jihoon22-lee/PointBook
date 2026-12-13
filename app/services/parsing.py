"""요청서 원문과 검증된 행을 구분한다. 오류 행도 검수 화면에서 수정할 수 있다."""

import csv
import io
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field

from app.services.identifiers import normalize_point_no
from app.services.sync import RequestRow
from app.services.validation import FieldError, parse_money

MAX_REQUEST_ROWS = 2000
MAX_REVIEW_FORM_FIELDS = MAX_REQUEST_ROWS * 32 + 100
# 초안 셀 원문 한도와 같다(app/services/drafts.py).
MAX_RECORD_CHARS = 20_000
MAX_RECORD_LINES = 100
# 빈 계정 구분은 제목 없는 붙여넣기·AI 입력과 같이 일반 인원으로 검수한다.
ACCOUNT_TYPE_LABELS = {"": "person", "일반": "person", "공용": "shared"}
ROW_FIELDS = ("point_no", "personal_no", "name", "team", "grade", "amount", "note", "account_type")


@dataclass
class RawRequestRow:
    point_no: str = ""
    personal_no: str = ""
    name: str = ""
    team: str = ""
    grade: str = ""
    amount: str = ""
    note: str = ""
    account_type: str = "person"
    carry: str = ""
    row_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    source_line: str = ""
    source_issue: str = ""
    source_warning: str = ""
    link_state: str = ""
    profile_review: str = ""
    # 업로드 보완에만 쓰고 폼·초안·검수 서명에는 저장하지 않는다. 옛 행은 추정하지 않는다.
    account_type_input: str = ""

    def __post_init__(self) -> None:
        # Excel LF와 브라우저 폼 CRLF를 같은 문자열로 검수한다. 빈 줄도 보존한다.
        self.note = self.note.replace("\r\n", "\n").replace("\r", "\n")
        self.source_warning = self.source_warning.replace("\r\n", "\n").replace("\r", "\n")
        self.source_issue = self.source_issue.replace("\r\n", "\n").replace("\r", "\n")

    def validated(self) -> RequestRow:
        if self.source_issue:
            raise ValueError(self.source_issue)
        for field_name, label, value, limit in (
            ("name", "이름", self.name, 50),
            ("personal_no", "개인번호", self.personal_no, 50),
            ("team", "팀", self.team, 50),
            ("grade", "계급", self.grade, 50),
            ("note", "비고", self.note, 1000),
        ):
            if len(value) > limit:
                raise FieldError(f"{label}은 {limit}자 이하여야 합니다.", field_name)
        try:
            amount = parse_money(self.amount)
        except ValueError as exc:
            raise FieldError(str(exc), "amount") from exc
        return RequestRow(
            point_no=self.point_no,
            personal_no=self.personal_no.strip(),
            name=self.name.strip(),
            team=self.team.strip(),
            grade=self.grade.strip(),
            amount=amount,
            note=self.note,
            account_type=self.account_type,
        )


def stored_row(row: RawRequestRow) -> dict[str, str]:
    """초안·검수 비교의 기존 행 계약. 일회성 입력 구분은 제외한다."""
    values = asdict(row)
    values.pop("account_type_input")
    return values


def _to_int(value: str) -> int:
    """기존 호출부의 호환 이름. 잘못된 값을 0으로 바꾸지 않는다."""
    return parse_money(value)


def _records(text: str) -> Iterator[tuple[str, list[str], str]]:
    """붙여넣기 레코드와 원문. Excel이 따옴표로 감싼 셀 안의 줄바꿈은 같은 행으로 읽는다.

    구분자는 기존처럼 레코드의 첫 줄에서 고른다. 따옴표가 끝나지 않거나 레코드가 너무 길면
    그 줄만 원문 오류 후보로 남기고 다음 줄부터 다시 읽는다.
    재시도 비용은 레코드 길이·줄 수 한도와 요청서 행 한도로 묶인다. 공백뿐인 레코드는 건너뛴다.
    """
    lines = io.StringIO(text, newline="").readlines()
    index = 0
    while index < len(lines):
        first = lines[index]
        if not first.strip():
            index += 1
            continue
        delimiter = "\t" if "\t" in first else ","
        if '"' not in first:
            # 따옴표가 없는 줄은 다음 줄로 이어지지 않는다.
            index += 1
            raw = first.rstrip("\r\n")
            try:
                if len(raw) > MAX_RECORD_CHARS:
                    raise csv.Error("붙여넣기 레코드가 너무 깁니다.")
                cols = next(csv.reader([first], delimiter=delimiter))
                issue = ""
            except csv.Error:
                cols, issue = [], "붙여넣기 행의 길이·열 구분을 확인하세요. 원문을 수정해 주세요."
            yield raw, cols, issue
            continue
        used = 0

        def feed(start: int = index) -> Iterator[str]:
            nonlocal used
            size = 0
            for position in range(start, len(lines)):
                physical = lines[position]
                used += 1
                size += len(physical)
                # 마지막 CRLF는 레코드 내용이 아니다. 실제 내용 길이는 파싱 뒤 확인한다.
                if size > MAX_RECORD_CHARS + 2 or used > MAX_RECORD_LINES:
                    raise csv.Error("붙여넣기 레코드가 너무 깁니다.")
                yield physical

        try:
            cols = next(csv.reader(feed(), delimiter=delimiter, strict=True))
            raw = "".join(lines[index : index + used])
            if len(raw.rstrip("\r\n")) > MAX_RECORD_CHARS:
                raise csv.Error("붙여넣기 레코드가 너무 깁니다.")
            issue = ""
        except csv.Error:
            used, raw = 1, first
            cols, issue = [], "붙여넣기 행의 따옴표·길이·줄 수를 확인하세요. 원문을 수정해 주세요."
        index += used
        yield raw.rstrip("\r\n").replace("\r\n", "\n").replace("\r", "\n"), cols, issue


def parse_pasted_raw(text: str) -> list[RawRequestRow]:
    rows: list[RawRequestRow] = []
    has_sequence: bool | None = None
    request_headers: list[str] | None = None
    for line, cols, issue in _records(text):
        if issue:
            rows.append(RawRequestRow(source_line=line, source_issue=issue))
            if len(rows) > MAX_REQUEST_ROWS:
                raise ValueError(f"요청서는 최대 {MAX_REQUEST_ROWS}행까지 처리할 수 있습니다.")
            continue
        headers = [c.strip() for c in cols]
        if (
            "이름" in headers
            and "개인번호" in headers
            and ("충전액" in headers or "금액" in headers)
            and all(
                h
                in {
                    "순번",
                    "계정 구분",
                    "팀",
                    "이름",
                    "계급",
                    "금액",
                    "충전액",
                    "개인번호",
                    "포인트번호",
                    "비고",
                    "이월 잔액",
                }
                for h in headers
            )
        ):
            if len(set(headers)) != len(headers) or ("금액" in headers and "충전액" in headers):
                raise ValueError("붙여넣기 열 제목이 중복되었거나 지원하지 않는 열이 있습니다.")
            request_headers = headers
            continue
        if (
            "이름" in headers
            and "개인번호" in headers
            and ("충전액" in headers or "금액" in headers)
            and "포인트번호" not in headers
        ):
            raise ValueError("붙여넣기 열 제목이 중복되었거나 지원하지 않는 열이 있습니다.")
        if request_headers is not None:
            if len(cols) != len(request_headers):
                rows.append(
                    RawRequestRow(
                        source_line=line, source_issue="열 수가 제목과 다릅니다. 원문을 확인하세요."
                    )
                )
            else:
                values = dict(zip(request_headers, cols, strict=True))
                kind = values.get("계정 구분", "").strip()
                rows.append(
                    RawRequestRow(
                        point_no=values.get("포인트번호", ""),
                        team=values.get("팀", ""),
                        name=values["이름"],
                        grade=values.get("계급", ""),
                        amount=values.get("충전액", values.get("금액", "")),
                        personal_no=values["개인번호"],
                        note=values.get("비고", ""),
                        carry=values.get("이월 잔액", ""),
                        account_type=ACCOUNT_TYPE_LABELS.get(kind, kind),
                        account_type_input="explicit" if kind else "omitted",
                        source_line=line,
                    )
                )
            if len(rows) > MAX_REQUEST_ROWS:
                raise ValueError(f"요청서는 최대 {MAX_REQUEST_ROWS}행까지 처리할 수 있습니다.")
            continue
        if "포인트번호" in [c.strip() for c in cols] and "이름" in [c.strip() for c in cols]:
            has_sequence = cols[0].strip() == "순번"
            continue
        # 순번은 내용 열과 구분한다. 빈 마지막 비고를 제거해 다른 열로 밀지 않는다.
        sequence = has_sequence is True
        ambiguous = False
        if (
            has_sequence is None
            and len(cols) >= 7
            and cols[0].strip().isascii()
            and cols[0].strip().isdigit()
        ):
            candidates = []
            for candidate in (cols[5], cols[6]):
                try:
                    normalize_point_no(candidate)
                    candidates.append(True)
                except ValueError:
                    candidates.append(False)
            if candidates == [False, True]:
                sequence = True
            elif candidates != [True, False]:
                ambiguous = True
        if sequence:
            cols = cols[1:]
        if len(cols) > 8 or ambiguous:
            rows.append(
                RawRequestRow(
                    source_line=line,
                    source_issue="순번·팀·열 구분을 확인할 수 없습니다. 헤더를 포함해 붙여넣거나 원문을 보고 행을 수정하세요.",
                )
            )
        else:
            cols += [""] * (8 - len(cols))
            team, name, grade, amount, personal_no, point_no, note, account_type = cols
            kind = account_type.strip()
            rows.append(
                RawRequestRow(
                    point_no=point_no,
                    personal_no=personal_no,
                    name=name,
                    team=team,
                    grade=grade,
                    amount=amount,
                    note=note,
                    account_type=ACCOUNT_TYPE_LABELS.get(kind, kind),
                    account_type_input="explicit" if kind else "omitted",
                    source_line=line,
                )
            )
        if len(rows) > MAX_REQUEST_ROWS:
            raise ValueError(f"요청서는 최대 {MAX_REQUEST_ROWS}행까지 처리할 수 있습니다.")
    return rows


def parse_pasted(text: str) -> list[RequestRow]:
    """기존 파서 API. 검증 오류는 행 위치와 함께 반환한다."""
    rows: list[RequestRow] = []
    for index, raw in enumerate(parse_pasted_raw(text), 1):
        try:
            rows.append(raw.validated())
        except ValueError as exc:
            raise ValueError(f"{index}행: {exc}") from exc
    return rows
