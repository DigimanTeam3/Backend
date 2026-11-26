"""테스트는 인메모리 SQLite로 돌린다 (PostgreSQL 없이 실행 가능).

모델은 PostgreSQL 전용 타입을 쓰지 않으므로 동작이 같다. 실제 PostgreSQL 확인은 /api/health/db와 alembic으로.
"""

import os
import tempfile
from collections.abc import Generator
from datetime import datetime, timedelta

# app import 전에 테스트용 설정을 넣는다
_MEDIA = tempfile.mkdtemp(prefix="team3-media-")
os.environ.update(
    {
        "DATABASE_URL": "sqlite://",
        "PUBLIC_BASE_URL": "http://testserver",
        "MEDIA_ROOT": _MEDIA,
        "JWT_SECRET_KEY": "test-secret-key-at-least-32-bytes-long!!",
        "LINE_CHANNEL_ID": "1234567890",
        "LINE_CHANNEL_SECRET": "test-secret",
        "LINE_REDIRECT_URIS": "http://testserver/dev",
        "DEMO_LOGIN_ENABLED": "true",
        "DEV_PAGE_ENABLED": "true",
    }
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.core.enums import EventCategory, MissionVerificationMethod, SeoulRegion  # noqa: E402
from app.core.time import utcnow  # noqa: E402
from app.db.session import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base, Event, Mission  # noqa: E402

PREFIX = "/api"

# 경복궁 근처 좌표
VENUE = (37.5796, 126.9770)


@pytest.fixture()
def db() -> Generator[Session, None, None]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = TestingSession()

    def _override() -> Generator[Session, None, None]:
        yield session

    app.dependency_overrides[get_db] = _override
    try:
        yield session
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


@pytest.fixture()
def client(db: Session) -> TestClient:
    return TestClient(app)


def make_event(db: Session, **overrides) -> Event:
    now = utcnow()
    data = {
        "name": "테스트 축제",
        "category": EventCategory.festival,
        "start_datetime": now - timedelta(days=1),
        "end_datetime": now + timedelta(days=5),
        "venue_name": "경복궁",
        "address": "서울 종로구 사직로 161",
        "region": SeoulRegion.jongno,
        "latitude": VENUE[0],
        "longitude": VENUE[1],
        "verification_radius": 300,
        "is_free": True,
    }
    data.update(overrides)
    event = Event(**data)
    db.add(event)
    db.commit()
    return event


def make_mission(db: Session, event: Event, method=MissionVerificationMethod.text, required=True, **kw) -> Mission:
    mission = Mission(event_id=event.id, title=kw.pop("title", "미션"), verification_method=method, required=required, **kw)
    db.add(mission)
    db.commit()
    return mission


def login(client: TestClient) -> dict[str, str]:
    res = client.post(f"{PREFIX}/auth/demo-login", json={"language": "ja"})
    assert res.status_code == 201, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def days(n: int) -> datetime:
    return utcnow() + timedelta(days=n)


# 1x1 PNG
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)
