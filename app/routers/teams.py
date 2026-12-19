import re
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import case, select, update
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from app.auth import require_login
from app.db import get_db
from app.models import LedgerState, Person, Team
from app.services.backup import BackupError, backup_database, before_write
from app.services.history import profile_for_person
from app.services.ledger import add_operation, ledger_version, start_write
from app.services.teams import TEAM_COLORS
from app.services.tenure import tenure_labels
from app.template_utils import render

router = APIRouter(prefix="/teams", dependencies=[Depends(require_login)], tags=["teams"])
COLOR_PATTERN = re.compile(r"^#[0-9a-fA-F]{6}$")
TEAM_MEMBER_SORT_KEYS = frozenset({"name", "point_no", "personal_no", "grade", "status", "total"})


@dataclass
class TeamSummary:
    team: Team
    total_count: int
    active_count: int
    inactive_count: int
    active_balance: int
    inactive_balance: int
    shared_count: int
    shared_balance: int

    @property
    def total_balance(self) -> int:
        return self.active_balance + self.inactive_balance + self.shared_balance


def _summarize_team(team: Team, members: list[Person]) -> TeamSummary:
    summary = TeamSummary(team, 0, 0, 0, 0, 0, 0, 0)
    for person in members:
        total = person.current_carry_balance + person.current_amount
        if person.account_type == "shared":
            summary.shared_count += 1
            summary.shared_balance += total
            continue
        summary.total_count += 1
        if person.status == "active":
            summary.active_count += 1
            summary.active_balance += total
        else:
            summary.inactive_count += 1
            summary.inactive_balance += total
    return summary


def _bump_ledger_version(db: Session) -> int:
    return db.execute(
        update(LedgerState)
        .where(LedgerState.id == 1)
        .values(version=LedgerState.version + 1)
        .returning(LedgerState.version)
    ).scalar_one()


def _team_summaries(db: Session) -> list[TeamSummary]:
    summaries: dict[int, TeamSummary] = {}
    # 이관된 큰 잔액도 SQLite SUM의 64비트 상한이나 REAL 변환 없이 보존한다.
    rows = db.execute(
        select(
            Team,
            Person.account_type,
            Person.status,
            Person.current_carry_balance,
            Person.current_amount,
        )
        .outerjoin(Person, Person.team_id == Team.id)
        .order_by(Team.name)
    )
    for team, account_type, status, carry, amount in rows:
        if team.id not in summaries:
            summaries[team.id] = TeamSummary(team, 0, 0, 0, 0, 0, 0, 0)
        summary = summaries[team.id]
        if status is None:
            continue
        if account_type == "shared":
            summary.shared_count += 1
            summary.shared_balance += carry + amount
            continue
        summary.total_count += 1
        if status == "active":
            summary.active_count += 1
            summary.active_balance += carry + amount
        else:
            summary.inactive_count += 1
            summary.inactive_balance += carry + amount
    return list(summaries.values())


def _team_page_context(
    db: Session,
    error: str | None = None,
    selected_color: str = TEAM_COLORS[0],
) -> dict[str, object]:
    # 목록 조회 중 다른 쓰기가 끝나도 기존 팀에 새 버전을 붙이지 않는다.
    base_version = ledger_version(db)
    summaries = _team_summaries(db)
    return {
        "base_version": base_version,
        "team_summaries": summaries,
        "totals": {
            field: sum(getattr(summary, field) for summary in summaries)
            for field in (
                "total_count",
                "active_count",
                "active_balance",
                "shared_count",
                "shared_balance",
                "total_balance",
            )
        },
        "selected_color": selected_color,
        "error": error,
    }


def _start_team_change(db: Session, request: Request, base_version: str) -> Response | None:
    # SQLite는 삭제한 팀의 ID를 재사용할 수 있어 쓰기 잠금 뒤 목록 기준부터 확인한다.
    start_write(db)
    if base_version == str(ledger_version(db)):
        return None
    db.rollback()
    error = "장부가 변경되었거나 기준 정보가 없습니다. 팀 목록을 다시 확인해 주세요."
    if request.headers.get("accept") == "application/json":
        return JSONResponse({"error": error}, status_code=409)
    return render(request, "teams.html", _team_page_context(db, error), 409)


def _team_member_order(sort_key: str, direction: str) -> list[Any]:
    total_balance = Person.current_carry_balance + Person.current_amount
    expressions = {
        "name": Person.name,
        "point_no": Person.point_no,
        "personal_no": Person.personal_no,
        "grade": Person.grade,
        "status": case((Person.status == "active", 0), else_=1),
        "total": total_balance,
    }
    expression = expressions[sort_key]
    order: list[Any] = []
    if sort_key in {"personal_no", "grade"}:
        order.append(case((expression.is_(None), 1), else_=0))
    order.append(expression.desc() if direction == "desc" else expression.asc())
    order.extend((Person.name.asc(), Person.id.asc()))
    return order


@router.get("")
def list_teams(request: Request, db: Session = Depends(get_db)) -> Response:
    return render(request, "teams.html", _team_page_context(db))


@router.get("/{team_id}")
def team_detail(
    team_id: int,
    request: Request,
    sort: str = "status",
    direction: str = Query("asc", alias="dir"),
    db: Session = Depends(get_db),
) -> Response:
    team = db.get(Team, team_id)
    if team is None:
        return RedirectResponse("/teams", status_code=303)
    sort = sort if sort in TEAM_MEMBER_SORT_KEYS else "status"
    direction = direction if direction in {"asc", "desc"} else "asc"
    members = list(
        db.scalars(
            select(Person)
            .where(Person.team_id == team.id)
            .order_by(*_team_member_order(sort, direction))
        ).all()
    )
    return render(
        request,
        "team_detail.html",
        {
            "team": team,
            "members": members,
            "sort": sort,
            "direction": direction,
            "tenures": tenure_labels(db, members),
            "summary": _summarize_team(team, members),
        },
    )


@router.post("")
def create_team(
    request: Request,
    name: str = Form(...),
    color: str = Form(...),
    db: Session = Depends(get_db),
) -> Response:
    name = name.strip()
    color = color.strip().lower()
    if not name or len(name) > 50:
        return render(
            request,
            "teams.html",
            _team_page_context(
                db,
                "팀 이름은 1~50자로 입력해 주세요." if name else "팀 이름을 입력해 주세요.",
                color if COLOR_PATTERN.fullmatch(color) else TEAM_COLORS[0],
            ),
            400,
        )
    if COLOR_PATTERN.fullmatch(color) is None:
        return render(
            request,
            "teams.html",
            _team_page_context(db, "올바른 색상을 선택해 주세요."),
            400,
        )
    try:
        start_write(db)
        if db.scalar(select(Team).where(Team.name == name)) is not None:
            db.rollback()
            return render(
                request,
                "teams.html",
                _team_page_context(db, f"팀 '{name}' 은(는) 이미 존재합니다.", color),
                400,
            )
        db.add(Team(name=name, color=color))
        _bump_ledger_version(db)
        db.commit()
    except IntegrityError:
        db.rollback()
        return render(
            request,
            "teams.html",
            _team_page_context(db, f"팀 '{name}' 은(는) 이미 존재합니다.", color),
            409,
        )
    except OperationalError:
        db.rollback()
        return render(
            request,
            "teams.html",
            _team_page_context(db, "다른 작업과 충돌했습니다. 잠시 후 다시 시도해 주세요.", color),
            409,
        )
    return RedirectResponse("/teams", status_code=303)


@router.post("/{team_id}/color")
def update_team_color(
    team_id: int,
    request: Request,
    color: str = Form(...),
    base_version: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    color = color.strip().lower()
    if COLOR_PATTERN.fullmatch(color) is None:
        if request.headers.get("accept") == "application/json":
            return JSONResponse({"error": "올바른 색상을 선택해 주세요."}, status_code=400)
        return render(
            request,
            "teams.html",
            _team_page_context(db, "올바른 색상을 선택해 주세요."),
            400,
        )
    try:
        conflict = _start_team_change(db, request, base_version)
        if conflict is not None:
            return conflict
        team = db.get(Team, team_id)
        if team is None:
            db.rollback()
            return RedirectResponse("/teams", status_code=303)
        team.color = color
        version = _bump_ledger_version(db)
        db.commit()
    except OperationalError:
        db.rollback()
        if request.headers.get("accept") == "application/json":
            return JSONResponse(
                {"error": "다른 작업과 충돌했습니다. 잠시 후 다시 시도해 주세요."}, status_code=409
            )
        return render(
            request,
            "teams.html",
            _team_page_context(db, "다른 작업과 충돌했습니다. 잠시 후 다시 시도해 주세요."),
            409,
        )
    if request.headers.get("accept") == "application/json":
        return JSONResponse({"color": color, "base_version": version})
    return RedirectResponse("/teams", status_code=303)


@router.post("/{team_id}/delete")
def delete_team(
    team_id: int,
    request: Request,
    base_version: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    """소속 계정을 팀 없음으로 옮기는 변경을 인원 버전과 변경 이력에 남긴다."""
    try:
        conflict = _start_team_change(db, request, base_version)
        if conflict is not None:
            return conflict
        team = db.get(Team, team_id)
        if team is None:
            db.rollback()
            return RedirectResponse("/teams", status_code=303)
        if before_write(db, backup_database) is None:
            raise BackupError("변경 전 검증 백업을 만들 수 없습니다.")
        members = list(
            db.scalars(
                select(Person)
                .options(joinedload(Person.team))
                .where(Person.team_id == team.id)
                .order_by(Person.id)
            )
        )
        changes = []
        for person in members:
            before = profile_for_person(person)
            person.team = None
            person.version += 1
            changes.append(
                {
                    "person_id": person.id,
                    "before": before,
                    "after": {**before, "team_id": None, "team_name": "", "team_color": "#9aa3ad"},
                }
            )
        add_operation(
            db,
            request_key=uuid.uuid4().hex,
            kind="team",
            payload={"team_id": team.id, "name": team.name},
            actor_id=int(request.session["admin_id"]),
            reason=f"팀 '{team.name}' 삭제",
            details={
                "team": {"id": team.id, "name": team.name, "color": team.color},
                "changes": changes,
            },
            result_url="/teams",
        )
        db.delete(team)
        db.commit()
    except (BackupError, SQLAlchemyError, OSError):
        db.rollback()
        return render(
            request,
            "teams.html",
            _team_page_context(
                db, "변경 전 백업을 저장할 수 없거나 다른 작업과 충돌해 팀을 삭제하지 않았습니다."
            ),
            409,
        )
    return RedirectResponse("/teams", status_code=303)
