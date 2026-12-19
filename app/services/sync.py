from dataclasses import dataclass

from sqlalchemy import insert, select
from sqlalchemy.orm import Session, joinedload

from app.models import Person, Team
from app.services.identifiers import normalize_point_no
from app.services.teams import TEAM_COLORS
from app.services.validation import FieldError, parse_money


@dataclass
class RequestRow:
    point_no: str
    personal_no: str
    name: str
    team: str = ""
    grade: str = ""
    amount: int = 0
    note: str = ""
    account_type: str = "person"

    clear_team: bool = False
    clear_grade: bool = False

    def __post_init__(self) -> None:
        try:
            self.point_no = normalize_point_no(self.point_no)
        except ValueError as exc:
            raise FieldError(str(exc), "point_no") from exc
        try:
            self.amount = parse_money(self.amount)
        except ValueError as exc:
            raise FieldError(str(exc), "amount") from exc
        if self.account_type not in {"person", "shared"}:
            raise FieldError("계정 유형은 person 또는 shared여야 합니다.", "account_type")
        if not self.name.strip():
            raise FieldError("이름을 입력해 주세요.", "name")
        if self.account_type == "person" and not self.personal_no.strip():
            raise FieldError(
                "일반 인원은 개인번호를 입력해 주세요. 공용계정은 유형을 선택하세요.", "personal_no"
            )


ACTION_KEPT = "kept"
ACTION_RETURNED = "returned"
ACTION_NEW = "new"
ACTION_DEACTIVATED = "deactivated"
ACTION_INACTIVE_KEPT = "inactive_kept"
ABSENT_ACTIONS = {ACTION_DEACTIVATED, ACTION_INACTIVE_KEPT}


@dataclass
class PersonChange:
    action: str
    point_no: str
    personal_no: str
    name: str
    team_name: str = ""
    grade: str = ""
    amount: int = 0
    person_id: int | None = None
    clear_team: bool = False
    team_changed: bool = False
    profile_changed: bool = False
    account_type: str = "person"
    note: str = ""


@dataclass
class SyncAnalysis:
    changes: list[PersonChange]

    @property
    def request_count(self) -> int:
        return sum(1 for c in self.changes if c.action not in ABSENT_ACTIONS)


def analyze(db: Session, rows: list[RequestRow]) -> SyncAnalysis:
    """전체 인원과 대조한다. 읽기 쿼리 수는 인원 수에 비례하지 않는다."""
    people = list(db.scalars(select(Person).options(joinedload(Person.team))).all())
    by_point = {p.point_no: p for p in people}
    changes: list[PersonChange] = []
    seen: set[str] = set()
    for row in rows:
        if row.point_no in seen:
            raise ValueError("요청서에 중복된 포인트번호가 있습니다.")
        seen.add(row.point_no)
        person = by_point.get(row.point_no)
        if person is not None and person.account_type != row.account_type:
            raise ValueError("기존 계정 유형과 다릅니다. 유형 변경은 인원 편집에서 확인해 주세요.")
        changes.append(
            PersonChange(
                action=ACTION_NEW
                if person is None
                else (ACTION_RETURNED if person.status == "inactive" else ACTION_KEPT),
                point_no=row.point_no,
                personal_no=row.personal_no,
                name=row.name,
                team_name=row.team,
                grade=row.grade
                if row.clear_grade
                else row.grade or (person.grade if person else ""),
                clear_team=row.clear_team,
                amount=row.amount,
                person_id=person.id if person else None,
                account_type=row.account_type,
                note=row.note,
                team_changed=bool(
                    person
                    and (
                        (row.clear_team and person.team is not None)
                        or (row.team and (not person.team or person.team.name != row.team))
                    )
                ),
                profile_changed=bool(
                    person
                    and (
                        person.name != row.name
                        or (person.personal_no or "") != row.personal_no
                        or ((row.grade or row.clear_grade) and person.grade != row.grade)
                    )
                ),
            )
        )
    for person in people:
        if person.account_type == "person" and person.point_no not in seen:
            changes.append(
                PersonChange(
                    action=ACTION_DEACTIVATED
                    if person.status == "active"
                    else ACTION_INACTIVE_KEPT,
                    point_no=person.point_no,
                    personal_no=person.personal_no or "",
                    name=person.name,
                    person_id=person.id,
                    team_name=person.team.name if person.team else "",
                    grade=person.grade,
                )
            )
    return SyncAnalysis(changes=changes)


def _request_teams(db: Session, analysis: SyncAnalysis) -> dict[str, Team]:
    """신규 팀은 첫 등장 순서로 색상을 배정하고 이름으로 다시 연결한다."""
    teams = {t.name: t for t in db.scalars(select(Team)).all()}
    used_colors = {team.color for team in teams.values()}
    additions: dict[str, str] = {}
    for change in analysis.changes:
        name = change.team_name
        if (
            not name
            or change.clear_team
            or change.action in ABSENT_ACTIONS
            or name in teams
            or name in additions
        ):
            continue
        color = next((color for color in TEAM_COLORS if color not in used_colors), TEAM_COLORS[0])
        additions[name] = color
        used_colors.add(color)
    if additions:
        for team in db.scalars(
            insert(Team).returning(Team),
            [{"name": name, "color": color} for name, color in additions.items()],
        ):
            teams[team.name] = team
    return teams


def apply_analysis(db: Session, analysis: SyncAnalysis) -> None:
    """검증된 계획을 현재 쓰기 트랜잭션에 반영한다. 커밋은 호출자가 담당한다."""
    people = {p.id: p for p in db.scalars(select(Person)).all()}
    teams = _request_teams(db, analysis)
    additions = []
    changed_teams = set()
    for change in analysis.changes:
        person = people.get(change.person_id) if change.person_id is not None else None
        if change.action == ACTION_NEW:
            team = teams.get(change.team_name) if not change.clear_team else None
            if team:
                changed_teams.add(team)
            additions.append(
                {
                    "point_no": change.point_no,
                    "personal_no": change.personal_no or None,
                    "name": change.name,
                    "grade": change.grade,
                    "status": "active",
                    "account_type": change.account_type,
                    "current_amount": change.amount,
                    "team_id": team.id if team else None,
                }
            )
            continue
        if person is None:
            raise ValueError("기준 인원이 변경되었습니다. 다시 검수해 주세요.")
        if change.action in ABSENT_ACTIONS:
            person.status = "inactive"
            continue
        person.status = "active"
        person.name = change.name
        person.personal_no = change.personal_no or None
        person.grade = change.grade
        if change.clear_team:
            person.team = None
        elif change.team_name:
            person.team = teams[change.team_name]
    if additions:
        # 내부 ID는 DB가 발급한다. 확정 호출자는 이후 포인트번호로 전원을 한 번에 조회한다.
        db.execute(insert(Person).execution_options(render_nulls=True), additions)
        for changed in changed_teams:
            db.expire(changed, ["persons"])
