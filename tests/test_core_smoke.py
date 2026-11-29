"""D1 core smoke tests: app boot, wire contract basics, JWT, mappings, ETL helpers, router slots.

No network and no database: Supabase is replaced by a small in-memory fake that
enforces the partial unique index `events (source, external_id)`.
"""

import json
import re
import sys
import tomllib
from itertools import count
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from app.api import router as router_module
from app.core import mapping
from app.core.config import get_settings
from app.core.exceptions import AppError, register_exception_handlers
from app.core.security import CurrentUser, create_access_token, decode_access_token
from app.main import create_app
from app.schemas.base import CamelModel, PageResponse
from pipelines import run_seed, seoul_ingest

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "supabase" / "migrations"


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch):
    """Every test starts from defaults plus a throwaway JWT secret."""
    for name in (
        "SUPABASE_URL",
        "SUPABASE_SERVICE_ROLE_KEY",
        "SEOUL_OPEN_API_KEY",
        "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JWT_SECRET_KEY", "test-only-secret-not-real-0123456789abcdef")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


# --------------------------------------------------------------------------
# Health and error envelope
# --------------------------------------------------------------------------


def test_health_ok(client: TestClient) -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_db_without_credentials_is_503_envelope(client: TestClient) -> None:
    response = client.get("/api/health/db")
    assert response.status_code == 503
    assert response.json()["code"] == "SUPABASE_NOT_CONFIGURED"


def test_unknown_route_uses_error_envelope(client: TestClient) -> None:
    response = client.get("/api/does-not-exist")
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "NOT_FOUND"
    assert "detail" not in body or isinstance(body["detail"], dict)
    assert set(body) <= {"code", "message", "field", "detail"}


class _Payload(CamelModel):
    meet_at: str
    seat_count: int


def _contract_app() -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/boom")
    def boom() -> None:
        raise AppError(409, "SEAT_TAKEN", "Seat already taken", field="seat")

    @app.get("/plain")
    def plain() -> None:
        raise AppError(404, "EVENT_NOT_FOUND", "Event not found")

    @app.post("/echo")
    def echo(payload: _Payload) -> _Payload:
        return payload

    @app.get("/me")
    def me(user_id: CurrentUser) -> dict[str, int]:
        return {"userId": user_id}

    @app.get("/crash")
    def crash() -> None:
        raise RuntimeError("secret internals")

    return app


@pytest.fixture
def contract() -> TestClient:
    return TestClient(_contract_app(), raise_server_exceptions=False)


def test_app_error_envelope(contract: TestClient) -> None:
    response = contract.get("/boom")
    assert response.status_code == 409
    assert response.json() == {
        "code": "SEAT_TAKEN",
        "message": "Seat already taken",
        "field": "seat",
    }

    response = contract.get("/plain")
    assert response.json() == {"code": "EVENT_NOT_FOUND", "message": "Event not found"}


def test_request_validation_error_is_400(contract: TestClient) -> None:
    response = contract.post(
        "/echo", json={"meetAt": "2026-11-28T10:00:00+09:00", "seatCount": "x"}
    )
    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert body["field"] == "seatCount"
    assert isinstance(body["message"], str) and body["message"]
    # The rejected input is not echoed back.
    assert all("input" not in error for error in body["detail"]["errors"])


def test_unexpected_error_hides_internals(contract: TestClient) -> None:
    response = contract.get("/crash")
    assert response.status_code == 500
    assert response.json() == {"code": "INTERNAL_ERROR", "message": "Internal server error"}


# --------------------------------------------------------------------------
# CamelModel
# --------------------------------------------------------------------------


def test_camel_model_serializes_camel_case_and_accepts_both(contract: TestClient) -> None:
    by_alias = _Payload.model_validate({"meetAt": "a", "seatCount": 2})
    by_name = _Payload.model_validate({"meet_at": "a", "seat_count": 2})
    assert by_alias == by_name
    assert by_alias.model_dump(by_alias=True) == {"meetAt": "a", "seatCount": 2}

    response = contract.post("/echo", json={"meet_at": "a", "seat_count": 2})
    assert response.status_code == 200
    assert response.json() == {"meetAt": "a", "seatCount": 2}


def test_page_response_shape() -> None:
    page = PageResponse[_Payload](
        items=[_Payload(meet_at="a", seat_count=1)], page=1, size=20, total=1
    )
    assert page.model_dump(by_alias=True) == {
        "items": [{"meetAt": "a", "seatCount": 1}],
        "page": 1,
        "size": 20,
        "total": 1,
    }


# --------------------------------------------------------------------------
# JWT
# --------------------------------------------------------------------------


def test_jwt_round_trip_and_kst_expiry() -> None:
    token, expires_at = create_access_token(42)
    assert decode_access_token(token) == 42
    assert expires_at.endswith("+09:00")


def test_jwt_rejects_tampered_token() -> None:
    token, _ = create_access_token(7)
    with pytest.raises(AppError) as info:
        decode_access_token(token[:-2] + ("AA" if not token.endswith("AA") else "BB"))
    assert info.value.status_code == 401
    assert info.value.code == "UNAUTHORIZED"


def test_current_user_dependency(contract: TestClient) -> None:
    missing = contract.get("/me")
    assert missing.status_code == 401
    assert missing.json()["code"] == "UNAUTHORIZED"

    bad = contract.get("/me", headers={"Authorization": "Bearer not-a-jwt"})
    assert bad.status_code == 401
    assert bad.json()["code"] == "UNAUTHORIZED"

    token, _ = create_access_token(5)
    ok = contract.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert ok.status_code == 200
    assert ok.json() == {"userId": 5}


def test_jwt_without_secret_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_SECRET_KEY", "")
    get_settings.cache_clear()
    with pytest.raises(AppError) as info:
        create_access_token(1)
    assert info.value.status_code == 503


# --------------------------------------------------------------------------
# Mappings: 25 gu -> 4 areas, 8 legacy categories / Seoul codenames -> 3 categories
# --------------------------------------------------------------------------


def test_all_25_gu_map_to_the_4_areas() -> None:
    assert len(mapping.SEOUL_GU_TO_AREA) == 25
    assert set(mapping.SEOUL_GU_TO_AREA.values()) == set(mapping.VALID_AREAS)
    assert mapping.VALID_AREAS == (
        "jongno-jung",
        "mapo-seodaemun",
        "yongsan-yeouido",
        "gangnam-songpa",
    )


@pytest.mark.parametrize(
    ("gu", "area"),
    [
        ("종로구", "jongno-jung"),
        ("서대문구", "mapo-seodaemun"),
        ("마포", "mapo-seodaemun"),
        ("영등포구", "yongsan-yeouido"),
        ("송파구", "gangnam-songpa"),
        ("", "jongno-jung"),
        (None, "jongno-jung"),
        ("부산진구", "jongno-jung"),
    ],
)
def test_map_seoul_area(gu: str | None, area: str) -> None:
    assert mapping.map_seoul_area(gu) == area


def test_legacy_8_categories_map_to_3() -> None:
    assert len(mapping.LEGACY_CATEGORY_TO_CATEGORY) == 8
    assert set(mapping.LEGACY_CATEGORY_TO_CATEGORY.values()) == set(mapping.VALID_CATEGORIES)
    assert mapping.VALID_CATEGORIES == ("festival", "exhibition", "performance")


@pytest.mark.parametrize(
    ("raw", "category"),
    [
        ("전시/미술", "exhibition"),
        ("콘서트", "performance"),
        ("뮤지컬/오페라", "performance"),
        ("축제-문화/예술", "festival"),
        ("교육/체험", "festival"),
        ("sports", "festival"),
        ("EXHIBITION", "exhibition"),
        ("모르는값", "festival"),
        (None, "festival"),
    ],
)
def test_map_seoul_category(raw: str | None, category: str) -> None:
    assert mapping.map_seoul_category(raw) == category


# --------------------------------------------------------------------------
# Seoul ETL helpers (INV-5)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lat", "lot", "expected"),
    [
        (37.56, 126.97, (37.56, 126.97)),
        ("37.5582", "126.9370", (37.5582, 126.937)),
        (126.97, 37.56, (37.56, 126.97)),  # columns swapped in the feed
        (0, 0, (None, None)),
        (35.1, 129.0, (None, None)),  # Busan
        ("", "126.97", (None, None)),
        ("nan", "126.97", (None, None)),
        (None, None, (None, None)),
    ],
)
def test_parse_coords(lat: Any, lot: Any, expected: tuple[float | None, float | None]) -> None:
    assert seoul_ingest._parse_coords({"LAT": lat, "LOT": lot}) == expected


def test_external_id_is_stable_sha1() -> None:
    row = {"TITLE": "공연", "STRTDATE": "2026-11-28 00:00:00.0", "PLACE": "세종문화회관"}
    first = seoul_ingest._external_id(row)
    assert first == seoul_ingest._external_id(dict(row))
    assert re.fullmatch(r"seoul-[0-9a-f]{20}", first)
    assert first != seoul_ingest._external_id({**row, "PLACE": "다른곳"})


def _seoul_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "TITLE": "서울 겨울 축제",
        "CODENAME": "축제-문화/예술",
        "GUNAME": "중구",
        "PLACE": "서울광장",
        "STRTDATE": "2026-11-20 00:00:00.0",
        "END_DATE": "2026-12-31 00:00:00.0",
        "LAT": "126.9779",  # swapped on purpose
        "LOT": "37.5663",
        "IS_FREE": "무료",
        "USE_FEE": "",
    }
    row.update(overrides)
    return row


def test_parse_row_maps_enums_coords_and_kst() -> None:
    event = seoul_ingest.parse_row(_seoul_row())
    assert event is not None
    assert event["category"] == "festival"
    assert event["area"] == "jongno-jung"
    assert (event["lat"], event["lng"]) == (37.5663, 126.9779)
    assert event["start_date"].endswith("+09:00")
    assert event["end_date"].startswith("2026-12-31T23:59:59")
    assert event["is_free"] is True and event["fee"] is None
    assert seoul_ingest.parse_row(_seoul_row(TITLE="")) is None


# --------------------------------------------------------------------------
# Idempotent writes against an in-memory Supabase (partial unique index, no ON CONFLICT)
# --------------------------------------------------------------------------


class _Result:
    def __init__(self, data: list[dict[str, Any]]) -> None:
        self.data = data


class _Query:
    def __init__(self, db: "_FakeSupabase", table: str) -> None:
        self.db, self.table_name = db, table
        self.op: str | None = None
        self.payload: Any = None
        self.on_conflict: str | None = None
        self.filters: list[tuple[str, str, Any]] = []
        self.limit_n: int | None = None

    def select(self, *_: Any) -> "_Query":
        self.op = "select"
        return self

    def insert(self, rows: Any, **_: Any) -> "_Query":
        self.op, self.payload = "insert", rows
        return self

    def upsert(self, rows: Any, on_conflict: str = "", **_: Any) -> "_Query":
        if on_conflict != "id":
            raise AssertionError("42P10: no unique constraint matching the ON CONFLICT target")
        self.op, self.payload, self.on_conflict = "upsert", rows, on_conflict
        return self

    def update(self, patch: dict[str, Any], **_: Any) -> "_Query":
        self.op, self.payload = "update", patch
        return self

    def eq(self, column: str, value: Any) -> "_Query":
        self.filters.append(("eq", column, value))
        return self

    def in_(self, column: str, values: list[Any]) -> "_Query":
        self.filters.append(("in", column, list(values)))
        return self

    def limit(self, n: int) -> "_Query":
        self.limit_n = n
        return self

    def _match(self, row: dict[str, Any]) -> bool:
        for kind, column, value in self.filters:
            if kind == "eq" and row.get(column) != value:
                return False
            if kind == "in" and row.get(column) not in value:
                return False
        return True

    def execute(self) -> _Result:
        rows = self.db.tables.setdefault(self.table_name, [])
        if self.op == "select":
            found = [dict(row) for row in rows if self._match(row)]
            return _Result(found[: self.limit_n] if self.limit_n else found)
        if self.op == "update":
            for row in rows:
                if self._match(row):
                    row.update(self.payload)
            return _Result([])
        payload = self.payload if isinstance(self.payload, list) else [self.payload]
        written = []
        for item in payload:
            if self.op == "upsert":
                target = next(row for row in rows if row["id"] == item["id"])
                target.update(item)
                written.append(target)
                continue
            self.db.check_unique(self.table_name, item)
            row = {**item, "id": next(self.db.ids)}
            rows.append(row)
            written.append(row)
        return _Result([dict(row) for row in written])


class _FakeSupabase:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.ids = count(1)

    def table(self, name: str) -> _Query:
        return _Query(self, name)

    def check_unique(self, table: str, item: dict[str, Any]) -> None:
        if table != "events" or item.get("external_id") is None:
            return
        for row in self.tables.get(table, []):
            if (row["source"], row["external_id"]) == (item["source"], item["external_id"]):
                raise AssertionError("23505: duplicate key uq_events_source_external")


def test_upsert_events_twice_creates_no_duplicates() -> None:
    db = _FakeSupabase()
    events, _ = seoul_ingest.transform_rows(
        [_seoul_row(), _seoul_row(), _seoul_row(TITLE="두번째 행사")], include_ended=True
    )
    first = seoul_ingest.upsert_events(db, events)
    second = seoul_ingest.upsert_events(db, events)
    assert first == {"inserted": 2, "updated": 0, "duplicates": 1}
    assert second == {"inserted": 0, "updated": 2, "duplicates": 1}
    assert len(db.tables["events"]) == 2


def test_seed_demo_twice_is_idempotent() -> None:
    db = _FakeSupabase()
    first = run_seed.seed_demo(db)
    second = run_seed.seed_demo(db)
    assert first == {
        "event_inserted": 1,
        "event_updated": 0,
        "missions_inserted": 2,
        "missions_existing": 0,
    }
    assert second == {
        "event_inserted": 0,
        "event_updated": 1,
        "missions_inserted": 0,
        "missions_existing": 2,
    }

    (event,) = db.tables["events"]
    assert event["external_id"] == "demo-korec-shinchon-2026"
    assert (event["lat"], event["lng"]) == (37.558514, 126.939060)
    assert event["verification_radius"] == 500
    assert event["start_date"].startswith("2026-11-26") and event["end_date"].startswith(
        "2026-12-05"
    )
    missions = db.tables["missions"]
    assert len(missions) == 2
    assert {m["verification_method"] for m in missions} == {"photo", "text"}
    assert all(m["required"] and m["event_id"] == event["id"] for m in missions)


# Every step of run_seed after the demo seed (all but the curated file can reach the network).
RUN_SEED_OFFLINE_FLAGS = [
    "--skip-seoul",
    "--skip-reservation",
    "--skip-popup",
    "--skip-tour",
    "--skip-curated",
    "--skip-translate",
    "--skip-notify",
]


def test_run_seed_without_supabase_exits_not_configured(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_seed.main(RUN_SEED_OFFLINE_FLAGS) == run_seed.EXIT_NOT_CONFIGURED
    assert "SUPABASE" in capsys.readouterr().err
    # Without the skip flags it stops at the same point, before any fetch.
    assert run_seed.main([]) == run_seed.EXIT_NOT_CONFIGURED


def test_run_seed_skip_flags_cover_every_network_step() -> None:
    help_text = run_seed._build_parser().format_help()
    skip_flags = set(re.findall(r"--skip-[a-z-]+", help_text))
    assert skip_flags == set(RUN_SEED_OFFLINE_FLAGS)


# --------------------------------------------------------------------------
# Test isolation: no `.env`, no real Supabase client, no real network
# --------------------------------------------------------------------------


def test_settings_never_read_the_checkout_env_file() -> None:
    from app.core.config import Settings

    assert Settings.model_config["env_file"] is None
    settings = get_settings()
    assert settings.supabase_url == settings.supabase_service_role_key == ""
    assert settings.seoul_open_api_key == settings.openai_api_key == ""
    assert settings.line_channel_secret == ""


def test_guard_refuses_a_real_supabase_client(
    monkeypatch: pytest.MonkeyPatch, network_guard
) -> None:
    from app.db.supabase import get_supabase, reset_supabase_client

    monkeypatch.setenv("SUPABASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "test-only-not-a-key")
    get_settings.cache_clear()
    reset_supabase_client()
    with pytest.raises(RuntimeError, match="real Supabase client"):
        get_supabase()
    assert network_guard.attempts == ["supabase.create_client"]
    network_guard.attempts.clear()


def test_guard_refuses_real_http_and_sockets(network_guard) -> None:
    import socket

    import httpx

    with httpx.Client() as http, pytest.raises(httpx.ConnectError):
        http.get("http://guard.invalid/")
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", 9), timeout=1)
    assert network_guard.attempts[0] == "httpx GET http://guard.invalid"
    assert network_guard.attempts[1].startswith("socket connect")
    network_guard.attempts.clear()


def test_translate_is_noop_without_openai_key() -> None:
    db = _FakeSupabase()
    assert seoul_ingest.translate_missing_ja(db, api_key="") == {
        "selected": 0,
        "translated": 0,
        "failed": 0,
    }


# --------------------------------------------------------------------------
# Router auto-mount slots
# --------------------------------------------------------------------------


def test_optional_route_slots_cover_all_domains() -> None:
    assert set(router_module.OPTIONAL_ROUTE_MODULES) == {
        "auth",
        "events",
        "favorites",
        "companions",
        "companion_comments",
        "companion_chat",
        "participations",
        "missions",
        "uploads",
        "rewards",
        "concierge",
    }
    assert set(router_module.MOUNTED_OPTIONAL_ROUTES) <= set(router_module.OPTIONAL_ROUTE_MODULES)


@pytest.fixture
def fake_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    package = tmp_path / "d1_fake_routes"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "present.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('/present')\n"
        "def present():\n"
        "    return {'ok': True}\n"
    )
    (package / "norouter.py").write_text("x = 1\n")
    (package / "brokendep.py").write_text("import d1_module_that_does_not_exist\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield "d1_fake_routes"
    for name in [key for key in sys.modules if key.startswith("d1_fake_routes")]:
        del sys.modules[name]


def test_mount_skips_absent_and_mounts_present(fake_routes: str) -> None:
    router = APIRouter()
    mounted = router_module.mount_optional_routers(router, fake_routes, ("absent", "present"))
    assert mounted == ["present"]
    app = FastAPI()
    app.include_router(router, prefix="/api")
    assert TestClient(app).get("/api/present").json() == {"ok": True}


def test_mount_fails_loudly_for_broken_modules(fake_routes: str) -> None:
    with pytest.raises(RuntimeError, match="router"):
        router_module.mount_optional_routers(APIRouter(), fake_routes, ("norouter",))
    with pytest.raises(ModuleNotFoundError):
        router_module.mount_optional_routers(APIRouter(), fake_routes, ("brokendep",))


# --------------------------------------------------------------------------
# Repository hygiene (INV-1)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["0001_initial_schema.sql", "0002_rpc_functions.sql", "0003_seed_korec_demo.sql"]
)
def test_migration_files_exist(name: str) -> None:
    path = MIGRATIONS / name
    assert path.is_file() and path.stat().st_size > 0


def test_rpc_functions_and_demo_seed_present() -> None:
    rpc = (MIGRATIONS / "0002_rpc_functions.sql").read_text(encoding="utf-8")
    for fn in (
        "verify_participation_and_grant_badge",
        "submit_mission_and_unlock_reward",
        "accept_companion_request",
    ):
        assert fn in rpc
    seed = (MIGRATIONS / "0003_seed_korec_demo.sql").read_text(encoding="utf-8")
    assert "demo-korec-shinchon-2026" in seed and "37.558514" in seed and "126.939060" in seed


def test_no_forbidden_stack_in_dependencies() -> None:
    raw = (ROOT / "pyproject.toml").read_text(encoding="utf-8").lower()
    assert "alembic" not in raw and "sqlalchemy" not in raw
    deps = tomllib.loads(raw)["project"]["dependencies"]
    assert any(dep.startswith("supabase") for dep in deps)
    assert any(dep.startswith("fastapi") for dep in deps)


# --------------------------------------------------------------------------
# Container start command: uvicorn trusts the hosting proxy (per-client rate limits)
# --------------------------------------------------------------------------


def _container_command() -> str:
    """The `sh -c` script of the Dockerfile's exec-form CMD."""
    dockerfile = (ROOT / "Dockerfile").read_text("utf-8")
    lines = [line for line in dockerfile.splitlines() if line.startswith("CMD ")]
    assert len(lines) == 1, "expected exactly one CMD line"
    argv = json.loads(lines[0][len("CMD ") :])
    assert argv[:2] == ["sh", "-c"] and len(argv) == 3, argv
    return argv[2]


def test_container_starts_uvicorn_trusting_the_platform_proxy() -> None:
    script = _container_command()
    assert script.startswith("exec uvicorn app.main:app ")
    # Without these, every user behind the platform proxy shares one rate-limit bucket.
    assert " --proxy-headers" in script
    # From the variable, `*` by default, quoted so that `sh` cannot glob it.
    assert ' --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-*}"' in script


def test_container_uvicorn_flags_are_understood_by_the_installed_uvicorn() -> None:
    from uvicorn.main import main as uvicorn_cli

    script = _container_command().replace("${PORT:-8000}", "8000")
    script = script.replace('"${FORWARDED_ALLOW_IPS:-*}"', "*")
    args = script.split()[2:]  # drop `exec uvicorn`
    context = uvicorn_cli.make_context("uvicorn", args)
    assert context.params["app"] == "app.main:app"
    assert context.params["proxy_headers"] is True
    assert context.params["forwarded_allow_ips"] == "*"


# --------------------------------------------------------------------------
# CORS exposes Retry-After (frontend compatibility, M1)
# --------------------------------------------------------------------------

_VERCEL_ORIGIN = "https://digiman-frontend.vercel.app"


@pytest.fixture
def default_cors_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The app with the default CORS settings (`cors_origin_regex` https://.*\\.vercel\\.app)."""
    for name in ("CORS_ORIGINS", "CORS_ORIGIN_REGEX", "API_PREFIX"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    assert re.fullmatch(get_settings().cors_origin_regex, _VERCEL_ORIGIN)
    return TestClient(create_app())


def _exposed(response: Any) -> set[str]:
    raw = response.headers.get("access-control-expose-headers", "")
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def test_cors_exposes_retry_after_to_an_allowed_origin(default_cors_client: TestClient) -> None:
    ok = default_cors_client.get("/api/health", headers={"Origin": _VERCEL_ORIGIN})
    assert ok.status_code == 200
    assert ok.headers["access-control-allow-origin"] == _VERCEL_ORIGIN
    assert ok.headers.get("access-control-allow-credentials") == "true"
    assert "retry-after" in _exposed(ok)
    # Error responses (where Retry-After is sent) carry it as well.
    missing = default_cors_client.get("/api/no-such-route", headers={"Origin": _VERCEL_ORIGIN})
    assert missing.status_code == 404
    assert missing.headers["access-control-allow-origin"] == _VERCEL_ORIGIN
    assert "retry-after" in _exposed(missing)


def test_cors_still_rejects_an_origin_it_does_not_allow(default_cors_client: TestClient) -> None:
    response = default_cors_client.get(
        "/api/health", headers={"Origin": "https://evil.example.com"}
    )
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
    preflight = default_cors_client.options(
        "/api/health",
        headers={"Origin": _VERCEL_ORIGIN, "Access-Control-Request-Method": "GET"},
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == _VERCEL_ORIGIN
