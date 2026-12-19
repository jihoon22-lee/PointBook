import json
import uuid
from typing import Any

import anyio
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, joinedload, selectinload
from starlette.datastructures import FormData

from app.auth import require_login
from app.db import get_db
from app.models import (
    AdminUser,
    BalanceAdjustment,
    BalanceRecord,
    BalanceRevision,
    LedgerOperation,
    Person,
)
from app.services.backup import BackupError
from app.services.dates import current_month
from app.services.identifiers import format_point_no
from app.services.integrity import (
    IntegrityReport,
    apply_repair,
    inspect_ledger,
    person_labels,
    repair_plan,
)
from app.services.ledger import (
    LedgerConflict,
    LedgerPlan,
    _reason,
    adjustment_payload,
    adjustment_plan,
    commit_plan,
    correction_payload,
    correction_plan,
    find_replay,
    start_write,
)
from app.services.observations import latest_observations
from app.template_utils import kst_datetime, render

router = APIRouter(prefix="/ledger", dependencies=[Depends(require_login)], tags=["ledger"])


def _fields(form: FormData) -> dict[str, str]:
    keys = (
        "month",
        "carry",
        "amount",
        "total",
        "note",
        "reason",
        "request_key",
        "plan_token",
    )
    return {key: str(form.get(key, "")) for key in keys}


def _payload(kind: str, person_id: int, values: dict[str, str]) -> dict[str, Any]:
    if kind == "correction":
        return correction_payload(
            person_id=person_id,
            month=values["month"],
            carry=values["carry"],
            amount=values["amount"],
            note=values["note"],
            reason=values["reason"],
        )
    return adjustment_payload(
        person_id=person_id,
        month=values["month"],
        total=values["total"],
        note=values["note"],
        reason=values["reason"],
    )


def _build(db: Session, kind: str, person_id: int, values: dict[str, str]) -> LedgerPlan:
    common: dict[str, Any] = {
        "person_id": person_id,
        "note": values["note"],
        "reason": values["reason"],
        "request_key": values["request_key"],
    }
    if kind == "correction":
        return correction_plan(
            db,
            **common,
            month=values["month"],
            carry=values["carry"],
            amount=values["amount"],
        )
    return adjustment_plan(db, **common, month=values["month"], total=values["total"])


def _person(db: Session, person_id: int) -> Person | None:
    return db.scalar(select(Person).options(joinedload(Person.team)).where(Person.id == person_id))


def _form(
    request: Request,
    db: Session,
    kind: str,
    person_id: int,
    values: dict[str, str],
    *,
    plan: LedgerPlan | None = None,
    error: str = "",
    status: int = 200,
    person: Person | None = None,
) -> Response:
    person = person if person is not None else _person(db, person_id)
    if person is None:
        return render(
            request,
            "ledger_form.html",
            {
                "error": "대상 인원을 찾을 수 없습니다.",
                "person": None,
                "values": values,
                "kind": kind,
            },
            404,
        )
    return render(
        request,
        "ledger_form.html",
        {
            "person": person,
            "kind": kind,
            "values": values,
            "plan": plan,
            "error": error,
            "observation": latest_observations(db, person_ids=[person_id]).get(person_id),
        },
        status,
    )


@router.get("")
def operations(
    request: Request, page: int = Query(default=1, ge=1, le=1000000), db: Session = Depends(get_db)
) -> Response:
    entries = list(
        db.scalars(
            select(LedgerOperation)
            .order_by(LedgerOperation.id.desc())
            .offset((page - 1) * 100)
            .limit(100)
        )
    )
    return render(
        request,
        "ledger_operations.html",
        {
            "entries": entries,
            "page": page,
            "total": db.scalar(select(func.count(LedgerOperation.id))) or 0,
        },
    )


MONTHLY_ACTION_LABELS = [
    ("new", "신규"),
    ("returned", "복귀"),
    ("kept", "재직 유지"),
    ("deactivated", "비재직 전환"),
    ("inactive_kept", "기존 비재직 잔액 보존"),
]


def _monthly_summary(
    db: Session, operation_id: int, changes: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """최초 월간 기록의 인원 연결로 현재 이름을 읽는다. 번호 재사용은 따라가지 않는다."""
    originals = db.execute(
        select(BalanceRevision.data_json, Person.name)
        .select_from(BalanceRevision)
        .join(BalanceRecord, BalanceRecord.id == BalanceRevision.record_id)
        .join(Person, Person.id == BalanceRecord.person_id)
        .where(
            BalanceRevision.operation_id == operation_id,
            BalanceRevision.version == 1,
        )
    )
    names: dict[str, str] = {}
    for raw, name in originals:
        try:
            point_no = json.loads(raw).get("profile", {}).get("point_no")
            if isinstance(point_no, str):
                names[point_no] = name
        except (TypeError, ValueError, AttributeError):
            continue
    summary = []
    for action, label in MONTHLY_ACTION_LABELS:
        members = [
            names.get(change["point_no"]) or format_point_no(change["point_no"])
            for change in changes
            if change.get("action") == action
        ]
        if members:
            summary.append({"label": label, "names": members})
    return summary


def _operation_people(
    db: Session, operation: LedgerOperation, details: dict[str, Any]
) -> tuple[dict[int, str], BalanceAdjustment | None]:
    """이름이나 재사용될 수 있는 포인트번호 대신 당시 연결된 인원으로 조회한다."""
    person_ids: set[int] = set()
    adjustment = None
    if operation.kind in {"correction", "repair"}:
        person_ids = {
            change["person_id"]
            for key in ("changes", "current_changes")
            for change in details.get(key, [])
            if isinstance(change.get("person_id"), int)
        }
    elif operation.kind == "adjustment":
        matches = db.scalars(
            select(BalanceAdjustment).where(BalanceAdjustment.operation_id == operation.id).limit(2)
        ).all()
        if len(matches) == 1:
            adjustment = matches[0]
            person_ids.add(adjustment.person_id)
    return person_labels(db, person_ids) if person_ids else {}, adjustment


def _applied(url: str) -> Response:
    """반영 직후 이동한 결과 화면에서만 반영 완료를 알린다. 저장된 결과 주소는 바꾸지 않는다."""
    return RedirectResponse(f"{url}?done=1", status_code=303)


@router.get("/operations/{key}")
def operation_detail(
    key: str, request: Request, done: str = "", db: Session = Depends(get_db)
) -> Response:
    operation = db.scalar(select(LedgerOperation).where(LedgerOperation.request_key == key))
    if operation is None:
        return RedirectResponse("/ledger", status_code=303)
    actor = db.get(AdminUser, operation.actor_id) if operation.actor_id else None
    details = json.loads(operation.detail_json)
    labels, adjustment = _operation_people(db, operation, details)
    summary = (
        _monthly_summary(db, operation.id, details.get("changes", []))
        if operation.kind == "monthly"
        else []
    )
    return render(
        request,
        "ledger_operation.html",
        {
            "operation": operation,
            "details": details,
            "actor": actor.username if actor else "작성자 미확인",
            "created_at": kst_datetime(operation.created_at),
            "done": done == "1",
            "monthly_summary": summary,
            "person_labels": labels,
            "adjustment": adjustment,
        },
    )


@router.get("/correct/{person_id}")
def correction_form(
    person_id: int, request: Request, month: str = "", db: Session = Depends(get_db)
) -> Response:
    person = db.scalar(
        select(Person)
        .options(
            joinedload(Person.team),
            selectinload(Person.balances).joinedload(BalanceRecord.snapshot),
        )
        .where(Person.id == person_id)
    )
    if person is None:
        return RedirectResponse("/people", status_code=303)
    records = sorted(person.balances, key=lambda r: r.snapshot.month, reverse=True)
    month = month or (records[0].snapshot.month if records else current_month())
    record = next((r for r in records if r.snapshot.month == month), None)
    values = {
        "month": month,
        "carry": str(record.carry_balance) if record else "",
        "amount": str(record.amount) if record else "",
        "total": "",
        "note": record.note if record else "",
        "reason": "",
        "request_key": uuid.uuid4().hex,
        "plan_token": "",
    }
    return _form(request, db, "correction", person_id, values, person=person)


@router.get("/adjust/{person_id}")
def adjustment_form(person_id: int, request: Request, db: Session = Depends(get_db)) -> Response:
    person = _person(db, person_id)
    if person is None:
        return RedirectResponse("/people", status_code=303)
    values = {
        "month": current_month(),
        "carry": "",
        "amount": "",
        "total": str(person.current_carry_balance + person.current_amount),
        "note": "",
        "reason": "",
        "request_key": uuid.uuid4().hex,
        "plan_token": "",
    }
    return _form(request, db, "adjustment", person_id, values)


async def _preview(request: Request, db: Session, kind: str, person_id: int) -> Response:
    values = _fields(await request.form())
    return await anyio.to_thread.run_sync(_preview_sync, request, db, kind, person_id, values)


def _preview_sync(
    request: Request, db: Session, kind: str, person_id: int, values: dict[str, str]
) -> Response:
    try:
        plan = _build(db, kind, person_id, values)
        return _form(request, db, kind, person_id, values, plan=plan)
    except ValueError as exc:
        return _form(request, db, kind, person_id, values, error=str(exc), status=400)


async def _apply(request: Request, db: Session, kind: str, person_id: int) -> Response:
    values = _fields(await request.form())
    return await anyio.to_thread.run_sync(_apply_sync, request, db, kind, person_id, values)


def _apply_sync(
    request: Request, db: Session, kind: str, person_id: int, values: dict[str, str]
) -> Response:
    try:
        payload = _payload(kind, person_id, values)
        replay = find_replay(db, values["request_key"], kind, payload)
        if replay:
            return _applied(replay.result_url)
        start_write(db)
        replay = find_replay(db, values["request_key"], kind, payload)
        if replay:
            db.rollback()
            return _applied(replay.result_url)
        plan = _build(db, kind, person_id, values)
        operation = commit_plan(db, plan, values["plan_token"], int(request.session["admin_id"]))
        db.commit()
        return _applied(operation.result_url)
    except BackupError:
        db.rollback()
        return _form(
            request,
            db,
            kind,
            person_id,
            values,
            error="변경 전 검증 백업을 만들 수 없어 반영하지 않았습니다. 백업 상태를 확인하세요.",
            status=409,
        )
    except (LedgerConflict, IntegrityError, OperationalError):
        db.rollback()
        return _form(
            request,
            db,
            kind,
            person_id,
            values,
            error="입력 또는 기준이 변경되었습니다. 전후 차이를 다시 검토하세요.",
            status=409,
        )
    except ValueError as exc:
        db.rollback()
        return _form(request, db, kind, person_id, values, error=str(exc), status=400)
    except Exception:  # noqa: BLE001 - 금융/개인정보 SQL 원문을 노출하지 않는다.
        db.rollback()
        return _form(
            request,
            db,
            kind,
            person_id,
            values,
            error="정정 처리에 실패해 변경을 롤백했습니다. 입력은 보존했습니다.",
            status=500,
        )


@router.post("/correct/{person_id}/preview")
async def correction_preview(
    person_id: int, request: Request, db: Session = Depends(get_db)
) -> Response:
    return await _preview(request, db, "correction", person_id)


@router.post("/correct/{person_id}/apply")
async def correction_apply(
    person_id: int, request: Request, db: Session = Depends(get_db)
) -> Response:
    return await _apply(request, db, "correction", person_id)


@router.post("/adjust/{person_id}/preview")
async def adjustment_preview(
    person_id: int, request: Request, db: Session = Depends(get_db)
) -> Response:
    return await _preview(request, db, "adjustment", person_id)


@router.post("/adjust/{person_id}/apply")
async def adjustment_apply(
    person_id: int, request: Request, db: Session = Depends(get_db)
) -> Response:
    return await _apply(request, db, "adjustment", person_id)


def _integrity_page(
    request: Request,
    db: Session,
    *,
    values: dict[str, str] | None = None,
    plan: LedgerPlan | None = None,
    report: IntegrityReport | None = None,
    error: str = "",
    status: int = 200,
) -> Response:
    if report is None:
        try:
            report = inspect_ledger(db)
        except LedgerConflict as exc:
            db.rollback()
            return render(
                request, "ledger_integrity.html", {"error": str(exc), "report": None}, 409
            )
    return render(
        request,
        "ledger_integrity.html",
        {
            "report": report,
            "plan": plan,
            "person_labels": person_labels(
                db,
                {change["person_id"] for change in plan.changes}
                | {current["person_id"] for current in plan.current_changes},
            )
            if plan
            else {},
            "values": values or {"request_key": uuid.uuid4().hex, "reason": ""},
            "error": error,
        },
        status,
    )


@router.get("/integrity")
def integrity(request: Request, db: Session = Depends(get_db)) -> Response:
    return _integrity_page(request, db)


@router.post("/repair/preview")
async def repair_preview(request: Request, db: Session = Depends(get_db)) -> Response:
    values = _fields(await request.form())
    return await anyio.to_thread.run_sync(_repair_preview_sync, request, db, values)


def _repair_preview_sync(request: Request, db: Session, values: dict[str, str]) -> Response:
    try:
        report = inspect_ledger(db)
        plan = repair_plan(
            db, reason=values["reason"], request_key=values["request_key"], report=report
        )
        return _integrity_page(request, db, values=values, plan=plan, report=report)
    except LedgerConflict as exc:
        return _integrity_page(request, db, values=values, error=str(exc), status=409)
    except ValueError as exc:
        return _integrity_page(request, db, values=values, error=str(exc), status=400)


@router.post("/repair/apply")
async def repair_apply(request: Request, db: Session = Depends(get_db)) -> Response:
    values = _fields(await request.form())
    return await anyio.to_thread.run_sync(_repair_apply_sync, request, db, values)


def _repair_apply_sync(request: Request, db: Session, values: dict[str, str]) -> Response:
    try:
        payload: dict[str, Any] = {
            "reason": _reason(values["reason"]),
            "scope": "calculated_fields",
        }
        replay = find_replay(db, values["request_key"], "repair", payload)
        if replay:
            return _applied(replay.result_url)
        start_write(db)
        replay = find_replay(db, values["request_key"], "repair", payload)
        if replay:
            db.rollback()
            return _applied(replay.result_url)
        plan = repair_plan(db, reason=values["reason"], request_key=values["request_key"])
        url = apply_repair(db, plan, values["plan_token"], int(request.session["admin_id"]))
        db.commit()
        return _applied(url)
    except (LedgerConflict, IntegrityError, OperationalError):
        db.rollback()
        return _integrity_page(
            request,
            db,
            values=values,
            error="기준이 변경되었습니다. 복구 계획을 다시 검토하세요.",
            status=409,
        )
    except ValueError as exc:
        db.rollback()
        return _integrity_page(request, db, values=values, error=str(exc), status=400)
    except Exception:  # noqa: BLE001
        db.rollback()
        return _integrity_page(
            request,
            db,
            values=values,
            error="복구 실패로 변경을 롤백했습니다. 보존 사본과 상태를 확인하세요.",
            status=500,
        )
