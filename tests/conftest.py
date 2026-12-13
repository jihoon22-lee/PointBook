import re
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from werkzeug.security import generate_password_hash

from app import db as db_module
from app.config import Settings, get_settings
from app.main import app
from app.models import AdminUser
from app.services.rate_limit import login_limiter


@pytest.fixture(scope="session")
def _migrated_template_db(tmp_path_factory) -> Path:
    """Alembic 5단계와 초기 관리자 생성을 세션당 1회만 수행하고 테스트마다 파일 복사한다."""
    template_path = tmp_path_factory.mktemp("pointbook-template") / "template.db"
    db_module.configure_database(f"sqlite:///{template_path}")
    db_module.run_migrations()
    settings = Settings(_env_file=None)
    with Session(db_module.engine) as db:
        db.add(
            AdminUser(
                username=settings.admin_username,
                password_hash=generate_password_hash(
                    settings.admin_password, method="pbkdf2:sha256:1000"
                ),
            )
        )
        db.commit()
    db_module.engine.dispose()
    return template_path


@pytest.fixture(autouse=True)
def _isolate_dotenv(monkeypatch):
    # 로컬 체크아웃에 운영 .env가 있어도 Settings() 직접 호출이 외부 키를 읽지 않게 격리한다.
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for key in ("OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    login_limiter.clear_all()
    yield
    login_limiter.clear_all()


@pytest.fixture()
def client(tmp_path, _migrated_template_db):
    db_path = tmp_path / "test.db"
    shutil.copyfile(_migrated_template_db, db_path)
    db_module.configure_database(f"sqlite:///{db_path}")
    with TestClient(app) as c:
        # Existing business tests submit valid browser requests. Security tests can
        # use raw_request explicitly to exercise absent/invalid tokens.
        c.raw_request = c.request

        def csrf_request(method, url, **kwargs):
            if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
                page = c.raw_request("GET", "/login")
                match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
                headers = dict(kwargs.pop("headers", {}) or {})
                if match:
                    headers.setdefault("X-CSRF-Token", match.group(1))
                kwargs["headers"] = headers
            return c.raw_request(method, url, **kwargs)

        c.request = csrf_request
        yield c
    db_module.engine.dispose()


@pytest.fixture()
def auth_client(client):
    settings = get_settings()
    client.post(
        "/login",
        data={"username": settings.admin_username, "password": settings.admin_password},
    )
    return client


@pytest.fixture()
def db():
    with Session(db_module.engine) as session:
        yield session
