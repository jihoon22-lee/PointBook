import json
import re
import uuid
from typing import Any

import anyio
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, joinedload
from starlette.datastructures import FormData
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.ai.factory import provider_labels
from app.auth import form_file_limit, require_login
from app.config import get_settings
from app.db import get_db
from app.logging import get_logger
from app.models import MonthlySnapshot, Person
from app.services import stats
from app.services.absent_carries import (
    bindings_from_form,
    preserved_entries,
    preserved_from_form,
    prior_row_carry,
    reconcile,
)
from app.services.backup import BackupError, backup_database, before_write
from app.services.balance import build_balance_records, create_monthly_snapshot
from app.services.carry_inputs import carry_input_state
from app.services.dates import current_month, validate_month
from app.services.drafts import (
    DraftError,
    confirm_draft,
    draft_payload,
    draft_state,
    payload_from_form,
    recover_draft_roster,
    review_and_save_draft,
    verify_draft_for_confirm,
)
from app.services.history import profile_for_person
from app.services.identifiers import normalize_point_no
from app.services.import_notes import join_notices, normalize_notice, split_notice
from app.services.ledger import LedgerConflict, add_operation, find_replay
from app.services.observations import has_later_observation
from app.services.paired_images import merge_roster
from app.services.parsing import MAX_REVIEW_FORM_FIELDS, RawRequestRow, parse_pasted_raw, stored_row
from app.services.request_profiles import (
    ManualLink,
    pending_from_form,
    reset_target,
    visible_choices,
)
from app.services.review import (
    Review,
    canonical_money,
    canonical_row,
    carry_values,
    deactivated_from_form,
    matches_token,
    raw_rows_from_form,
    review_rows,
)
from app.services.review_cells import confirmed_numbers
from app.services.roster_recovery import can_recover_roster
from app.services.sync import ABSENT_ACTIONS, RequestRow, apply_analysis
from app.services.tenure import tenure_labels
from app.services.validation import MAX_TOTAL
from app.services.vision import read_images
from app.services.xlsx import FORM_VERSION, extract_request, request_template
from app.template_utils import render

router = APIRouter(prefix="/monthly", dependencies=[Depends(require_login)], tags=["monthly"])
ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".xlsx"}


async def monthly_form(request: Request) -> FormData:
    return await request.form(
        max_files=form_file_limit(request.url.path),
        max_fields=MAX_REVIEW_FORM_FIELDS,
    )


def _parse_row_fields(form: FormData) -> list[RequestRow]:
    return [r.validated() for r in raw_rows_from_form(form)]


@router.get("")
def monthly_home(request: Request, db: Session = Depends(get_db)) -> Response:
    return render(
        request,
        "monthly.html",
        {
            "summary": list(
                reversed(stats.trend(db, account_type="all", operation_id=stats.report_cutoff(db)))
            ),
            "month_statuses": {
                month: status
                for month, status in db.execute(
                    select(MonthlySnapshot.month, MonthlySnapshot.status)
                )
            },
            "month": current_month(),
            "done": request.query_params.get("done"),
            "ai_provider": get_settings().ai_provider,
            "ai_labels": provider_labels(get_settings()),
        },
    )


def _error_response(
    request: Request,
    db: Session,
    month: str,
    message: str,
    pasted: str = "",
) -> Response:
    return render(
        request,
        "monthly.html",
        {
            "month": month,
            "month_statuses": {
                month: status
                for month, status in db.execute(
                    select(MonthlySnapshot.month, MonthlySnapshot.status)
                )
            },
            "error": message,
            "pasted": pasted,
            "ai_provider": get_settings().ai_provider,
            "ai_labels": provider_labels(get_settings()),
            "summary": list(
                reversed(stats.trend(db, account_type="all", operation_id=stats.report_cutoff(db)))
            ),
        },
        400,
    )


def review_tenures(
    db: Session, review: Review
) -> tuple[dict[str, str], dict[str, list[dict[str, str]]]]:
    """연결된 인원과 연결 후보의 장부 기준 재직 기간. 화면 참고용이며 저장하지 않는다."""
    candidate_ids = {
        int(candidate["value"].split(":")[0])
        for options in review.candidates.values()
        for candidate in options
    }
    ids = candidate_ids | set(review.linked_people.values())
    if not ids:
        return {}, review.candidates
    labels = tenure_labels(db, list(db.scalars(select(Person).where(Person.id.in_(ids)))))
    shown = {pid: label for pid, label in labels.items() if label != "-"}  # 공용계정 제외
    candidates = {
        row_id: [
            {
                **candidate,
                "label": candidate["label"] + f" · 재직 {shown[pid]}",
            }
            if (pid := int(candidate["value"].split(":")[0])) in shown
            else candidate
            for candidate in options
        ]
        for row_id, options in review.candidates.items()
    }
    tenures = {row_id: shown[pid] for row_id, pid in review.linked_people.items() if pid in shown}
    return tenures, candidates


def review_response(
    request: Request,
    month: str,
    review: Review,
    *,
    request_key: str = "",
    draft_info: dict[str, Any] | None = None,
    input_source: str = "manual",
    deactivated: dict[str, str] | None = None,
    absent_bindings: dict[str, str] | None = None,
    preserved_absent_carries: list[str] | None = None,
    expected_count: str = "",
    expected_amount: str = "",
    message: str = "",
    notice: str = "",
    status: int = 200,
    db: Session | None = None,
) -> Response:
    tenures, candidates = review_tenures(db, review) if db is not None else ({}, review.candidates)
    absent = reconcile(
        month,
        review.analysis.changes or None,
        deactivated or {},
        absent_bindings or {},
        preserved_absent_carries or [],
    )
    deactivated = absent.values
    needed = {c.point_no for c in review.analysis.changes if c.action in ABSENT_ACTIONS}
    obsolete = {point: value for point, value in deactivated.items() if point not in needed}
    row_carry_states = {row.row_id: carry_input_state(row.carry) for row in review.raw_rows}
    absent_carry_states = {
        point: carry_input_state(
            deactivated.get(point, ""), previous_total=review.prev_totals.get(point)
        )
        for point in needed
    }
    states = [*row_carry_states.values(), *absent_carry_states.values()]
    return render(
        request,
        "review.html",
        {
            **(draft_info or {}),
            "input_source": input_source,
            "has_saved_roster": input_source == "image"
            and can_recover_roster(review.import_notice),
            "draft_keep_days": get_settings().draft_keep_days,
            "rows": review.raw_rows,
            "candidates": candidates,
            "tenures": tenures,
            "pending_links": review.pending_links,
            "row_states": review.row_states,
            "profile_differences": review.profile_differences,
            "pending_profiles": review.pending_profiles,
            "other_errors": {
                key: value
                for key, value in review.errors.items()
                if key not in review.pending_links
            },
            "analysis": review.analysis,
            "new_teams": review.new_teams,
            "row_changes": {
                change.point_no: {
                    "action": change.action,
                    "team_changed": change.team_changed,
                    "profile_changed": change.profile_changed,
                }
                for change in review.analysis.changes
            },
            "month": month,
            "errors": review.errors,
            "error_fields": review.error_fields,
            "warnings": review.warnings,
            "import_notice": review.import_notice,
            "import_notice_summary": split_notice(review.import_notice)[0],
            "import_notice_evidence": split_notice(review.import_notice)[1],
            "review_token": review.token,
            "request_key": request_key or uuid.uuid4().hex,
            "prev_totals": review.prev_totals,
            "row_carry_states": row_carry_states,
            "absent_carry_states": absent_carry_states,
            "carry_counts": {
                state: sum(item.status == state for item in states)
                for state in ("missing", "complete", "error")
            },
            "max_carry": MAX_TOTAL,
            "request_amount": review.request_amount,
            "input_amount": review.input_amount,
            "previous_count": review.previous_count,
            "previous_amount": review.previous_amount,
            "expected_count": expected_count,
            "expected_amount": expected_amount,
            "deactivated_carries": deactivated,
            "absent_bindings": absent.bindings,
            "preserved_absent_carries": preserved_entries(absent.preserved),
            "obsolete_carries": obsolete,
            "error": message,
            "notice": notice,
        },
        status,
    )


async def _read_bounded_upload(
    uploaded: StarletteUploadFile, max_bytes: int, too_large_message: str
) -> bytes:
    data = await uploaded.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(too_large_message)
    return data


async def _parse_uploaded_file(
    file: StarletteUploadFile,
    roster_file: object,
    month: str,
    form: FormData,
) -> tuple[list[RawRequestRow], str, FormData]:
    settings = get_settings()
    filename = file.filename or ""
    ext = f".{filename.lower().rsplit('.', 1)[-1]}" if "." in filename else ""
    if ext not in ALLOWED_IMAGE_EXTS:
        raise ValueError(
            "요청서 파일: 지원하지 않는 파일 형식입니다. (png, jpg, jpeg, webp, heic, 표준 xlsx)"
        )
    max_bytes = settings.max_upload_mb * 1024 * 1024
    data = await _read_bounded_upload(
        file, max_bytes, f"요청서 파일이 너무 큽니다. (최대 {settings.max_upload_mb}MB)"
    )
    has_roster = isinstance(roster_file, StarletteUploadFile) and bool(roster_file.filename)
    if ext == ".xlsx":
        if has_roster:
            raise ValueError("개인번호 명단은 요청서 사진과 함께 사용해 주세요.")
        parsed = await extract_request(data, filename)
        if parsed.month != month:
            raise ValueError(
                f"파일 처리 월({parsed.month})과 선택 월({month})이 다릅니다. 원본을 확인해 주세요."
            )
        return parsed.rows, "xlsx", form
    if not isinstance(roster_file, StarletteUploadFile) or not roster_file.filename:
        read = (await read_images([(data, filename, False)]))[0]
        return read.rows, "image", FormData([*form.multi_items(), ("import_notice", read.notice)])
    roster_data = await _read_bounded_upload(
        roster_file,
        max_bytes,
        f"개인번호 명단 사진이 너무 큽니다. (최대 {settings.max_upload_mb}MB)",
    )
    payment, roster_read = await read_images(
        [(data, filename, False), (roster_data, roster_file.filename or "", True)]
    )
    paired = await anyio.to_thread.run_sync(merge_roster, payment.rows, roster_read.rows)
    notice = join_notices(payment.notice, roster_read.notice, paired.import_notice)
    return paired.rows, "image", FormData([*form.multi_items(), ("import_notice", notice)])


@router.post("/upload")
async def upload(request: Request, db: Session = Depends(get_db)) -> Response:
    form = await monthly_form(request)
    month = str(form.get("month", ""))
    pasted = str(form.get("pasted", ""))
    rows: list[RawRequestRow] = []
    source = "paste" if pasted.strip() else "image"
    file = form.get("file")
    roster_file = form.get("roster_file")
    has_file = isinstance(file, StarletteUploadFile) and bool(file.filename)
    has_roster = isinstance(roster_file, StarletteUploadFile) and bool(roster_file.filename)
    try:
        uploaded_keys = [
            key for key, value in form.multi_items() if isinstance(value, StarletteUploadFile)
        ]
        if len(uploaded_keys) != len(set(uploaded_keys)) or set(uploaded_keys) - {
            "file",
            "roster_file",
        }:
            raise ValueError("요청서 사진과 개인번호 명단을 각각 한 장씩 선택해 주세요.")
        if pasted.strip() and (has_file or has_roster):
            raise ValueError("파일과 붙여넣기 중 하나만 선택해 주세요.")
        if has_roster and not has_file:
            raise ValueError("개인번호 명단과 함께 금액이 있는 요청서 사진을 선택해 주세요.")
        if pasted.strip():
            rows = await anyio.to_thread.run_sync(parse_pasted_raw, pasted)
        elif isinstance(file, StarletteUploadFile) and file.filename:
            rows, source, form = await _parse_uploaded_file(file, roster_file, month, form)
        if not rows:
            raise ValueError(
                "인식된 인원이 없습니다. 사진을 다시 업로드하거나 표를 붙여넣기해 주세요."
            )
    except ValueError as exc:
        return await anyio.to_thread.run_sync(_error_response, request, db, month, str(exc), pasted)
    finally:
        for _, uploaded in form.multi_items():
            if isinstance(uploaded, StarletteUploadFile):
                await uploaded.close()
    # 표준 XLSX는 유형 계약을 그대로 쓴다. 다른 입력도 유형이 생략된 행만 보완한다.
    return await anyio.to_thread.run_sync(_finish_upload, request, db, month, rows, source, form)


def _finish_upload(
    request: Request,
    db: Session,
    month: str,
    rows: list[RawRequestRow],
    source: str,
    form: FormData,
) -> Response:
    if source != "xlsx":
        shared_points = set(
            db.scalars(select(Person.point_no).where(Person.account_type == "shared"))
        )
        for row in rows:
            try:
                point = normalize_point_no(row.point_no)
            except ValueError:
                continue
            if (
                point in shared_points
                and row.account_type == "person"
                and row.account_type_input == "omitted"
            ):
                row.account_type = "shared"
    return store_review_response(request, db, month, rows, source=source, form=form)


def _submitted_info(form: FormData, rows: list[RawRequestRow], result: Review) -> dict[str, Any]:
    return {
        "draft_id": str(form.get("draft_id", "")),
        "draft_version": str(form.get("draft_version", "")),
        "pending_choices": visible_choices(pending_from_form(form), rows, result.raw_rows),
    }


def _preserve_before_link(form: FormData, row: RawRequestRow, month: str) -> FormData:
    if not row.carry:
        return form
    previous = prior_row_carry(stored_row(row), month, row.carry)
    return FormData([*form.multi_items(), ("preserved_absent_carry", previous)])


@router.post("/link")
async def link_person(request: Request, db: Session = Depends(get_db)) -> Response:
    """선택한 인원의 포인트번호를 보완하고 프로필 차이는 별도 확인한다."""
    form = await monthly_form(request)
    return await anyio.to_thread.run_sync(_link_person_sync, request, db, form)


def _link_person_sync(request: Request, db: Session, form: FormData) -> Response:
    month = str(form.get("month", ""))
    try:
        rows = raw_rows_from_form(form)
    except ValueError as exc:
        return _error_response(request, db, month, str(exc))
    try:
        row_id = str(form.get("link_row", ""))
        targets = [(index, row) for index, row in enumerate(rows) if row.row_id == row_id]
        if len(targets) != 1:
            raise ValueError("연결할 요청서 행을 확인하세요.")
        submitted_id = next(
            (
                key.removeprefix("row_id_")
                for key, value in form.multi_items()
                if key.startswith("row_id_") and value == row_id
            ),
            "",
        )
        selection = str(form.get(f"link_person_{submitted_id}", ""))
        if not re.fullmatch(r"[1-9][0-9]{0,17}:[1-9][0-9]{0,17}", selection):
            raise ValueError("연결할 기존 인원을 선택하세요.")
        person_id, version = (int(value) for value in selection.split(":"))
        person = db.scalar(
            select(Person).options(joinedload(Person.team)).where(Person.id == person_id)
        )
        if person is None or person.version != version:
            raise ValueError("선택한 인원 정보가 변경되었습니다. 다시 검수하여 후보를 확인하세요.")
        link = ManualLink(row_id, person_id, version, person.point_no)
    except ValueError as exc:
        result = review_rows(db, month, rows, import_notice=str(form.get("import_notice", "")))
        result.errors["link"] = str(exc)
        if len(targets) == 1:
            result.error_fields["link"] = (
                f"link_person_{targets[0][0]}"
                if result.candidates.get(row_id)
                else f"point_no_{targets[0][0]}"
            )
        result.token = ""
        return review_response(
            request,
            month,
            result,
            db=db,
            request_key=str(form.get("request_key", "")),
            draft_info=_submitted_info(form, rows, result),
            input_source=str(form.get("input_source", "manual")),
            deactivated=deactivated_from_form(form),
            absent_bindings=bindings_from_form(form),
            preserved_absent_carries=preserved_from_form(form),
            expected_count=str(form.get("expected_count", "")),
            expected_amount=str(form.get("expected_amount", "")),
            status=400,
        )
    return store_review_response(request, db, month, rows, form=form, link=link)


@router.post("/choose")
@router.post("/new")
async def choose_profile(request: Request, db: Session = Depends(get_db)) -> Response:
    """화면에 표시된 비교에 대한 선택만 초안에 저장한다."""
    form = await monthly_form(request)
    return await anyio.to_thread.run_sync(_choose_profile_sync, request, db, form)


def _choose_profile_sync(request: Request, db: Session, form: FormData) -> Response:
    month = str(form.get("month", ""))
    try:
        rows = raw_rows_from_form(form)
    except ValueError as exc:
        return _error_response(request, db, month, str(exc))
    if request.url.path.endswith("/choose"):
        return store_review_response(request, db, month, rows, form=form)
    try:
        row_id = str(form.get("new_row", ""))
        targets = [row for row in rows if row.row_id == row_id]
        if len(targets) != 1:
            raise ValueError("선택할 요청서 행을 확인하세요.")
        row = targets[0]
        form = _preserve_before_link(form, row, month)
        reset_target(row)
        row.point_no, row.link_state, row.carry = "", "new", ""
    except ValueError as exc:
        result = review_rows(db, month, rows, import_notice=str(form.get("import_notice", "")))
        result.token = ""
        return review_response(
            request,
            month,
            result,
            db=db,
            request_key=str(form.get("request_key", "")),
            draft_info=_submitted_info(form, rows, result),
            input_source=str(form.get("input_source", "manual")),
            deactivated=deactivated_from_form(form),
            absent_bindings=bindings_from_form(form),
            preserved_absent_carries=preserved_from_form(form),
            expected_count=str(form.get("expected_count", "")),
            expected_amount=str(form.get("expected_amount", "")),
            message=str(exc),
            status=409,
        )
    return store_review_response(request, db, month, rows, form=form)


@router.post("/recover-roster")
@router.post("/review")
async def review(request: Request, db: Session = Depends(get_db)) -> Response:
    form = await monthly_form(request)
    return await anyio.to_thread.run_sync(_review_sync, request, db, form)


def _review_sync(request: Request, db: Session, form: FormData) -> Response:
    month = str(form.get("month", ""))
    try:
        recover = request.url.path == "/monthly/recover-roster"
        rows = raw_rows_from_form(
            form, clear_source_issues=not recover and form.get("input_source") != "xlsx"
        )
    except ValueError as exc:
        return _error_response(request, db, month, str(exc))
    return store_review_response(request, db, month, rows, form=form, recover=recover)


def store_review_response(
    request: Request,
    db: Session,
    month: str,
    rows: list[RawRequestRow],
    *,
    form: FormData | None = None,
    source: str = "manual",
    recover: bool = False,
    link: ManualLink | None = None,
) -> Response:
    form = form or FormData()
    source = str(form.get("input_source", source))
    expected_count = str(form.get("expected_count", ""))
    expected_amount = str(form.get("expected_amount", ""))
    deactivated = deactivated_from_form(form)
    key = str(form.get("request_key", "")) or uuid.uuid4().hex
    import_notice = normalize_notice(str(form.get("import_notice", "")))
    result: Review | None = None
    info: dict[str, Any] = {
        "draft_id": str(form.get("draft_id", "")),
        "draft_version": str(form.get("draft_version", "")),
    }
    status, message = 200, ""
    pending = pending_from_form(form)
    choices = None
    if request.url.path == "/monthly/choose":
        choices = [str(v) for v in form.getlist("profile_choice")]
        if form.get("apply_choices") == "yes":
            choices.extend(pending)
            pending = []
    try:
        payload = draft_payload(
            month,
            rows,
            deactivated=deactivated,
            absent_bindings=bindings_from_form(form),
            preserved_absent_carries=preserved_from_form(form),
            expected_count=expected_count,
            expected_amount=expected_amount,
            source=source,
            import_notice=import_notice,
        )
        # 새 대상을 저장할 때만 그 행의 이전 비교 선택을 해제한다.
        cleared = (
            link.row_id
            if link
            else str(form.get("new_row", ""))
            if request.url.path == "/monthly/new"
            else ""
        )
        remaining = [a for a in pending if a.partition(":")[0] != cleared]
        if remaining:
            payload["pending_choices"] = remaining
        owner = int(request.session["admin_id"])
        if recover:
            draft, result = recover_draft_roster(
                db,
                owner_id=owner,
                payload=payload,
                request_key=key,
                draft_id=info["draft_id"],
                version=info["draft_version"],
            )
        else:
            checked = (
                confirmed_numbers(form)
                if request.url.path == "/monthly/review" and source == "xlsx"
                else None
            )
            draft, result = review_and_save_draft(
                db,
                owner_id=owner,
                payload=payload,
                request_key=key,
                draft_id=info["draft_id"],
                version=info["draft_version"],
                confirmed=checked,
                choices=choices,
                link=link,
            )
        info = draft_state(draft)
        if result.errors:
            info["saved_preserved"] = json.loads(draft.payload_json).get(
                "preserved_absent_carries", []
            )
        status = 400 if result.errors and not recover else 200
    except DraftError as exc:
        status, message = exc.status, str(exc)
    except Exception as exc:  # noqa: BLE001 - 초안 실패는 원문을 보존하고 안전하게 알린다.
        db.rollback()
        get_logger().error("초안 저장 실패(%s): 입력을 보존했습니다.", type(exc).__name__)
        status, message = (
            500,
            "초안을 저장하지 못했습니다. 화면의 입력을 보존했습니다. 다시 저장하세요.",
        )
    if status == 200 and info.get("draft_saved_at"):
        url = "/drafts/" + str(info["draft_id"])
        return RedirectResponse(url + ("?roster=checked" if recover else ""), status_code=303)
    if result is None:
        # 저장 실패도 제출 원문을 현재 기준으로 보여준다. 성공 경로는 잠금 안 검수만 쓴다.
        result = review_rows(
            db,
            month,
            rows,
            expected_count,
            expected_amount,
            import_notice=import_notice,
        )
    if choices is not None or pending or status >= 409:
        result.token = ""
    if pending or choices is not None:
        actions = remaining if info.get("draft_saved_at") else pending_from_form(form)
        info["pending_choices"] = visible_choices(actions, rows, result.raw_rows)
    preserved = info.pop("saved_preserved", preserved_from_form(form))
    return review_response(
        request,
        month,
        result,
        db=db,
        request_key=key,
        draft_info=info,
        input_source=source,
        deactivated=deactivated,
        absent_bindings=bindings_from_form(form),
        preserved_absent_carries=preserved,
        expected_count=expected_count,
        expected_amount=expected_amount,
        message=message,
        status=status,
    )


@router.post("/start")
async def start_monthly(request: Request, db: Session = Depends(get_db)) -> Response:
    form = await monthly_form(request)
    # 업로드 폼에서 누른 버튼이므로 선택한 사진은 쓰지 않고 닫는다.
    for _, uploaded in form.multi_items():
        if isinstance(uploaded, StarletteUploadFile):
            await uploaded.close()
    return await anyio.to_thread.run_sync(
        lambda: store_review_response(
            request,
            db,
            str(form.get("month", current_month())),
            [RawRequestRow()],
            source="manual",
        )
    )


@router.post("/confirm")
async def confirm(request: Request, db: Session = Depends(get_db)) -> Response:
    form = await monthly_form(request)
    return await anyio.to_thread.run_sync(_confirm_sync, request, db, form)


def _confirm_payload(
    month: str,
    rows: list[RawRequestRow],
    deactivated: dict[str, str],
    expected_count: str,
    expected_amount: str,
    import_notice: str,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "month": month,
        "rows": [canonical_row(row, include_carry=True) for row in rows],
        "deactivated": {
            point: canonical_money(value, balance=True) for point, value in deactivated.items()
        },
        "expected_count": expected_count,
        "expected_amount": canonical_money(expected_amount, expected=True),
    }
    if import_notice:
        payload["import_notice"] = import_notice
    return payload


def _precheck_confirm(
    form: FormData,
    month: str,
    result: Review,
    deactivated: dict[str, str],
    replay_error: str,
) -> tuple[str, int] | None:
    if pending_from_form(form) or form.get("profile_choice"):
        return "모아 둔 인원 정보 선택을 검수한 뒤 확정하세요.", 409
    if result.pending_profiles:
        return (
            "기존 정보와 다른 항목의 값을 먼저 선택하세요.",
            409 if form.get("review_token") else 400,
        )
    if result.errors:
        if "month" in result.errors and form.get("review_token"):
            try:
                validate_month(month)
            except ValueError:
                pass
            else:
                return ("다른 작업으로 처리 월의 기준이 변경되었습니다. 다시 검수하세요.", 409)
        return ("", 400)
    if replay_error:
        return (replay_error, 409)
    if not matches_token(str(form.get("review_token", "")), result.digest):
        return (
            "목록·월·기준 정보가 변경되었거나 검수가 만료되었습니다. 새 변경 예상을 확인하고 다시 확정하세요.",
            409,
        )
    _, errors = carry_values(result, deactivated, bindings_from_form(form))
    if errors:
        result.errors.update(errors)
        return ("모든 처리 대상의 이월 잔액을 확인해 주세요.", 400)
    if result.warnings and form.get("ack_warnings") != "yes":
        return ("처리 월과 누락·합계 경고를 확인한 뒤 확인란을 선택해 주세요.", 400)
    return None


def _persist_confirm(
    db: Session,
    *,
    admin_id: int,
    form: FormData,
    month: str,
    result: Review,
    carries: dict[str, int],
    request_key: str,
    payload: dict[str, Any],
    draft: Any,
) -> str:
    # 검수 이후 생긴 이후 월 관측 뒤로 기록을 쓰지 않는다. 건너뛰지 않고 전체를 되돌린다.
    existing_ids = [c.person_id for c in result.analysis.changes if c.person_id is not None]
    if has_later_observation(db, month, existing_ids):
        raise LedgerConflict(
            "이후 월의 잔액 관측이 있는 인원이 있어 이 월을 확정할 수 없습니다. 다시 검수하세요."
        )
    if before_write(db, backup_database) is None:
        raise BackupError("변경 전 검증 백업을 만들 수 없습니다.")
    before = {
        p.point_no: profile_for_person(p)
        for p in db.scalars(select(Person).options(joinedload(Person.team))).all()
    }
    operation = add_operation(
        db,
        request_key=request_key,
        kind="monthly",
        payload=payload,
        actor_id=admin_id,
        reason=f"{month} 월간 요청서 확정",
        details={
            "month": month,
            "changes": [
                {
                    "point_no": c.point_no,
                    "before": before.get(c.point_no),
                    "action": c.action,
                    "amount": c.amount,
                    "carry_balance": carries[c.point_no],
                }
                for c in result.analysis.changes
            ],
        },
        result_url=f"/monthly?done=1&operation={request_key}",
    )
    apply_analysis(db, result.analysis)
    db.flush()
    people = {p.point_no: p for p in db.scalars(select(Person)).all()}
    carry_map = {people[c.point_no].id: carries[c.point_no] for c in result.analysis.changes}
    amount_map = {people[c.point_no].id: c.amount for c in result.analysis.changes}
    # 확정 직전 같은 쓰기 잠금 안에서 다시 대조한 직전 잔액이다. 0원과 미관측을 구분한다.
    previous = {
        people[c.point_no].id: result.prev_totals[c.point_no]
        for c in result.analysis.changes
        if c.point_no in result.prev_totals
    }
    records = build_balance_records(db, month, carry_map, amount_map, locked_previous=previous)
    by_id = {p.id: p for p in people.values()}
    notes = {row.point_no: row.note for row in result.rows}
    for record in records:
        person = by_id[record.person_id]
        record.note = notes.get(person.point_no, "")
        person.version += 1
        person.current_carry_balance, person.current_amount = (
            record.carry_balance,
            record.amount,
        )
    create_monthly_snapshot(db, month, records, commit=False, operation_id=operation.id)
    confirm_draft(draft, payload_from_form(form), operation.result_url)
    db.commit()
    return operation.result_url


def _confirm_sync(request: Request, db: Session, form: FormData) -> Response:
    month = str(form.get("month", ""))
    expected_count, expected_amount = (
        str(form.get("expected_count", "")),
        str(form.get("expected_amount", "")),
    )
    try:
        rows = raw_rows_from_form(form)
    except ValueError as exc:
        return _error_response(request, db, month, str(exc))
    deactivated = deactivated_from_form(form)
    request_key = str(form.get("request_key", ""))
    import_notice = normalize_notice(str(form.get("import_notice", "")))
    payload = _confirm_payload(
        month, rows, deactivated, expected_count, expected_amount, import_notice
    )
    replay_error = ""
    try:
        replay = find_replay(db, request_key, "monthly", payload)
        if replay:
            return RedirectResponse(replay.result_url, status_code=303)
    except ValueError as exc:
        replay_error = str(exc)
    result = review_rows(
        db, month, rows, expected_count, expected_amount, import_notice=import_notice
    )

    def response(message: str = "", status: int = 400) -> Response:
        return review_response(
            request,
            month,
            result,
            db=db,
            request_key=request_key,
            draft_info=_submitted_info(form, rows, result),
            input_source=str(form.get("input_source", "manual")),
            deactivated=deactivated,
            absent_bindings=bindings_from_form(form),
            preserved_absent_carries=preserved_from_form(form),
            expected_count=expected_count,
            expected_amount=expected_amount,
            message=message,
            status=status,
        )

    precheck = _precheck_confirm(form, month, result, deactivated, replay_error)
    if precheck is not None:
        return response(*precheck)
    token = str(form.get("review_token", ""))
    # SQLite writer를 먼저 직렬화하고 승인한 상태를 같은 트랜잭션 안에서 재검증한다.
    db.rollback()
    try:
        db.execute(text("BEGIN IMMEDIATE"))
        replay = find_replay(db, request_key, "monthly", payload)
        if replay:
            db.rollback()
            return RedirectResponse(replay.result_url, status_code=303)
        locked = review_rows(
            db, month, rows, expected_count, expected_amount, import_notice=import_notice
        )
        if locked.errors or locked.pending_profiles or not matches_token(token, locked.digest):
            result = locked
            db.rollback()
            return response("다른 작업으로 기준이 변경되었습니다. 다시 검수해 주세요.", 409)
        result = locked
        carries, locked_errors = carry_values(result, deactivated, bindings_from_form(form))
        if locked_errors:
            result.errors.update(locked_errors)
            db.rollback()
            return response()
        admin_id = int(request.session["admin_id"])
        draft = verify_draft_for_confirm(
            db,
            draft_id=str(form.get("draft_id", "")),
            owner_id=admin_id,
            version=str(form.get("draft_version", "")),
            request_key=request_key,
        )
        result_url = _persist_confirm(
            db,
            admin_id=admin_id,
            form=form,
            month=month,
            result=result,
            carries=carries,
            request_key=request_key,
            payload=payload,
            draft=draft,
        )
    except DraftError as exc:
        db.rollback()
        return response(str(exc), exc.status)
    except BackupError:
        db.rollback()
        return response(
            "변경 전 검증 백업을 만들 수 없어 확정하지 않았습니다. 백업 상태를 확인하세요.", 409
        )
    except LedgerConflict as exc:
        db.rollback()
        return response(str(exc), 409)
    except ValueError as exc:
        db.rollback()
        return response(str(exc))
    except (IntegrityError, OperationalError):
        db.rollback()
        return response("다른 작업과 충돌했습니다. 다시 검수한 뒤 확정해 주세요.", 409)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        get_logger().error("월간 확정 실패(%s): 변경을 롤백했습니다.", type(exc).__name__)
        return response(
            "확정 처리 중 오류가 발생했습니다. 입력을 보존했습니다. 다시 시도해 주세요.", 500
        )
    return RedirectResponse(result_url, status_code=303)


@router.get("/template.xlsx")
def download_template(month: str, request: Request) -> Response:
    try:
        data = request_template(month)
    except ValueError as exc:
        from fastapi import HTTPException

        raise HTTPException(400, str(exc)) from exc
    return Response(
        data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="pointbook-request-{month}-v{FORM_VERSION}.xlsx"',
            "Cache-Control": "no-store",
        },
    )
