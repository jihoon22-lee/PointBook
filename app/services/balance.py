from collections.abc import Collection

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import BalanceRecord, MonthlySnapshot, Person, utcnow
from app.services.dates import validate_month
from app.services.history import freeze_new_records, preserve_monthly_revisions
from app.services.observations import latest_observations
from app.services.validation import MAX_TOTAL, parse_balance, parse_money


def compute_usage(prev_total: int, carry_balance: int) -> int:
    """순사용 = 지난 달 기록의 총 잔액 − 이번 달 입력한 이월 잔액.

    개인 결제 뒤 포인트 적립이나 계정 간 이전으로 잔액이 늘어난 경우에는
    음수가 정상적인 값이므로 그대로 보존한다.
    """
    return prev_total - carry_balance


def compute_total(amount: int, carry_balance: int) -> int:
    """총 잔액 = 이번 달 들어온 금액 + 이번 달 입력한 이월 잔액."""
    total = parse_money(amount) + parse_balance(carry_balance)
    if total > MAX_TOTAL:
        raise ValueError(f"총 잔액은 {MAX_TOTAL:,}원 이하여야 합니다.")
    return total


def previous_totals(
    db: Session, month: str, person_ids: Collection[int] | None = None
) -> dict[int, int]:
    """직전 실제 관측을 일괄 조회한다. 관측 없는 인원은 맵에 포함하지 않는다."""
    return {
        person_id: observation.total
        for person_id, observation in latest_observations(
            db, before_month=month, before_at=utcnow(), person_ids=person_ids
        ).items()
    }


def previous_total_or_none(db: Session, person_id: int, month: str) -> int | None:
    """해당 인원의 month 이전 가장 최근 월별 기록의 총 잔액. 없으면 None.

    단일 조인 쿼리로 조회해 월간 확정 시 인원×월 이중 순회(N+1)를 피한다.
    """
    return previous_totals(db, month, [person_id]).get(person_id)


def previous_total(db: Session, person_id: int, month: str) -> int:
    """해당 인원의 month 이전 가장 최근 월별 기록의 총 잔액. 없으면 0."""
    total = previous_total_or_none(db, person_id, month)
    return total if total is not None else 0


def build_balance_records(
    db: Session,
    month: str,
    carry_map: dict[int, int],
    amount_map: dict[int, int],
    *,
    locked_previous: dict[int, int] | None = None,
) -> list[BalanceRecord]:
    """이월 잔액/당월 금액 입력값으로 인원별 BalanceRecord를 계산한다. (저장은 하지 않음)"""
    records: list[BalanceRecord] = []
    person_ids = sorted(set(carry_map) | set(amount_map))
    totals = previous_totals(db, month, person_ids) if locked_previous is None else locked_previous
    for person_id in person_ids:
        carry = carry_map.get(person_id, 0)
        amount = amount_map.get(person_id, 0)
        prev = totals.get(person_id)
        records.append(
            BalanceRecord(
                person_id=person_id,
                carry_balance=carry,
                amount=amount,
                usage=compute_usage(prev, carry) if prev is not None else 0,
                total=compute_total(amount, carry),
            )
        )
    return records


def recompute_record(record: BalanceRecord, prev_total: int | None) -> None:
    """개별 수정 후 잔액 기록 재계산 (사용 합계·총 잔액)."""
    record.usage = compute_usage(prev_total, record.carry_balance) if prev_total is not None else 0
    record.total = compute_total(record.amount, record.carry_balance)


def create_monthly_snapshot(
    db: Session,
    month: str,
    records: list[BalanceRecord],
    *,
    commit: bool = True,
    source: str = "observed",
    operation_id: int | None = None,
) -> MonthlySnapshot:
    validate_month(month)
    if db.scalar(select(MonthlySnapshot).where(MonthlySnapshot.month == month)) is not None:
        raise ValueError(f"{month} 월은 이미 처리되었습니다.")
    snapshot = MonthlySnapshot(month=month)
    db.add(snapshot)
    db.flush()
    freeze_new_records(db, records, source=source)
    # 위 월 삽입으로 SQLite의 쓰기 잠금을 확보했다. 원본 ORM 객체를 세션에 그대로
    # 연결하면서 행별 INSERT ... RETURNING을 피하도록 내부 행 ID만 미리 배정한다.
    if len(records) > 1 and all(record.id is None for record in records):
        last_id = db.scalar(select(func.max(BalanceRecord.id))) or 0
        for offset, record in enumerate(records, 1):
            record.id = last_id + offset
    for record in records:
        record.snapshot_id = snapshot.id
        record.snapshot = snapshot
        db.add(record)
    preserve_monthly_revisions(db, records, operation_id, source=source)
    if commit:
        db.commit()
    return snapshot


def last_record_for_person(db: Session, person: Person) -> BalanceRecord | None:
    """인원의 가장 최근 월별 잔액 기록 (비재직자 잔액 보존 확인용)."""
    return db.scalar(
        select(BalanceRecord)
        .join(MonthlySnapshot, MonthlySnapshot.id == BalanceRecord.snapshot_id)
        .where(BalanceRecord.person_id == person.id)
        .order_by(MonthlySnapshot.month.desc())
        .limit(1)
    )
