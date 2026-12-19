"""월별 재직 근거와 명시적 상태 변경으로 소방서 재직 기간을 읽는다."""

import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from functools import lru_cache

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.models import (
    BalanceRecord,
    BalanceRevision,
    LedgerOperation,
    MonthlySnapshot,
    Person,
)
from app.services.dates import KST, current_month, validate_month
from app.services.history import stored_profile

_EvidenceMap = dict[int, dict[str, tuple[datetime, int, str]]]
_RememberFn = Callable[[int, str, datetime | None, int, str], None]


def _month_index(month: str) -> int:
    return int(month[:4]) * 12 + int(month[5:]) - 1


def _short_month(index: int) -> str:
    year, month = divmod(index, 12)
    return f"{year % 100:02d}/{month + 1:02d}"


def _period(start: int, end: int, *, ongoing: bool = False) -> str:
    years, months = divmod(end - start + 1, 12)
    duration = " ".join(
        part for part in (f"{years}년" if years else "", f"{months}개월" if months else "") if part
    )
    return f"{duration} ({_short_month(start)} ~ {'' if ongoing else _short_month(end)})"


def _load_record_evidence(db: Session, ids: list[int], remember: _RememberFn) -> None:
    # ORM 객체 없이 필요한 열만 읽는다. 검수 화면처럼 전체 인원을 한 번에 볼 때의 비용을 줄인다.
    records = db.execute(
        select(
            BalanceRecord.person_id,
            MonthlySnapshot.month,
            BalanceRecord.observed_at,
            BalanceRecord.id,
            BalanceRecord.profile_data,
            BalanceRecord.amount,
            BalanceRecord.provenance,
        )
        .join(MonthlySnapshot, MonthlySnapshot.id == BalanceRecord.snapshot_id)
        .where(BalanceRecord.person_id.in_(ids))
    )
    # 같은 조회에서 반복되는 원문만 재사용한다. 이관 자료의 지급액별 상태는 따로 해석한다.
    read_profile = lru_cache(maxsize=4096)(stored_profile)
    for person_id, month, observed_at, record_id, profile_data, amount, provenance in records:
        profile = read_profile(profile_data, amount, provenance)
        if profile.get("account_type") == "person":
            remember(person_id, month, observed_at, record_id, profile.get("status", ""))


def _load_monthly_people(db: Session, ids: list[int]) -> dict[tuple[int, str], int]:
    # 번호 재사용·과거 삽입·이후 정정은 원래 월간 작업의 인원 연결을 바꾸면 안 된다.
    # 월간 확정이 만든 최초 revision의 작업 ID와 인원 ID를 사용한다.
    monthly_people: dict[tuple[int, str], int] = {}
    originals = db.execute(
        select(BalanceRevision.operation_id, BalanceRecord.person_id, BalanceRevision.data_json)
        .join(BalanceRecord, BalanceRecord.id == BalanceRevision.record_id)
        .join(LedgerOperation, LedgerOperation.id == BalanceRevision.operation_id)
        .where(
            BalanceRecord.person_id.in_(ids),
            BalanceRevision.version == 1,
            LedgerOperation.kind == "monthly",
        )
    )
    for operation_id, person_id, raw in originals:
        try:
            original = json.loads(raw)
            profile = original.get("profile", {})
            point_no = profile.get("point_no")
            if profile.get("account_type") == "person" and isinstance(point_no, str):
                monthly_people[(operation_id, point_no)] = person_id
        except (TypeError, ValueError, AttributeError):
            continue
    return monthly_people


def _apply_operation(
    operation: LedgerOperation,
    monthly_people: dict[tuple[int, str], int],
    evidence: _EvidenceMap,
    remember: _RememberFn,
) -> None:
    try:
        details = json.loads(operation.detail_json)
        changes = details.get("changes", [])
        month = operation.created_at.replace(tzinfo=UTC).astimezone(KST).strftime("%Y-%m")
        if operation.kind == "monthly":
            # 과거 월 확정도 현재 상태를 바꾼다. 장부 월과 별도로 실제 변경 월을 읽는다.
            # 같은 상태 유지는 새 복귀·비재직 전환으로 세지 않는다.
            for change in changes:
                pid = monthly_people.get((operation.id, change.get("point_no", "")))
                status = {"new": "active", "returned": "active", "deactivated": "inactive"}.get(
                    change.get("action")
                )
                before = change.get("before") or {}
                if pid is not None and status and before.get("status") != status:
                    remember(pid, month, operation.created_at, operation.id, status)
            return
        pid = details.get("person_id")
        if pid not in evidence:
            return
        for change in changes:
            before, after = change.get("before"), change.get("after", {})
            if after.get("account_type") != "person" or (
                before and before.get("status") == after.get("status")
            ):
                continue
            remember(pid, month, operation.created_at, operation.id, after.get("status", ""))
    except (TypeError, ValueError, AttributeError):
        return


def _format_person_tenure(
    months: list[tuple[str, tuple[datetime, int, str]]], current_status: str, end_now: int
) -> str | None:
    if not months:
        return None
    current_unknown = months[-1][1][2] != current_status
    periods: list[str] = []
    start: int | None = None
    for month, (_, _, status) in months:
        index = _month_index(month)
        if status == "active" and start is None:
            start = index
        elif status == "inactive" and start is not None:
            periods.append(_period(start, index - 1))
            start = None
    if current_unknown:
        periods.append("최근 재직 기간 미확인")
    elif start is not None:
        periods.append(_period(start, end_now, ongoing=True))
    return ", ".join(reversed(periods)) if periods else None


def tenure_labels(
    db: Session, people: Sequence[Person], *, through_month: str | None = None
) -> dict[int, str]:
    """인원 수에 비례하는 추가 쿼리 없이 기간을 계산한다. 공백 월에 기록을 만들지 않는다.

    비재직 근거가 없으면 월 사이 공백을 연결한다. 첫 관측 이전 기간은 추정하지 않으며,
    마지막 근거와 현재 상태가 충돌하면 최근 기간만 미확인으로 두고 종료된 기간은 보존한다.
    """
    cutoff = validate_month(through_month or current_month())
    ids = [person.id for person in people if person.account_type == "person"]
    result = {person.id: "-" if person.account_type == "shared" else "미확인" for person in people}
    if not ids:
        return result
    # 월별로 마지막 명시적 상태를 사용한다. 이관 기록은 해당 월의 지급액 계약을 따른다.
    evidence: _EvidenceMap = {pid: {} for pid in ids}

    earliest = datetime.min.replace(tzinfo=UTC)

    def remember(pid: int, month: str, at: datetime | None, order: int, status: str) -> None:
        if month > cutoff or status not in {"active", "inactive"}:
            return
        value = (at.replace(tzinfo=UTC) if at else earliest, order, status)
        old = evidence[pid].get(month)
        if old is None or value[:2] >= old[:2]:
            evidence[pid][month] = value

    _load_record_evidence(db, ids, remember)
    monthly_people = _load_monthly_people(db, ids)
    monthly_ids = {operation_id for operation_id, _point_no in monthly_people}
    operations = db.scalars(
        select(LedgerOperation).where(
            or_(
                and_(
                    LedgerOperation.kind == "profile",
                    func.json_extract(LedgerOperation.detail_json, "$.person_id").in_(ids),
                ),
                and_(LedgerOperation.kind == "monthly", LedgerOperation.id.in_(monthly_ids)),
            ),
        )
    )
    for operation in operations:
        _apply_operation(operation, monthly_people, evidence, remember)
    end_now = _month_index(cutoff)
    for person in people:
        formatted = _format_person_tenure(
            sorted(evidence.get(person.id, {}).items()), person.status, end_now
        )
        if formatted:
            result[person.id] = formatted
    return result
