import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from alembic.script import ScriptDirectory
from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from werkzeug.security import check_password_hash

from app import db as db_module
from app.auth import UPLOAD_FORM_PATHS, verify_csrf
from app.config import DEFAULT_ADMIN_PASSWORD, get_settings
from app.db import ensure_default_database, init_db
from app.logging import get_logger, log_security_warnings
from app.models import AdminUser
from app.routers import auth as auth_router
from app.routers import dashboard as dashboard_router
from app.routers import drafts as drafts_router
from app.routers import home as home_router
from app.routers import ledger as ledger_router
from app.routers import monthly as monthly_router
from app.routers import people as people_router
from app.routers import settings as settings_router
from app.routers import teams as teams_router
from app.services.backup import shutdown_retention
from app.services.drafts import clean_expired, cleanup_loop
from app.services.rate_limit import login_limiter
from app.services.vision import shutdown_vision
from app.services.xlsx import shutdown_xlsx

BASE_DIR = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    cleanup_task: asyncio.Task[None] | None = None
    settings = get_settings()
    settings.validate_runtime()
    log_security_warnings(
        [warning for warning in settings.security_warnings() if "ADMIN_PASSWORD" not in warning]
    )
    login_limiter.max_attempts = settings.login_max_attempts
    login_limiter.window_seconds = settings.login_lockout_seconds
    get_logger().info("PointBook 서버 시작")
    ensure_default_database()
    try:
        init_db()
        if settings.app_env == "production" or settings.enforce_secure_defaults:
            with db_module.SessionLocal() as db:
                for user in db.scalars(select(AdminUser)):
                    if check_password_hash(
                        user.password_hash, DEFAULT_ADMIN_PASSWORD
                    ) or check_password_hash(user.password_hash, ""):
                        raise RuntimeError("운영 관리자 DB의 기본 또는 빈 암호를 변경해야 합니다.")
        clean_expired()
        cleanup_task = asyncio.create_task(cleanup_loop())
        yield
    finally:
        try:
            if cleanup_task is not None:
                cleanup_task.cancel()
                with suppress(asyncio.CancelledError):
                    await cleanup_task
        finally:
            try:
                shutdown_vision()
            finally:
                try:
                    shutdown_xlsx()
                finally:
                    await asyncio.to_thread(shutdown_retention)
                    db_module.engine.dispose()


KIB = 1024
MIB = 1024 * 1024
DEFAULT_BODY_LIMIT = 20 * MIB
AUTH_BODY_LIMIT = 64 * KIB
AUTH_FORM_PATHS = ("/login", "/settings")
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    ),
}


class _PayloadTooLarge(Exception):
    pass


def _too_large_response(scope: Scope, limit: int) -> Response:
    """브라우저 폼에는 스크립트 없는 안내 화면, 스크립트 요청에는 JSON 오류를 준다."""
    headers = {"Cache-Control": "no-store", **SECURITY_HEADERS}
    if get_settings().cookie_secure:
        headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    accept = next(
        (value.decode("latin-1") for key, value in scope["headers"] if key == b"accept"), ""
    )
    if scope["path"] in UPLOAD_FORM_PATHS:
        each = get_settings().max_upload_mb
        message = f"요청서 사진과 개인번호 명단 사진은 각각 최대 {each}MB까지 올릴 수 있습니다."
        back = "/monthly"
    elif limit < MIB:
        message = f"요청 본문이 너무 큽니다. (최대 {limit // KIB}KB)"
        back = "/"
    else:
        message = f"요청 본문이 너무 큽니다. (최대 {limit // MIB}MB)"
        back = "/"
    if "text/html" in accept:
        page = (
            '<!doctype html><html lang="ko"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>파일이 너무 큽니다 - PointBook</title></head>"
            '<body style="font-family:sans-serif;padding:24px;line-height:1.7">'
            f"<h1>파일이 너무 큽니다</h1><p>{message}</p>"
            "<p>사진 크기를 줄이거나 한 장씩 다시 선택해 주세요.</p>"
            f'<p><a href="{back}">돌아가기</a></p></body></html>'
        )
        return HTMLResponse(page, status_code=413, headers=headers)
    return JSONResponse({"detail": message, "error": message}, status_code=413, headers=headers)


class RequestSizeLimitMiddleware:
    """스트리밍 바이트 카운터로 요청 본문을 제한한다(메모리 중복 버퍼링 방지, chunked 포함)."""

    def __init__(
        self,
        app: ASGIApp,
        default_limit: int = DEFAULT_BODY_LIMIT,
        path_limits: dict[str, int] | None = None,
    ) -> None:
        self.app = app
        self.default_limit = default_limit
        self.path_limits = path_limits or {}

    async def _stream_bounded(self, scope: Scope, receive: Receive, send: Send, limit: int) -> None:
        size = 0
        exceeded = False
        response_started = False

        async def bounded_receive() -> Message:
            nonlocal size, exceeded
            message = await receive()
            if message["type"] == "http.request":
                size += len(message.get("body", b""))
                if size > limit:
                    exceeded = True
                    raise _PayloadTooLarge
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if exceeded:
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, bounded_receive, tracked_send)
        except* _PayloadTooLarge:
            exceeded = True
        if exceeded and not response_started:
            await _too_large_response(scope, limit)(scope, receive, send)

    async def _buffer_chunked(self, scope: Scope, receive: Receive, send: Send, limit: int) -> None:
        # Content-Length 없는 chunked 요청은 단일 bytearray로 한도만 확인해 CSRF 전 413을 보장한다.
        buffer = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            if len(buffer) + len(body) > limit:
                await _too_large_response(scope, limit)(scope, receive, send)
                return
            buffer.extend(body)
            if not message.get("more_body", False):
                break
        delivered = False

        async def replayed_receive() -> Message:
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(buffer), "more_body": False}

        await self.app(scope, replayed_receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in {"GET", "HEAD", "OPTIONS"}:
            await self.app(scope, receive, send)
            return
        limit = self.path_limits.get(scope["path"], self.default_limit)
        content_length = next(
            (value for key, value in scope["headers"] if key == b"content-length"), None
        )
        if content_length is not None:
            try:
                declared = int(content_length.decode("ascii").strip())
            except ValueError:
                declared = -1
            if declared > limit:
                await _too_large_response(scope, limit)(scope, receive, send)
                return
            if declared >= 0:
                await self._stream_bounded(scope, receive, send, limit)
                return
        await self._buffer_chunked(scope, receive, send, limit)


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="PointBook",
        lifespan=lifespan,
        dependencies=[Depends(verify_csrf)],
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    expected_revision = ScriptDirectory.from_config(db_module._alembic_config()).get_current_head()
    legacy_browser_html = (BASE_DIR / "templates" / "legacy_browser.html").read_text(
        encoding="utf-8"
    )
    response_headers = dict(SECURITY_HEADERS)
    if settings.cookie_secure:
        response_headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    @app.get("/health", include_in_schema=False)
    def health() -> JSONResponse:
        try:
            with db_module.SessionLocal() as db:
                db_module.validate_schema(db.connection(), full=False)
                revision = db.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                admin = db.execute(select(AdminUser.id, AdminUser.auth_version).limit(1)).first()
                if revision != expected_revision or admin is None:
                    return JSONResponse({"status": "unavailable"}, status_code=503)
            return JSONResponse({"status": "ready"})
        except SQLAlchemyError:
            return JSONResponse({"status": "unavailable"}, status_code=503)

    @app.middleware("http")
    async def no_cache(request: Request, call_next: RequestResponseEndpoint) -> Response:
        user_agent = request.headers.get("user-agent", "")
        if ("Trident/" in user_agent or "MSIE " in user_agent) and request.url.path != "/health":
            return HTMLResponse(
                legacy_browser_html,
                status_code=426,
                headers={"Cache-Control": "no-store", **response_headers},
            )
        response: Response = await call_next(request)
        if request.url.path.startswith("/static"):
            if request.query_params.get("v"):
                response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
        else:
            response.headers["Cache-Control"] = "no-store"
        response.headers.update(response_headers)
        return response

    # 월간 업로드는 두 파일을 받으므로 파일별 한도의 두 배와 폼 여유분을 허용한다.
    upload_limit = max(DEFAULT_BODY_LIMIT, (2 * settings.max_upload_mb + 1) * MIB)
    path_limits = {
        **dict.fromkeys(UPLOAD_FORM_PATHS, upload_limit),
        **dict.fromkeys(AUTH_FORM_PATHS, AUTH_BODY_LIMIT),
    }
    app.add_middleware(
        RequestSizeLimitMiddleware,
        path_limits=path_limits,
    )
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie=settings.session_cookie_name,
        max_age=60 * 60 * 24 * 7,
        same_site=settings.cookie_samesite,
        https_only=settings.cookie_secure,
    )
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
    app.include_router(auth_router.router)
    app.include_router(home_router.router)
    app.include_router(people_router.router)
    app.include_router(teams_router.router)
    app.include_router(monthly_router.router)
    app.include_router(dashboard_router.router)
    app.include_router(settings_router.router)
    app.include_router(ledger_router.router)
    app.include_router(drafts_router.router)
    return app


app = create_app()
