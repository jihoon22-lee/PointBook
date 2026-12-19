"""월별 지급·상태와 현재 팀·계급으로 활동/보유 잔액을 집계한다."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, true, union
from sqlalchemy.orm import Session, joinedload

from app.models import BalanceAdjustment, LedgerOperation, MonthlySnapshot, Person, Team, utcnow
from app.services.dates import validate_month
from app.services.history import current_person_profile, profile_for_person
from app.services.observations import Observation, latest_observations, observation_events

PROVENANCE_LABELS = {
    "unknown": "당시 정보 미확인",
    "master_at_migration": "기존 장부",
    "legacy_import": "기존 장부",
    "observed": "당시 관측 정보",
    "manual_correction": "명시적 보정·정정 정보",
    "reference_at_correction": "정정 당시 정보 참고 · 당시 사실 미확인",
    "unobserved": "기준시점 미확인 · 현재정보 참고",
}


@dataclass
class MonthSummary:
    month: str
    count: int
    total_amount: int
    total_usage: int
    total_balance: int
    processed_count: int = 0
    observed_count: int = 0
    unknown_count: int = 0
    known_balance_count: int = 0
    active_count: int = 0
    deactivated_count: int = 0

    @property
    def workforce_count(self) -> int:
        """월간 처리 인원: 재직(복귀 포함) + 그 월 비재직 전환. 중복 없이 센다."""
        return self.active_count + self.deactivated_count


@dataclass
class TeamStat:
    name: str
    color: str
    count: int
    total_amount: int
    total_usage: int
    total_balance: int
    processed_count: int = 0
    observed_count: int = 0
    unknown_count: int = 0
    workforce_count: int = 0


@dataclass
class PersonStat:
    person_id: int
    point_no: str
    personal_no: str | None
    name: str
    team_name: str
    team_color: str
    grade: str
    status: str
    carry_balance: int | None
    amount: int | None
    usage: int | None
    total: int | None
    account_type: str = "unknown"
    observation_month: str | None = None
    observed_at: datetime | None = None
    balance_kind: str = "monthly"
    provenance: str = "unknown"
    profile_label: str = "당시 정보 미확인"
    version: int | None = None
    note: str = ""
    activity_note: str = ""
    activity_version: int | None = None
    activity_profile: dict[str, Any] | None = None
    activity_provenance: str = "unknown"
    balance_profile: dict[str, Any] | None = None
    current_reference_total: int | None = None
    current_reference_name: str = ""
    deactivated: bool = False
    team_id: int | None = None


@dataclass
class Report:
    month: str
    scope: str
    account_type: str
    operation_id: int | None
    rows: list[PersonStat]
    summary: MonthSummary
    teams: list[TeamStat]
    unclassified_rows: list[PersonStat] = field(default_factory=list)
    generated_at: datetime = field(default_factory=utcnow)
    active_teams: list[TeamStat] = field(default_factory=list)
    holding_teams: list[TeamStat] = field(default_factory=list)
    holding_unclassified_rows: list[PersonStat] = field(default_factory=list)
    team_status_unknown_count: int = 0


def _label(provenance: str) -> str:
    return PROVENANCE_LABELS.get(provenance, PROVENANCE_LABELS["unknown"])


def _text(profile: dict[str, Any], key: str, default: str = "") -> str:
    value = profile.get(key)
    return str(value) if value is not None else default


def _deactivated(activity: Observation | None) -> bool:
    if (
        not activity
        or activity.profile.get("account_type") != "person"
        or activity.profile.get("status") != "inactive"
    ):
        return False
    if activity.monthly_action is not None:
        return activity.monthly_action == "deactivated"
    return (
        activity.previous_monthly_type == "person" and activity.previous_monthly_status == "active"
    )


def _accumulate(
    summary: MonthSummary, balance: Observation | None, activity: Observation | None
) -> None:
    """화면·Excel·추이가 공유하는 월별 합계. 미관측 계정의 현재 잔액은 합산하지 않는다."""
    summary.count += 1
    if balance is not None:
        summary.total_balance += balance.total or 0
        summary.known_balance_count += int(balance.total is not None)
        summary.observed_count += int(balance.month == summary.month)
    elif activity is None:
        summary.unknown_count += 1
    if activity is not None:
        summary.total_amount += activity.amount or 0
        summary.total_usage += activity.usage or 0
        summary.processed_count += int(activity.amount is not None)
        summary.active_count += int(
            activity.profile.get("account_type") == "person"
            and activity.profile.get("status") == "active"
        )
        summary.deactivated_count += int(_deactivated(activity))


def _row(
    person: Person,
    observation: Observation | None,
    activity: Observation | None,
    *,
    current_reference: bool = False,
) -> PersonStat:
    base = observation or activity
    balance_profile = current_person_profile(observation.profile, person) if observation else None
    activity_profile = (
        balance_profile
        if activity is observation
        else (current_person_profile(activity.profile, person) if activity else None)
    )
    profile = balance_profile or activity_profile or profile_for_person(person)
    provenance = base.provenance if base else "unobserved"
    return PersonStat(
        person_id=person.id,
        point_no=_text(profile, "point_no"),
        personal_no=profile.get("personal_no"),
        name=_text(profile, "name", f"계정 #{person.id} · 당시 이름 미확인"),
        team_id=person.team_id,
        team_name=_text(profile, "team_name"),
        team_color=_text(profile, "team_color", "#9aa3ad"),
        grade=_text(profile, "grade"),
        status=_text(profile, "status", "unknown") if base else "unknown",
        carry_balance=activity.carry_balance if activity else None,
        amount=activity.amount if activity else None,
        usage=activity.usage if activity else None,
        total=observation.total if observation else None,
        account_type=_text(profile, "account_type", "unknown"),
        observation_month=observation.month if observation else None,
        observed_at=observation.observed_at if observation else None,
        balance_kind=observation.kind
        if observation
        else ("activity_only" if activity else "unobserved"),
        provenance=provenance,
        profile_label=_label(provenance),
        version=observation.version if observation else None,
        note=observation.note if observation else "",
        activity_note=activity.note if activity else "",
        activity_version=activity.version if activity else None,
        activity_profile=activity_profile,
        activity_provenance=activity.provenance if activity else "unknown",
        balance_profile=balance_profile,
        current_reference_total=person.current_carry_balance + person.current_amount
        if current_reference
        else None,
        current_reference_name=person.name if current_reference or not profile else "",
        deactivated=_deactivated(activity),
    )


def _unassigned_label(names: list[str]) -> str:
    """활동·보유 표에 같은 미배정 이름을 쓰되 실제 팀 이름과 겹치지 않게 한다."""
    unassigned = "팀 없음"
    if unassigned in names:
        unassigned = "팀 없음 (미배정)"
        suffix = 2
        while unassigned in names:
            unassigned = f"팀 없음 (미배정 {suffix})"
            suffix += 1
    return unassigned


def _teams(rows: list[PersonStat], unassigned: str, *, active_only: bool = False) -> list[TeamStat]:
    """한 인원은 현재 팀에 한 번 센다. 활동과 보유는 각각 해당 관측의 재직 상태로 판단한다."""
    result: dict[int | None, TeamStat] = {}
    for row in rows:
        activity, balance = row.activity_profile, row.balance_profile
        if active_only:
            if activity and activity.get("status") != "active":
                activity = None
            if balance and balance.get("status") != "active":
                balance = None
            if not (activity or balance):
                continue
        if row.team_id not in result:
            result[row.team_id] = TeamStat(row.team_name or unassigned, row.team_color, 0, 0, 0, 0)
        team = result[row.team_id]
        team.count += 1
        if activity:
            team.total_amount += row.amount or 0
            team.total_usage += row.usage or 0
            team.processed_count += 1
            team.workforce_count += int(
                activity.get("account_type") == "person"
                and (activity.get("status") == "active" or row.deactivated)
            )
        if balance:
            team.total_balance += row.total or 0
            team.observed_count += 1
        elif row.balance_kind == "unobserved":
            team.unknown_count += 1
    return sorted(result.values(), key=lambda t: t.name)


def _select(observation: Observation | None, account_type: str) -> Observation | None:
    if (
        observation
        and account_type != "all"
        and observation.profile.get("account_type") != account_type
    ):
        return None
    return observation


def _unclassified(observation: Observation | None) -> Observation | None:
    if observation and observation.profile.get("account_type") not in {"person", "shared"}:
        return observation
    return None


def _assemble(
    month: str,
    scope: str,
    account_type: str,
    operation_id: int | None,
    people: dict[int, Person],
    events: list[Observation],
    balances: dict[int, Observation],
    person_id: int | None,
    team_name: str | None,
    *,
    summary_only: bool = False,
) -> Report:
    """추이는 같은 필터·합계를 쓰되 화면용 행·프로필 복사와 팀 집계는 생략한다."""
    activities = {o.person_id: o for o in events if o.kind == "monthly"}
    candidates = people.keys() if scope == "as_of" else balances.keys() | activities.keys()
    rows, unclassified = [], []
    summary = MonthSummary(month, 0, 0, 0, 0)
    for pid in candidates:
        if person_id is not None and pid != person_id:
            continue
        person = people[pid]
        if team_name is not None and (person.team.name if person.team else "") != team_name:
            continue
        balance, activity = balances.get(pid), activities.get(pid)
        selected_balance = _select(balance, account_type)
        selected_activity = _select(activity, account_type)
        current_reference = (
            balance is None
            and activity is None
            and (account_type == "all" or account_type == person.account_type)
        )
        if selected_balance or selected_activity or current_reference:
            _accumulate(summary, selected_balance, selected_activity)
            if not summary_only:
                rows.append(
                    _row(
                        person,
                        selected_balance,
                        selected_activity,
                        current_reference=current_reference,
                    )
                )
        if not summary_only and account_type != "all":
            unknown_balance, unknown_activity = _unclassified(balance), _unclassified(activity)
            if unknown_balance or unknown_activity:
                unclassified.append(_row(person, unknown_balance, unknown_activity))
    if not summary_only:
        rows.sort(key=lambda row: (row.name, row.point_no, row.person_id))
    return Report(month, scope, account_type, operation_id, rows, summary, [], unclassified)


def report_cutoff(db: Session) -> int:
    """여러 조회에서 같은 불변 정정판을 사용하기 위한 작업 번호 상한."""
    return db.scalar(select(func.max(LedgerOperation.id))) or 0


def report_reference(db: Session) -> tuple[int, list[str]]:
    """작업 상한과 빈 팀까지 포함한 팀 이름을 같은 시점의 한 조회로 읽는다."""
    latest = select(func.coalesce(func.max(LedgerOperation.id), 0).label("cutoff")).subquery()
    rows = db.execute(
        select(latest.c.cutoff, Team.name)
        .select_from(latest)
        .outerjoin(Team, true())
        .order_by(Team.name)
    ).all()
    return rows[0].cutoff, [r.name for r in rows if r.name is not None]


def report(
    db: Session,
    month: str,
    scope: str = "observed",
    account_type: str = "person",
    person_id: int | None = None,
    team_name: str | None = None,
    operation_id: int | None = None,
    *,
    all_events: list[Observation] | None = None,
    people: dict[int, Person] | None = None,
    team_names: list[str] | None = None,
) -> Report:
    """화면·Excel 공통 계약. 금액/usage는 선택월 실제 월간 기록, 잔액은 선택한 관측 범위다.

    유형은 각 기록의 유형을 사용하고 팀·계급은 현재 인원 마스터로 통일한다.
    미관측 현재값은 참고 칸에만 두며 역사 잔액 합계에 넣지 않는다.
    all_events는 같은 operation_id로 읽은 전체 관측이다. 추이와 함께 그리는 화면이 한 번만 읽게 한다.
    """
    validate_month(month)
    if scope not in {"observed", "as_of"} or account_type not in {"person", "shared", "all"}:
        raise ValueError("올바른 잔액 범위와 계정 유형을 선택해 주세요.")
    if team_names is None:
        latest, team_names = report_reference(db)
        if operation_id is None:
            operation_id = latest
    elif operation_id is None:
        operation_id = report_cutoff(db)
    if people is None:
        people = {p.id: p for p in db.scalars(select(Person).options(joinedload(Person.team)))}
    events = (
        [event for event in all_events if event.month == month]
        if all_events is not None
        else observation_events(db, month=month, operation_id=operation_id)
    )
    as_of_balances = (
        {o.person_id: o for o in all_events if o.month <= month}
        if all_events is not None
        else latest_observations(db, through_month=month, operation_id=operation_id)
    )
    balances = {o.person_id: o for o in events} if scope == "observed" else as_of_balances
    result = _assemble(
        month, scope, account_type, operation_id, people, events, balances, person_id, team_name
    )
    # 재직 표는 선택 범위, 전체 표는 미관측 달에도 마지막 실제 보유 잔액을 포함한다.
    holdings = result
    if scope != "as_of":
        holdings = _assemble(
            month,
            "as_of",
            account_type,
            operation_id,
            people,
            events,
            as_of_balances,
            person_id,
            team_name,
        )
    unassigned = _unassigned_label(team_names)
    result.teams = _teams(result.rows, unassigned)
    result.active_teams = _teams(result.rows, unassigned, active_only=True)
    result.holding_teams = result.teams if holdings is result else _teams(holdings.rows, unassigned)
    result.holding_unclassified_rows = holdings.unclassified_rows
    result.team_status_unknown_count = sum(
        row.provenance == "unobserved" or row.status not in {"active", "inactive"}
        for row in holdings.rows
    )
    return result


def month_summary(db: Session, month: str, *, operation_id: int | None = None) -> MonthSummary:
    return report(db, month, operation_id=operation_id).summary


def team_summary(db: Session, month: str, *, operation_id: int | None = None) -> list[TeamStat]:
    return report(db, month, operation_id=operation_id).teams


def person_summary(db: Session, month: str, *, operation_id: int | None = None) -> list[PersonStat]:
    return report(db, month, operation_id=operation_id).rows


def available_months(db: Session) -> list[str]:
    return list(
        db.scalars(
            union(select(MonthlySnapshot.month), select(BalanceAdjustment.month)).order_by("month")
        ).all()
    )[::-1]


def trend(
    db: Session,
    *,
    scope: str = "observed",
    account_type: str = "person",
    operation_id: int | None = None,
    person_id: int | None = None,
    team_name: str | None = None,
    all_events: list[Observation] | None = None,
    people: dict[int, Person] | None = None,
) -> list[MonthSummary]:
    """기간 길이에 비례하는 추가 쿼리 없이 모든 실제 관측 달의 추이를 만든다."""
    if scope not in {"observed", "as_of"} or account_type not in {"person", "shared", "all"}:
        raise ValueError("올바른 잔액 범위와 계정 유형을 선택해 주세요.")
    operation_id = report_cutoff(db) if operation_id is None else operation_id
    if people is None:
        people = {p.id: p for p in db.scalars(select(Person).options(joinedload(Person.team)))}
    events = (
        all_events if all_events is not None else observation_events(db, operation_id=operation_id)
    )
    by_month: dict[str, list[Observation]] = {}
    for event in events:
        by_month.setdefault(event.month, []).append(event)
    balances: dict[int, Observation] = {}
    result = []
    for month, observations in by_month.items():
        if scope == "observed":
            balances = {}
        balances.update({o.person_id: o for o in observations})
        result.append(
            _assemble(
                month,
                scope,
                account_type,
                operation_id,
                people,
                observations,
                balances,
                person_id,
                team_name,
                summary_only=True,
            ).summary
        )
    return result


SORT_FIELDS = {"name", "point_no", "team_name", "amount", "usage", "total"}


def sort_report(result: Report, sort_by: str = "name", direction: str = "asc") -> Report:
    if sort_by not in SORT_FIELDS or direction not in {"asc", "desc"}:
        raise ValueError("지원하는 정렬 기준과 방향을 선택해 주세요.")
    known = [row for row in result.rows if getattr(row, sort_by) is not None]
    missing = [row for row in result.rows if getattr(row, sort_by) is None]
    known.sort(
        key=lambda row: (getattr(row, sort_by), row.point_no, row.person_id),
        reverse=direction == "desc",
    )
    result.rows = known + missing
    return result
