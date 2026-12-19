import json
import uuid
from typing import Any

import anyio
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, load_only
from starlette.datastructures import FormData

from app.auth import csrf_token, require_login
from app.config import get_settings
from app.db import get_db
from app.logging import get_logger
from app.models import MonthlyDraft, utcnow
from app.services.drafts import (
    DraftError,
    delete_draft,
    draft_state,
    get_draft,
    keep_reset_carries,
    payload_from_form,
    save_draft,
)
from app.services.ledger import ledger_version
from app.services.parsing import MAX_REVIEW_FORM_FIELDS, RawRequestRow
from app.services.request_profiles import visible_choices
from app.services.review import review_rows
from app.services.review_cells import protect_sheet
from app.template_utils import render

router = APIRouter(prefix="/drafts", dependencies=[Depends(require_login)], tags=["drafts"])


def _active_drafts(db: Session, owner_id: int) -> list[MonthlyDraft]:
    return list(
        db.scalars(
            select(MonthlyDraft)
            .options(
                load_only(
                    MonthlyDraft.id,
                    MonthlyDraft.month,
                    MonthlyDraft.updated_at,
                    MonthlyDraft.version,
                    MonthlyDraft.review_state,
                    MonthlyDraft.base_version,
                )
            )
            .where(
                MonthlyDraft.owner_id == owner_id,
                MonthlyDraft.status == "active",
                MonthlyDraft.expires_at > utcnow(),
            )
            .order_by(MonthlyDraft.updated_at.desc())
        )
    )


@router.get("")
def draft_list(request: Request, db: Session = Depends(get_db)) -> Response:
    owner_id = int(request.session["admin_id"])
    return render(
        request,
        "drafts.html",
        {
            "entries": _active_drafts(db, owner_id),
            "current_ledger_version": ledger_version(db),
            "keep_days": get_settings().draft_keep_days,
            "max_active": get_settings().draft_max_active,
        },
    )


@router.get("/session")
def draft_session(request: Request) -> Response:
    return JSONResponse({"csrf_token": csrf_token(request)}, headers={"Cache-Control": "no-store"})


@router.post("/save")
async def draft_save(request: Request, db: Session = Depends(get_db)) -> Response:
    form = await request.form(max_files=0, max_fields=MAX_REVIEW_FORM_FIELDS)
    return await anyio.to_thread.run_sync(_draft_save_sync, request, db, form)


def _draft_save_sync(request: Request, db: Session, form: FormData) -> Response:
    try:
        payload = payload_from_form(form)
        fork = form.get("fork") == "yes"
        draft = save_draft(
            db,
            owner_id=int(request.session["admin_id"]),
            payload=payload,
            request_key=uuid.uuid4().hex if fork else str(form.get("request_key", "")),
            draft_id="" if fork else str(form.get("draft_id", "")),
            version="" if fork else str(form.get("draft_version", "")),
            fork_from=str(form.get("draft_id", "")) if fork else "",
        )
        state = draft_state(draft)
        updates = _row_updates(payload, json.loads(draft.payload_json))
        if updates:
            state["row_updates"] = updates
        return JSONResponse(state, headers={"Cache-Control": "no-store"})
    except DraftError as exc:
        return JSONResponse({"error": str(exc)}, status_code=exc.status)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        get_logger().error("초안 API 저장 실패(%s): 변경을 롤백했습니다.", type(exc).__name__)
        return JSONResponse(
            {"error": "초안을 저장하지 못했습니다. 입력은 이 화면에 남아 있습니다."},
            status_code=500,
        )


def _row_updates(submitted: dict[str, Any], saved: dict[str, Any]) -> dict[str, dict[str, str]]:
    """브라우저가 전송한 행 중 서버가 연결·이월을 재계산한 행만 돌려준다."""
    result = {}
    for before, after in zip(submitted["rows"], saved["rows"], strict=True):
        keys = (
            "point_no",
            "personal_no",
            "name",
            "team",
            "grade",
            "account_type",
            "carry",
            "link_state",
            "profile_review",
        )
        changed = {k: after[k] for k in keys if before.get(k, "") != after[k]}
        if changed:
            if before.get("carry") and not after["carry"]:
                changed["reason"] = (
                    "인원 연결이 바뀌었습니다. 재검수 후 이월 잔액을 다시 입력하세요."
                )
            result[after["row_id"]] = changed
    return result


@router.get("/{draft_id}")
def draft_open(draft_id: str, request: Request, db: Session = Depends(get_db)) -> Response:
    from app.routers.monthly import review_response

    try:
        draft = get_draft(db, draft_id, int(request.session["admin_id"]))
        if draft.status == "confirmed":
            return RedirectResponse(draft.result_url, status_code=303)
        payload = json.loads(draft.payload_json)
        rows = [RawRequestRow(**row) for row in payload["rows"]]
        protect_sheet(rows, payload)
        review = review_rows(
            db,
            payload["month"],
            rows,
            payload["expected_count"],
            payload["expected_amount"],
            import_notice=payload.get("import_notice", ""),
        )
        info = draft_state(draft)
        if actions := payload.get("pending_choices"):
            review.token = ""
            info["pending_choices"] = visible_choices(actions, rows, review.raw_rows)
            if len(actions) != len(info["pending_choices"]):
                info["choice_warning"] = (
                    "기준 정보가 달라진 행의 선택을 해제했습니다. 비교한 뒤 다시 선택하세요."
                )
        if request.query_params.get("roster") == "checked":
            info["roster_auto"] = sum(state == "auto" for state in review.row_states.values())
            info["roster_pending"] = sum(
                row.row_id not in review.linked_people
                and (review.row_states.get(row.row_id) != "new" or bool(row.source_issue))
                for row in review.raw_rows
            )
        return review_response(
            request,
            payload["month"],
            review,
            db=db,
            request_key=draft.request_key,
            draft_info=info,
            input_source=payload["source"],
            deactivated=payload["deactivated"],
            absent_bindings=payload.get("absent_bindings", {}),
            preserved_absent_carries=payload.get("preserved_absent_carries", [])
            + keep_reset_carries(payload, rows, review),
            expected_count=payload["expected_count"],
            expected_amount=payload["expected_amount"],
            notice="저장된 입력을 복구했습니다. 현재 기준의 변경 예상을 확인한 뒤 확정하세요.",
        )
    except DraftError as exc:
        owner_id = int(request.session["admin_id"])
        return render(
            request,
            "drafts.html",
            {
                "entries": _active_drafts(db, owner_id),
                "current_ledger_version": ledger_version(db),
                "error": str(exc),
                "keep_days": get_settings().draft_keep_days,
                "max_active": get_settings().draft_max_active,
            },
            exc.status,
        )


@router.post("/{draft_id}/delete")
async def draft_delete(draft_id: str, request: Request, db: Session = Depends(get_db)) -> Response:
    form = await request.form()
    return await anyio.to_thread.run_sync(_draft_delete_sync, draft_id, request, db, form)


def _draft_delete_sync(draft_id: str, request: Request, db: Session, form: FormData) -> Response:
    try:
        if form.get("confirm_delete") != "yes":
            raise DraftError("초안 삭제 확인이 필요합니다.")
        delete_draft(
            db,
            draft_id=draft_id,
            owner_id=int(request.session["admin_id"]),
            version=str(form.get("draft_version", "")),
        )
        return RedirectResponse("/drafts", status_code=303)
    except DraftError as exc:
        owner_id = int(request.session["admin_id"])
        return render(
            request,
            "drafts.html",
            {
                "entries": _active_drafts(db, owner_id),
                "current_ledger_version": ledger_version(db),
                "error": str(exc),
                "keep_days": get_settings().draft_keep_days,
                "max_active": get_settings().draft_max_active,
            },
            exc.status,
        )
