from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from werkzeug.security import check_password_hash, generate_password_hash

from app.auth import current_user, logout_user, require_login
from app.config import DEFAULT_ADMIN_PASSWORD
from app.db import get_db
from app.logging import get_logger
from app.models import AdminUser
from app.services.operations import operation_status
from app.services.rate_limit import login_limiter
from app.template_utils import render

router = APIRouter(prefix="/settings", dependencies=[Depends(require_login)], tags=["settings"])
MAX_PASSWORD_LENGTH = 256


@router.get("")
def settings_page(request: Request, db: Session = Depends(get_db)) -> Response:
    return render(request, "settings.html", {"operations": operation_status(db)})


def _error(request: Request, db: Session, error: str, status: int) -> Response:
    """오류 화면에서도 운영 상태 카드를 그대로 보인다."""
    return render(
        request, "settings.html", {"error": error, "operations": operation_status(db)}, status
    )


@router.post("")
def change_password(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    username = current_user(request)
    if username is None:
        return RedirectResponse("/login", status_code=303)
    ip = request.client.host if request.client is not None else "unknown"
    key = f"settings:{username}"
    remaining = login_limiter.locked_for(key, ip)
    if remaining > 0:
        return _error(
            request,
            db,
            f"비밀번호 확인 시도가 너무 많습니다. {remaining}초 후 다시 시도해 주세요.",
            429,
        )
    user = db.scalar(select(AdminUser).where(AdminUser.username == username))
    if (
        user is None
        or len(current_password) > MAX_PASSWORD_LENGTH
        or not check_password_hash(user.password_hash, current_password)
    ):
        login_limiter.record_failure(key, ip)
        return _error(request, db, "현재 비밀번호가 올바르지 않습니다.", 400)
    login_limiter.reset(key, ip)
    if (
        len(new_password) < 8
        or len(new_password) > MAX_PASSWORD_LENGTH
        or not new_password.strip()
        or new_password == DEFAULT_ADMIN_PASSWORD
    ):
        return _error(
            request,
            db,
            "새 비밀번호는 8~256자의 공백이 아닌 문자이며 기본 암호와 달라야 합니다.",
            400,
        )
    if new_password != confirm_password:
        return _error(request, db, "새 비밀번호 확인이 일치하지 않습니다.", 400)
    changed_id = db.scalar(
        update(AdminUser)
        .where(AdminUser.id == user.id, AdminUser.auth_version == user.auth_version)
        .values(
            password_hash=generate_password_hash(new_password),
            auth_version=AdminUser.auth_version + 1,
        )
        .returning(AdminUser.id)
    )
    if changed_id is None:
        db.rollback()
        return _error(request, db, "인증 상태가 변경되었습니다. 다시 로그인하세요.", 409)
    db.commit()
    logout_user(request)
    get_logger().info("관리자 비밀번호 변경: %s", username)
    return render(
        request, "settings.html", {"message": "비밀번호가 변경되었습니다. 다시 로그인하세요."}
    )
