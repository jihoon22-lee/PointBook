"""월간 기록과 명시적 잔액 관측의 시간 순서·정정판을 한 번에 조회한다."""

import json
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Integer,
    Select,
    and_,
    case,
    func,
    literal,
    or_,
    select,
    type_coerce,
    union_all,
)
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session
from sqlalchemy.sql.selectable import Subquery

from app.models import (
    BalanceAdjustment,
    BalanceRecord,
    BalanceRevision,
    LedgerOperation,
    MonthlySnapshot,
)
from app.services.dates import validate_month
from app.services.history import monthly_profile


@dataclass(frozen=True)
class Observation:
    person_id: int
    month: str
    total: int
    carry_balance: int | None
    amount: int | None
    usage: int | None
    profile: dict[str, Any]
    provenance: str
    kind: str
    observed_at: datetime | None
    record_id: int | None
    adjustment_id: int | None
    version: int
    note: str
    previous_monthly_status: str | None = None
    previous_monthly_type: str | None = None
    monthly_action: str | None = None


def _monthly_query(
    operation_id: int | None, person_ids: Collection[int] | None = None
) -> Select[Any]:
    if operation_id is None:
        stmt = select(
            BalanceRecord.person_id.label("person_id"),
            MonthlySnapshot.month.label("month"),
            BalanceRecord.total,
            BalanceRecord.carry_balance,
            BalanceRecord.amount,
            BalanceRecord.usage,
            BalanceRecord.profile_data,
            BalanceRecord.provenance,
            literal("monthly").label("kind"),
            BalanceRecord.observed_at,
            BalanceRecord.id.label("record_id"),
            literal(None, Integer).label("adjustment_id"),
            BalanceRecord.version,
            BalanceRecord.note,
            BalanceRecord.id.label("order_id"),
            literal(0).label("kind_order"),
            BalanceRecord.id.label("source_id"),
        ).join(MonthlySnapshot, MonthlySnapshot.id == BalanceRecord.snapshot_id)
        if person_ids is not None:
            stmt = stmt.where(BalanceRecord.person_id.in_(person_ids))
        return stmt
    # (record_id, version) 고유 인덱스로 각 원본의 상한 이내 마지막 정정판만 읽는다.
    # 현재 원본의 금액이나 최신 버전으로 이전 작업 시점의 값을 대신하지 않는다.
    revision_id = (
        select(BalanceRevision.id)
        .where(
            BalanceRevision.record_id == BalanceRecord.id,
            or_(
                BalanceRevision.operation_id.is_(None), BalanceRevision.operation_id <= operation_id
            ),
        )
        .order_by(BalanceRevision.version.desc())
        .limit(1)
        .correlate(BalanceRecord)
        .scalar_subquery()
    )
    data = BalanceRevision.data_json
    raw_time = func.replace(func.json_extract(data, "$.observed_at"), "T", " ")
    fractional_time = case((func.instr(raw_time, ".") > 0, raw_time), else_=raw_time.concat("."))
    stmt = (
        select(
            BalanceRecord.person_id.label("person_id"),
            func.json_extract(data, "$.month").label("month"),
            *[
                func.json_extract(data, f"$.{key}").label(key)
                for key in ("total", "carry_balance", "amount", "usage")
            ],
            func.json_extract(data, "$.profile").label("profile_data"),
            func.json_extract(data, "$.provenance").label("provenance"),
            literal("monthly").label("kind"),
            type_coerce(
                func.substr(fractional_time.concat("000000"), 1, 26),
                DateTime,
            ).label("observed_at"),
            BalanceRecord.id.label("record_id"),
            literal(None, Integer).label("adjustment_id"),
            BalanceRevision.version,
            func.json_extract(data, "$.note").label("note"),
            BalanceRecord.id.label("order_id"),
            literal(0).label("kind_order"),
            BalanceRevision.id.label("source_id"),
        )
        .select_from(BalanceRecord)
        .join(BalanceRevision, BalanceRevision.id == revision_id)
    )
    if person_ids is not None:
        stmt = stmt.where(BalanceRecord.person_id.in_(person_ids))
    return stmt


def _latest_monthly(
    monthly: Subquery,
    through_month: str | None,
    before_month: str | None,
    before_at: datetime | None,
) -> Subquery:
    """긴 비고·프로필을 정렬하지 않고 인원마다 마지막 월간 기록의 ID만 먼저 고른다."""
    candidates = select(
        monthly.c.record_id,
        func.row_number()
        .over(partition_by=monthly.c.person_id, order_by=monthly.c.month.desc())
        .label("position"),
    )
    if through_month is not None:
        candidates = candidates.where(monthly.c.month <= validate_month(through_month))
    if before_month is not None:
        candidates = candidates.where(monthly.c.month < validate_month(before_month))
    elif before_at is not None:
        candidates = candidates.where(
            or_(monthly.c.observed_at.is_(None), monthly.c.observed_at < before_at)
        )
    ranked = candidates.subquery()
    ids = select(ranked.c.record_id).where(ranked.c.position == 1)
    return select(monthly).where(monthly.c.record_id.in_(ids)).subquery()


def _with_previous_monthly(
    monthly: Subquery, month: str | None, operation_id: int | None
) -> Select[Any]:
    if month is None:
        return select(
            monthly,
            literal(None).label("previous_profile_data"),
            literal(None).label("previous_amount"),
            literal(None).label("previous_provenance"),
        )
    # 단일 월 조회도 직전 실제 월간 기록을 기준으로 전환을 판별해야 한다.
    # 정정판 상한을 적용한 ID에만 lag를 계산한 뒤 선택한 월의 프로필만 읽는다.
    pairs = (
        select(
            monthly.c.record_id,
            monthly.c.month,
            func.lag(monthly.c.source_id)
            .over(partition_by=monthly.c.person_id, order_by=monthly.c.month)
            .label("previous_id"),
        )
        .where(monthly.c.month <= month)
        .subquery()
    )
    if operation_id is None:
        previous = BalanceRecord.__table__.alias()
        profile_data: ColumnElement[Any] = previous.c.profile_data
        amount: ColumnElement[Any] = previous.c.amount
        provenance: ColumnElement[Any] = previous.c.provenance
    else:
        previous = BalanceRevision.__table__.alias()
        profile_data = func.json_extract(previous.c.data_json, "$.profile")
        amount = func.json_extract(previous.c.data_json, "$.amount")
        provenance = func.json_extract(previous.c.data_json, "$.provenance")
    return (
        select(
            monthly,
            profile_data.label("previous_profile_data"),
            amount.label("previous_amount"),
            provenance.label("previous_provenance"),
        )
        .join(pairs, pairs.c.record_id == monthly.c.record_id)
        .outerjoin(previous, previous.c.id == pairs.c.previous_id)
        .where(pairs.c.month == month)
    )


def _source(
    monthly: Subquery,
    operation_id: int | None = None,
    *,
    person_ids: Collection[int] | None = None,
    month: str | None = None,
) -> Subquery:
    monthly_with_previous = _with_previous_monthly(monthly, month, operation_id)
    adjustments = select(
        BalanceAdjustment.person_id,
        BalanceAdjustment.month,
        BalanceAdjustment.total,
        literal(None, Integer).label("carry_balance"),
        literal(None, Integer).label("amount"),
        literal(None, Integer).label("usage"),
        BalanceAdjustment.profile_data,
        literal("manual_correction").label("provenance"),
        literal("adjustment").label("kind"),
        BalanceAdjustment.observed_at,
        literal(None, Integer).label("record_id"),
        BalanceAdjustment.id.label("adjustment_id"),
        literal(1).label("version"),
        BalanceAdjustment.note,
        BalanceAdjustment.id.label("order_id"),
        literal(1).label("kind_order"),
        literal(None, Integer).label("source_id"),
        literal(None).label("previous_profile_data"),
        literal(None).label("previous_amount"),
        literal(None).label("previous_provenance"),
    )
    if person_ids is not None:
        adjustments = adjustments.where(BalanceAdjustment.person_id.in_(person_ids))
    if operation_id is not None:
        if operation_id < 0:
            raise ValueError("정정판 작업 번호는 0 이상이어야 합니다.")
        adjustments = adjustments.where(BalanceAdjustment.operation_id <= operation_id)
    return union_all(monthly_with_previous, adjustments).subquery()


def _profile(raw: Any, parsed: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """당시 정보 JSON. 같은 조회 안에서 반복되는 원문은 한 번만 해석한다(결과는 읽기 전용)."""
    text = raw or "{}"
    if not isinstance(text, str):
        return {}
    if text not in parsed:
        try:
            value = json.loads(text)
        except ValueError:
            value = {}
        parsed[text] = value if isinstance(value, dict) else {}
    return parsed[text]


def _read(
    row: RowMapping,
    parsed: dict[str, dict[str, Any]],
    *,
    previous_monthly: dict[int, dict[str, Any]] | None = None,
    actions: dict[tuple[str, str], str] | None = None,
) -> Observation:
    profile = monthly_profile(
        _profile(row["profile_data"], parsed), row["amount"], row["provenance"]
    )
    previous: dict[str, Any] = {}
    action = None
    if row["kind"] == "monthly":
        if previous_monthly is not None:
            previous = previous_monthly.get(row["person_id"], {})
            previous_monthly[row["person_id"]] = profile
        elif row["previous_profile_data"]:
            previous = monthly_profile(
                _profile(row["previous_profile_data"], parsed),
                row["previous_amount"],
                row["previous_provenance"],
            )
        # 확정 당시 번호로 연결한다. 이후 번호 변경·개별 복귀에도 실제 전환 사실을 유지한다.
        if actions and row["provenance"] == "observed":
            action = actions.get((row["month"], profile.get("point_no", "")))
    return Observation(
        person_id=row["person_id"],
        month=row["month"],
        total=row["total"],
        carry_balance=row["carry_balance"],
        amount=row["amount"],
        usage=row["usage"],
        profile=profile,
        provenance=row["provenance"] or "unknown",
        kind=row["kind"],
        observed_at=row["observed_at"],
        record_id=row["record_id"],
        adjustment_id=row["adjustment_id"],
        version=row["version"],
        note=row["note"] or "",
        previous_monthly_status=previous.get("status"),
        previous_monthly_type=previous.get("account_type"),
        monthly_action=action,
    )


def has_later_observation(db: Session, month: str, person_ids: Collection[int]) -> bool:
    """쓰기 직전에는 더 늦은 월별 기록·보정이 하나라도 있는지만 확인한다."""
    if not person_ids:
        return False
    records = (
        select(BalanceRecord.id)
        .join(MonthlySnapshot)
        .where(MonthlySnapshot.month > month, BalanceRecord.person_id.in_(person_ids))
    )
    adjustments = select(BalanceAdjustment.id).where(
        BalanceAdjustment.month > month, BalanceAdjustment.person_id.in_(person_ids)
    )
    return bool(db.scalar(select(or_(records.exists(), adjustments.exists()))))


def latest_observations(
    db: Session,
    *,
    through_month: str | None = None,
    before_month: str | None = None,
    before_at: datetime | None = None,
    person_ids: Collection[int] | None = None,
    operation_id: int | None = None,
) -> dict[int, Observation]:
    """계정별 마지막 실제 관측. 과거가 미확인인 월간 시각 NULL은 같은 달에서 가장 먼저다.

    before_month는 월간 기록을 엄격히 이전 달로 제한한다. before_at이 함께 있으면
    같은 달의 더 이른 보정 관측은 직전 잔액에 사용할 수 있다. 동일 월/시각은 ID,
    ID까지 같으면 보정을 뒤로 정렬한다. 읽기로 빈 달의 관측을 생성하지 않는다.
    """
    monthly = _monthly_query(operation_id, person_ids=person_ids).subquery()
    latest = _latest_monthly(monthly, through_month, before_month, before_at)
    source = _source(latest, operation_id, person_ids=person_ids)
    conditions = []
    if through_month is not None:
        conditions.append(source.c.month <= through_month)
    if before_month is not None:
        prior = source.c.month < before_month
        if before_at is not None:
            prior = or_(
                prior,
                and_(
                    source.c.month == before_month,
                    source.c.kind == "adjustment",
                    source.c.observed_at < before_at,
                ),
            )
        conditions.append(prior)
    elif before_at is not None:
        conditions.append(or_(source.c.observed_at.is_(None), source.c.observed_at < before_at))
    ranked = (
        select(
            source,
            func.row_number()
            .over(
                partition_by=source.c.person_id,
                order_by=(
                    source.c.month.desc(),
                    source.c.observed_at.desc(),
                    source.c.order_id.desc(),
                    source.c.kind_order.desc(),
                ),
            )
            .label("position"),
        )
        .where(*conditions)
        .subquery()
    )
    rows = db.execute(select(ranked).where(ranked.c.position == 1)).mappings()
    parsed: dict[str, dict[str, Any]] = {}
    return {row["person_id"]: _read(row, parsed) for row in rows}


def observation_events(
    db: Session, *, month: str | None = None, operation_id: int | None = None
) -> list[Observation]:
    """보고서의 월간 활동·추이용 조회. 선택한 정정판의 최신 기록만 반환한다."""
    if month is not None:
        validate_month(month)
    source = _source(_monthly_query(operation_id).subquery(), operation_id, month=month)
    stmt = select(source).order_by(
        source.c.month, source.c.observed_at, source.c.order_id, source.c.kind_order
    )
    if month is not None:
        stmt = stmt.where(source.c.month == month)
    operations = select(LedgerOperation.detail_json).where(LedgerOperation.kind == "monthly")
    if operation_id is not None:
        operations = operations.where(LedgerOperation.id <= operation_id)
    if month is not None:
        operations = operations.where(
            func.json_extract(LedgerOperation.detail_json, "$.month") == month
        )
    actions = {}
    for raw in db.scalars(operations):
        details = json.loads(raw)
        for change in details["changes"]:
            actions[(details["month"], change["point_no"])] = change["action"]
    # 전체 조회는 이미 월순이므로 보정을 건너뛰고 인원별 직전 월간 상태만 기억한다.
    parsed: dict[str, dict[str, Any]] = {}
    previous_monthly: dict[int, dict[str, Any]] | None = {} if month is None else None
    return [
        _read(row, parsed, previous_monthly=previous_monthly, actions=actions)
        for row in db.execute(stmt).mappings()
    ]
