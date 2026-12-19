"""원문을 보존하는 검수와 확정 승인 fingerprint. 영속 초안에서도 같은 계약을 재사용한다."""

import hashlib
import json
import re
from collections.abc import Collection
from dataclasses import dataclass, field, replace

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload
from starlette.datastructures import FormData

from app.config import get_settings
from app.models import (
    BalanceAdjustment,
    BalanceRecord,
    LedgerState,
    MonthlySnapshot,
    Person,
    Team,
)
from app.services.absent_carries import matches_binding
from app.services.balance import compute_total, previous_totals
from app.services.carry_inputs import carry_input_state, parse_carry_input
from app.services.dates import current_month, validate_month
from app.services.identifiers import format_point_no, normalize_point_no
from app.services.import_notes import normalize_notice
from app.services.parsing import MAX_REQUEST_ROWS, ROW_FIELDS, RawRequestRow, stored_row
from app.services.request_profiles import decode, prepare, reset_target
from app.services.sync import ABSENT_ACTIONS, ACTION_DEACTIVATED, RequestRow, SyncAnalysis, analyze
from app.services.validation import (
    parse_balance,
    parse_expected_count,
    parse_expected_total,
    parse_money,
)


@dataclass
class Review:
    raw_rows: list[RawRequestRow]
    import_notice: str = ""
    month: str = ""
    rows: list[RequestRow] = field(default_factory=list)
    analysis: SyncAnalysis = field(default_factory=lambda: SyncAnalysis(changes=[]))
    errors: dict[str, str] = field(default_factory=dict)
    error_fields: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    prev_totals: dict[str, int] = field(default_factory=dict)
    token: str = ""
    digest: str = ""
    request_amount: int = 0
    input_amount: int | None = None
    previous_count: int | None = None
    previous_amount: int | None = None
    candidates: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    pending_links: dict[str, str] = field(default_factory=dict)
    row_states: dict[str, str] = field(default_factory=dict)
    profile_differences: dict[str, dict[str, dict[str, object]]] = field(default_factory=dict)
    pending_profiles: dict[str, str] = field(default_factory=dict)
    new_teams: list[str] = field(default_factory=list)
    linked_people: dict[str, int] = field(default_factory=dict)


_ROW_FORM_FIELD = re.compile(
    r"(?:point_no|personal_no|name|team|grade|amount|note|account_type|carry|row_id)_([0-9]+)"
)


def raw_rows_from_form(form: FormData, *, clear_source_issues: bool = False) -> list[RawRequestRow]:
    indices = sorted({int(match[1]) for key in form if (match := _ROW_FORM_FIELD.fullmatch(key))})
    if len(indices) > MAX_REQUEST_ROWS:
        raise ValueError(f"요청서는 최대 {MAX_REQUEST_ROWS}행까지 처리할 수 있습니다.")
    rows = []
    for i in indices:
        values = {key: str(form.get(f"{key}_{i}", "")) for key in ROW_FIELDS}
        row = RawRequestRow(
            **values,
            source_cells=(),
            carry=str(form.get(f"carry_{i}", "")),
            link_state=str(form.get(f"link_state_{i}", "")),
            profile_review=str(form.get(f"profile_review_{i}", "")),
            source_line=str(form.get(f"source_line_{i}", "")),
            source_warning=str(form.get(f"source_warning_{i}", "")),
            source_issue="" if clear_source_issues else str(form.get(f"source_issue_{i}", "")),
        )
        supplied_id = str(form.get(f"row_id_{i}", ""))
        if supplied_id:
            row.row_id = supplied_id
        rows.append(row)
    return rows


def deactivated_from_form(form: FormData) -> dict[str, str]:
    """두 비재직 구역 모두 기존 폼·초안 키를 사용해 이전 초안을 보존한다."""
    return {
        key.removeprefix("deactivated_carry_"): str(value)
        for key, value in form.multi_items()
        if key.startswith("deactivated_carry_")
    }


def canonical_money(value: str, *, balance: bool = False, expected: bool = False) -> str:
    """승인·재전송 비교에서만 유효 금액의 표시 차이를 제거한다. 원문은 보존한다."""
    try:
        if balance:
            return str(parse_balance(value))
        if expected:
            return str(parse_expected_total(value, max_rows=MAX_REQUEST_ROWS))
        return str(parse_money(value))
    except ValueError:
        return value


def canonical_row(row: RawRequestRow, *, include_carry: bool = False) -> dict[str, str]:
    value = {k: v for k, v in stored_row(row).items() if k != "source_line"}
    if not row.source_warning:
        value.pop("source_warning")
    value["amount"] = canonical_money(row.amount)
    if include_carry:
        value["carry"] = canonical_money(row.carry, balance=True)
    else:
        value.pop("carry")
    return value


def database_fingerprint(db: Session) -> str:
    """분석에 영향을 주는 전체 프로필·기록 상태. 공개 토큰에는 이 해시만 담는다."""
    people = db.execute(
        select(
            Person.id,
            Person.version,
            Person.point_no,
            Person.personal_no,
            Person.name,
            Person.grade,
            Person.status,
            Person.account_type,
            Person.team_id,
            Person.current_carry_balance,
            Person.current_amount,
        ).order_by(Person.id)
    ).all()
    teams = db.execute(select(Team.id, Team.name, Team.color).order_by(Team.id)).all()
    # 월별 집계 쿼리로 수만 행의 과거 기록을 Python으로 끌어오지 않고 변경을 감지한다.
    balances = db.execute(
        select(
            BalanceRecord.snapshot_id,
            func.count(BalanceRecord.id),
            func.coalesce(func.max(BalanceRecord.id), 0),
            func.coalesce(func.sum(BalanceRecord.version), 0),
            func.coalesce(func.sum(BalanceRecord.carry_balance), 0),
            func.coalesce(func.sum(BalanceRecord.amount), 0),
            func.coalesce(func.sum(BalanceRecord.usage), 0),
            func.coalesce(func.sum(BalanceRecord.total), 0),
        )
        .group_by(BalanceRecord.snapshot_id)
        .order_by(BalanceRecord.snapshot_id)
    ).all()
    adjustments = db.execute(
        select(
            BalanceAdjustment.month,
            func.count(BalanceAdjustment.id),
            func.coalesce(func.max(BalanceAdjustment.id), 0),
            func.coalesce(func.sum(BalanceAdjustment.total), 0),
        )
        .group_by(BalanceAdjustment.month)
        .order_by(BalanceAdjustment.month)
    ).all()
    months = db.execute(
        select(
            MonthlySnapshot.id,
            MonthlySnapshot.month,
            MonthlySnapshot.status,
            MonthlySnapshot.version,
        ).order_by(MonthlySnapshot.id)
    ).all()
    version = db.scalar(select(LedgerState.version).where(LedgerState.id == 1))
    value = [
        version,
        *[[list(r) for r in group] for group in (people, teams, balances, adjustments, months)],
    ]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt="pointbook-monthly-review-v1")


def matches_token(token: str, digest: str) -> bool:
    try:
        return bool(_serializer().loads(token, max_age=7200) == digest)
    except BadSignature:
        return False


def new_month_error(db: Session, month: str, request_points: Collection[str]) -> str | None:
    try:
        validate_month(month)
    except ValueError as exc:
        return str(exc)
    latest = db.scalar(select(func.max(MonthlySnapshot.month)))
    if latest and month <= latest:
        if db.scalar(select(MonthlySnapshot.id).where(MonthlySnapshot.month == month)):
            return f"{month} 월은 이미 처리되었습니다. 정정 경로를 이용해 주세요."
        return (
            "최신 확정 월 이전에는 일반 확정을 할 수 없습니다. 과거 삽입은 정정 경로를 이용하세요."
        )
    # 이후 월의 현재 보정·신규 등록 관측보다 앞선 일반 확정은 현재 잔액을 과거 값으로 덮고
    # 관측 없던 달의 기록을 만든다. 같은 월은 직전 잔액 계산이 관측 시각을 따른다.
    # 확정이 기록을 쓰는 계정만 본다: 일반 인원은 요청서 유무와 관계없이 기록되지만
    # 요청서에 없는 공용계정은 analyze()가 제외하므로 기록·잔액이 바뀌지 않는다.
    later = db.execute(
        select(Person.name, Person.point_no, func.max(BalanceAdjustment.month))
        .join(BalanceAdjustment, BalanceAdjustment.person_id == Person.id)
        .where(
            BalanceAdjustment.month > month,
            or_(Person.account_type == "person", Person.point_no.in_(request_points)),
        )
        .group_by(Person.id)
        .order_by(func.max(BalanceAdjustment.month).desc(), Person.name, Person.id)
    ).all()
    if later:
        names = ", ".join(
            f"{name}({format_point_no(point_no)}, {observed})"
            for name, point_no, observed in later[:5]
        )
        more = f" 외 {len(later) - 5}명" if len(later) > 5 else ""
        return (
            f"{month}보다 이후 월에 잔액 보정·신규 등록 관측이 있어 일반 확정을 할 수 없습니다: "
            f"{names}{more}. 이 관측 월 이상으로 처리 월을 선택하세요."
        )
    return None


def _build_people_indexes(
    people: list[Person],
) -> tuple[
    dict[str, list[Person]],
    dict[str, list[Person]],
    dict[tuple[str, str, str], list[Person]],
    dict[str, Person],
]:
    by_name: dict[str, list[Person]] = {}
    by_personal: dict[str, list[Person]] = {}
    by_identity: dict[tuple[str, str, str], list[Person]] = {}
    for person in people:
        by_name.setdefault(person.name.strip(), []).append(person)
        if person.personal_no:
            by_personal.setdefault(person.personal_no.strip(), []).append(person)
            by_identity.setdefault(
                (person.name.strip(), person.personal_no.strip(), person.account_type), []
            ).append(person)
    by_point = {person.point_no: person for person in people}
    return by_name, by_personal, by_identity, by_point


def _try_normalize_point(point_no: str) -> str:
    try:
        return normalize_point_no(point_no)
    except ValueError:
        return ""


def _reconcile_link_state(
    raw_index: int,
    raw: RawRequestRow,
    exact: list[Person],
    signature: str,
    result: Review,
) -> str:
    automatic = re.fullmatch(r"auto:([0-9]{8}):([a-f0-9]{64})", raw.link_state)
    manual = re.fullmatch(r"manual:([0-9]{8})", raw.link_state)
    normalized_point = _try_normalize_point(raw.point_no)
    if raw.link_state not in {"", "manual", "new"} and not automatic and not manual:
        result.errors[raw.row_id] = "인원 연결 상태를 확인하세요."
        result.error_fields[raw.row_id] = f"point_no_{raw_index}"
    if manual and normalized_point != manual[1]:
        raw.link_state, raw.carry = "manual", ""
    if automatic:
        if normalized_point != automatic[1]:
            # 직접 번호를 바꾸거나 비우면 그 선택을 유지한다.
            raw.link_state, raw.carry = "manual", ""
        elif signature != automatic[2] or len(exact) != 1 or exact[0].point_no != normalized_point:
            raw.point_no, raw.link_state, raw.carry = "", "", ""
    if (
        not raw.point_no.strip()
        and raw.link_state != "new"
        and not raw.link_state.startswith("manual")
        and not raw.source_issue
        and len(exact) == 1
    ):
        raw.point_no = exact[0].point_no
        raw.link_state = f"auto:{raw.point_no}:{signature}"
    if raw.point_no.strip() and normalized_point and raw.link_state in {"", "manual"}:
        raw.link_state = f"manual:{normalized_point}"
    return _try_normalize_point(raw.point_no)


def _resolve_raw_row(
    raw_index: int,
    raw: RawRequestRow,
    indexes: tuple[
        dict[str, list[Person]],
        dict[str, list[Person]],
        dict[tuple[str, str, str], list[Person]],
        dict[str, Person],
    ],
    result: Review,
    request_points: set[str],
) -> None:
    _, _, by_identity, by_point = indexes
    identity = (raw.name.strip(), raw.personal_no.strip(), raw.account_type)
    exact = by_identity.get(identity, []) if all(identity) else []
    signature = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    point = _reconcile_link_state(raw_index, raw, exact, signature, result)
    if point:
        request_points.add(point)
    linked_person = by_point.get(point)
    if raw.link_state == "new" and linked_person:
        result.errors[raw.row_id] = "이미 등록된 포인트번호입니다. 기존 인원을 연결하세요."
        result.error_fields[raw.row_id] = f"point_no_{raw_index}"
    # 발급 전 첫 입력과 이미 발급된 신규 계정의 변경을 구분한다.
    if raw.profile_review.startswith("issued:"):
        # 입력 중인 오류 원문은 자동 저장한다. 유효한 금액으로 다른 인원에게 넘기지 않는다.
        if (
            raw.profile_review != f"issued:{point}:{signature}" or linked_person
        ) and carry_input_state(raw.carry).status != "error":
            raw.carry = ""
        raw.profile_review = ""
    if linked_person and raw.link_state != "new":
        try:
            differences = prepare(raw, linked_person)
        except ValueError as exc:
            reset_target(raw)
            raw.point_no, raw.link_state, raw.carry = "", "manual", ""
            result.errors[raw.row_id] = str(exc)
            result.error_fields[raw.row_id] = f"point_no_{raw_index}"
            result.row_states[raw.row_id] = "pending"
        else:
            result.linked_people[raw.row_id] = linked_person.id
            result.profile_differences[raw.row_id] = differences
            if any(diff["pending"] for diff in differences.values()):
                result.pending_profiles[raw.row_id] = "기존 정보와 다른 항목의 값을 선택하세요."
            result.row_states[raw.row_id] = (
                "auto" if raw.link_state.startswith("auto:") else "manual"
            )
    else:
        if raw.profile_review:
            old = decode(raw)
            if point and old and old["point_no"] == point:
                raw.point_no, raw.link_state, point = "", "manual", ""
            reset_target(raw)
            raw.carry = ""
        if (
            point
            and not linked_person
            and identity[0]
            and (identity[1] or raw.account_type == "shared")
        ):
            raw.profile_review = f"issued:{point}:{signature}"
        result.row_states[raw.row_id] = "new" if raw.link_state == "new" or point else "pending"
    if not raw.point_no.strip() and not raw.source_issue:
        result.pending_links[raw.row_id] = (
            "동일 이름·개인번호: 인원 선택"
            if len(exact) > 1
            else "포인트번호 입력 필요"
            if raw.link_state == "new"
            else "기존 인원 연결 또는 신규 선택"
        )


def _candidates(
    result: Review, by_name: dict[str, list[Person]], by_personal: dict[str, list[Person]]
) -> None:
    for raw in result.raw_rows:
        matches = {p.id: p for p in by_name.get(raw.name.strip(), [])}
        matches.update({p.id: p for p in by_personal.get(raw.personal_no.strip(), [])})
        result.candidates[raw.row_id] = [
            {
                "value": f"{p.id}:{p.version}",
                "label": f"{p.name} · {p.team.name if p.team else '팀 없음'} · {p.personal_no or '-'} · {p.point_no} · {'재직' if p.status == 'active' else '비재직'} · {'공용' if p.account_type == 'shared' else '일반'}",
            }
            for p in matches.values()
        ]


def _validate_raw_rows(raw_rows: list[RawRequestRow], result: Review) -> None:
    ids: set[str] = set()
    points: dict[str, str] = {}
    for index, raw in enumerate(raw_rows, 1):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", raw.row_id) or raw.row_id in ids:
            result.errors[f"row-{index}"] = f"{index}행: 행 ID가 잘못되었거나 중복되었습니다."
        ids.add(raw.row_id)
        if raw.row_id in result.errors:
            continue
        try:
            if not raw.point_no.strip() and not raw.source_issue:
                result.error_fields[raw.row_id] = f"point_no_{index - 1}"
                raise ValueError(result.pending_links[raw.row_id])
            row = raw.validated()
            # prepare가 검증한 비교 결과에서만 빈 값의 명시 선택을 파생한다.
            differences = result.profile_differences.get(raw.row_id, {})
            for field_name in ("team", "grade"):
                difference = differences.get(field_name, {})
                setattr(
                    row,
                    f"clear_{field_name}",
                    difference.get("choice") == "incoming" and difference.get("incoming") == "",
                )
            if row.point_no in points:
                result.error_fields[raw.row_id] = f"point_no_{index - 1}"
                raise ValueError("중복된 포인트번호입니다.")
            points[row.point_no] = raw.row_id
            result.rows.append(row)
        except ValueError as exc:
            result.errors[raw.row_id] = f"{index}행: {exc}"
            error_field = getattr(exc, "field", None)
            if error_field:
                result.error_fields[raw.row_id] = f"{error_field}_{index - 1}"
    if len(result.rows) == len(raw_rows):
        result.input_amount = sum(row.amount for row in result.rows)
    else:
        try:
            result.input_amount = sum(parse_money(row.amount) for row in raw_rows)
        except ValueError:
            pass  # 오류 금액은 0원으로 합산하지 않는다.


def _check_expected_totals(result: Review, expected_count: str, expected_amount: str) -> None:
    for key, value, actual, label in (
        ("expected_count", expected_count, len(result.rows), "기대 인원"),
        ("expected_amount", expected_amount, result.request_amount, "기대 총액"),
    ):
        if not value.strip():
            continue
        try:
            expected = (
                parse_expected_count(value, max_rows=MAX_REQUEST_ROWS)
                if key == "expected_count"
                else parse_expected_total(value, max_rows=MAX_REQUEST_ROWS)
            )
            if expected != actual:
                result.warnings.append(
                    f"{label}과 요청서 합계가 일치하지 않습니다. 원본을 대조해 주세요."
                )
        except ValueError as exc:
            result.errors[key] = str(exc)
            result.error_fields[key] = key


def _apply_analysis_and_warnings(
    db: Session,
    month: str,
    result: Review,
    by_point: dict[str, Person],
    expected_count: str,
    expected_amount: str,
) -> None:
    try:
        result.analysis = analyze(db, result.rows)
    except ValueError as exc:
        result.errors["analysis"] = str(exc)
        for index, row in enumerate(result.rows):
            type_target = by_point.get(row.point_no)
            if type_target and type_target.account_type != row.account_type:
                result.error_fields["analysis"] = f"account_type_{index}"
                break
        return
    # apply_analysis와 같은 규칙: 확정 때 자동 생성될 미등록 팀을 미리 알린다.
    known_teams = set(db.scalars(select(Team.name)))
    result.new_teams = sorted(
        {
            change.team_name
            for change in result.analysis.changes
            if change.action not in ABSENT_ACTIONS
            and not change.clear_team
            and change.team_name
            and change.team_name not in known_teams
        }
    )
    result.request_amount = sum(row.amount for row in result.rows)
    latest = db.scalar(select(func.max(MonthlySnapshot.month)))
    if latest:
        prior = db.execute(
            select(func.count(BalanceRecord.id), func.sum(BalanceRecord.amount))
            .join(MonthlySnapshot)
            .where(MonthlySnapshot.month == latest)
        ).one()
        result.previous_count, result.previous_amount = prior[0], prior[1] or 0
        y, m = (int(part) for part in latest.split("-"))
        following = f"{y + (m == 12):04d}-{m % 12 + 1:02d}"
        if month != following:
            result.warnings.append("기록 없는 달이 있습니다. 실제 요청서의 처리 월을 확인하세요.")
        if (
            result.previous_amount
            and abs(result.request_amount - result.previous_amount) * 2 >= result.previous_amount
        ):
            result.warnings.append("최근 확정 월 대비 충전 총액이 50% 이상 달라졌습니다.")
    if month > current_month():
        result.warnings.append("미래 월을 선택했습니다. 요청서의 대상 월을 다시 확인하세요.")
    deactivated = sum(c.action == ACTION_DEACTIVATED for c in result.analysis.changes)
    if deactivated:
        result.warnings.append(
            f"요청서에서 빠진 일반 인원 {deactivated}명이 비재직 후보입니다. 인식 누락이나 부분 요청서가 아닌지 확인하세요."
        )
    _check_expected_totals(result, expected_count, expected_amount)


def _sign_review(
    db: Session,
    month: str,
    raw_rows: list[RawRequestRow],
    expected_count: str,
    expected_amount: str,
    import_notice: str,
    result: Review,
) -> None:
    payload = {
        "month": month,
        "rows": [canonical_row(r) for r in raw_rows],
        "expected_count": expected_count,
        "expected_amount": canonical_money(expected_amount, expected=True),
        "database": database_fingerprint(db),
    }
    if import_notice:
        payload["import_notice"] = import_notice
    result.digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    if not result.errors and not result.pending_profiles:
        result.token = _serializer().dumps(result.digest)


def review_rows(
    db: Session,
    month: str,
    raw_rows: list[RawRequestRow],
    expected_count: str = "",
    expected_amount: str = "",
    *,
    import_notice: str = "",
    preview: bool = True,
) -> Review:
    # 제출 원문은 재전송 대조에도 쓰므로 보완은 복사본에만 적용한다.
    raw_rows = [replace(raw) for raw in raw_rows]
    import_notice = normalize_notice(import_notice)
    result = Review(raw_rows=raw_rows, month=month, import_notice=import_notice)
    result.warnings.extend(row.source_warning for row in raw_rows if row.source_warning)
    if import_notice:
        result.warnings.append("사진 대조 안내와 원문을 확인하세요.")
    people = (
        list(db.scalars(select(Person).options(joinedload(Person.team)).order_by(Person.id)))
        if raw_rows
        else []
    )
    indexes = _build_people_indexes(people)
    request_points: set[str] = set()
    for raw_index, raw in enumerate(raw_rows):
        multiline = next(
            (
                key
                for key in (
                    "name",
                    "personal_no",
                    "point_no",
                    "team",
                    "grade",
                    "carry",
                    "amount",
                    "account_type",
                )
                if "\n" in getattr(raw, key) or "\r" in getattr(raw, key)
            ),
            None,
        )
        if multiline:
            result.errors[raw.row_id] = (
                f"{raw_index + 1}행: 비고 외의 칸은 한 줄로 입력하세요. 원문과 대조한 뒤 줄바꿈을 수정하세요."
            )
            result.error_fields[raw.row_id] = f"{multiline}_{raw_index}"
            result.row_states[raw.row_id] = "pending"
            continue
        _resolve_raw_row(raw_index, raw, indexes, result, request_points)
    month_error = new_month_error(db, month, request_points)
    if month_error:
        result.errors["month"] = month_error
        result.error_fields["month"] = "month"
    if not raw_rows:
        result.errors["rows"] = "인원 행이 없습니다."
    _validate_raw_rows(raw_rows, result)
    if not result.errors:
        _apply_analysis_and_warnings(db, month, result, indexes[3], expected_count, expected_amount)
    # 저장 후 리디렉션할 때는 다음 GET이 화면용 후보와 참고 잔액을 읽는다.
    # 즉시 보여 줄 오류가 있으면 연결된 행의 참고값도 빠뜨리지 않는다.
    display = preview or bool(result.errors)
    if display:
        _candidates(result, indexes[0], indexes[1])
    if not month_error and people:
        targets = (
            None
            if display
            else [
                p.id
                for p in people
                if p.account_type == "person" and p.point_no not in request_points
            ]
        )
        totals = previous_totals(db, month, targets) if targets is None or targets else {}
        result.prev_totals = {
            person.point_no: totals[person.id] for person in people if person.id in totals
        }
    if not result.errors:
        _sign_review(db, month, raw_rows, expected_count, expected_amount, import_notice, result)
    return result


def carry_values(
    review: Review, deactivated: dict[str, str], bindings: dict[str, str] | None = None
) -> tuple[dict[str, int], dict[str, str]]:
    values: dict[str, int] = {}
    errors: dict[str, str] = {}
    for index, (raw, row) in enumerate(zip(review.raw_rows, review.rows, strict=True)):
        try:
            carry = parse_balance(raw.carry, label="이월 잔액")
            compute_total(row.amount, carry)
            values[row.point_no] = carry
        except ValueError as exc:
            errors[raw.row_id] = f"{row.name}: {exc}"
            review.error_fields[raw.row_id] = f"carry_{index}"
    for change in review.analysis.changes:
        if change.action in ABSENT_ACTIONS:
            try:
                if not matches_binding(
                    (bindings or {}).get(change.point_no, ""), review.month, change
                ):
                    raise ValueError(
                        "이월 잔액의 인원·월 연결이 변경되었습니다. 다시 입력해 주세요."
                    )
                values[change.point_no] = parse_carry_input(
                    deactivated.get(change.point_no, ""),
                    previous_total=review.prev_totals.get(change.point_no),
                )
            except ValueError as exc:
                errors[change.point_no] = f"{change.name}: {exc}"
                review.error_fields[change.point_no] = f"deactivated_carry_{change.point_no}"
    return values, errors
