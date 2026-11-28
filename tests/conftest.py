"""Shared fixtures.

Two autouse guards apply to every test, so no test can reach a real service:

* `_isolate_settings`: `Settings` never reads a `.env` file, and every setting's
  environment variable (plus any `GOOGLE_*`) is removed, so each test starts from
  the blank defaults whatever the checkout's `.env` or the shell holds. A test that
  needs a value sets it with `monkeypatch.setenv` and `get_settings.cache_clear()`.
* `network_guard`: building a real Supabase client, sending a request through a
  real httpx transport, or connecting an internet socket is refused and recorded,
  and the test fails at teardown even when the code under test caught the error.
  Tests that fake a transport (`httpx.MockTransport`, their own monkeypatch) are
  unaffected.

The D6 fixtures below start with `d6_` so they cannot shadow a fixture of another module.
"""

import os
import shutil
import socket
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.config import Settings, get_settings
from app.core.security import create_access_token
from app.db import supabase as supabase_module
from app.db.supabase import reset_supabase_client

# Environment variables that could point a test at a real service or credential.
_SETTING_ENV_NAMES = tuple(name.upper() for name in Settings.model_fields)
_EXTRA_ENV_PREFIXES = ("GOOGLE_",)


def _clear_setting_env(mp: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        upper = name.upper()
        if upper in _SETTING_ENV_NAMES or upper.startswith(_EXTRA_ENV_PREFIXES):
            mp.delenv(name, raising=False)


@pytest.fixture(scope="session", autouse=True)
def _no_dotenv() -> Iterator[None]:
    """No `.env` file is read for the whole session (session fixtures included)."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(Settings.model_config, "env_file", None)
        _clear_setting_env(mp)
        get_settings.cache_clear()
        reset_supabase_client()
        yield
    get_settings.cache_clear()
    reset_supabase_client()


@pytest.fixture(autouse=True)
def _isolate_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    _clear_setting_env(monkeypatch)
    get_settings.cache_clear()
    reset_supabase_client()
    yield
    get_settings.cache_clear()
    reset_supabase_client()


class NetworkGuard:
    """What a test tried to reach. `attempts` is checked at teardown."""

    def __init__(self) -> None:
        self.attempts: list[str] = []

    def refuse(self, what: str) -> None:
        self.attempts.append(what)


@pytest.fixture(autouse=True)
def network_guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[NetworkGuard]:
    guard = NetworkGuard()

    def no_client(*_args: Any, **_kwargs: Any) -> Any:
        guard.refuse("supabase.create_client")
        raise RuntimeError("a test tried to build a real Supabase client")

    def no_send(_transport: Any, request: httpx.Request) -> httpx.Response:
        guard.refuse(f"httpx {request.method} {request.url.scheme}://{request.url.host}")
        raise httpx.ConnectError("real network access is blocked in tests", request=request)

    async def no_async_send(_transport: Any, request: httpx.Request) -> httpx.Response:
        guard.refuse(f"httpx {request.method} {request.url.scheme}://{request.url.host}")
        raise httpx.ConnectError("real network access is blocked in tests", request=request)

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def is_internet(sock: socket.socket) -> bool:
        return sock.family in (socket.AF_INET, socket.AF_INET6)

    def no_connect(sock: socket.socket, address: Any) -> Any:
        if is_internet(sock):
            guard.refuse(f"socket connect {address!r}")
            raise OSError("real network access is blocked in tests")
        return original_connect(sock, address)

    def no_connect_ex(sock: socket.socket, address: Any) -> Any:
        if is_internet(sock):
            guard.refuse(f"socket connect_ex {address!r}")
            raise OSError("real network access is blocked in tests")
        return original_connect_ex(sock, address)

    monkeypatch.setattr(supabase_module, "create_client", no_client)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_send)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_async_send)
    monkeypatch.setattr(socket.socket, "connect", no_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", no_connect_ex)
    yield guard
    if guard.attempts:
        pytest.fail(f"the test tried to reach a real service: {guard.attempts}", pytrace=False)


D6_REPO_ROOT = Path(__file__).resolve().parents[1]

# Throwaway, test-only values. None of them is a credential.
D6_JWT_SECRET = "d6-test-only-jwt-secret-not-a-real-key-0123456789"
D6_REDIRECT_URI = "http://localhost:5173/login"

# Settings that would reach a real service or depend on the developer's `.env`.
D6_HERMETIC_ENV: dict[str, str] = {
    "ENV": "local",
    "API_PREFIX": "/api",
    "CORS_ORIGINS": "http://localhost:5173",
    "SUPABASE_URL": "",
    "SUPABASE_SERVICE_ROLE_KEY": "",
    "SUPABASE_ANON_KEY": "",
    "SUPABASE_STORAGE_BUCKET": "digiman-media",
    "OPENAI_API_KEY": "",
    "SEOUL_OPEN_API_KEY": "",
    "LINE_CHANNEL_ID": "",
    "LINE_CHANNEL_SECRET": "",
    "LINE_REDIRECT_URIS": D6_REDIRECT_URI,
    "JWT_SECRET_KEY": D6_JWT_SECRET,
    "ACCESS_TOKEN_EXPIRE_MINUTES": "1440",
    "DEMO_LOGIN_ENABLED": "true",
}


def _apply_env(mp: pytest.MonkeyPatch, values: dict[str, str]) -> None:
    for name, value in values.items():
        mp.setenv(name, value)
    get_settings.cache_clear()
    reset_supabase_client()


@pytest.fixture
def d6_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str, str], None]]:
    """Hermetic settings for one test. Yields `set_env(name, value)` for extra overrides."""

    def set_env(name: str, value: str) -> None:
        _apply_env(monkeypatch, {name: value})

    _apply_env(monkeypatch, D6_HERMETIC_ENV)
    yield set_env
    get_settings.cache_clear()
    reset_supabase_client()


@pytest.fixture(scope="session")
def d6_repo_root() -> Path:
    return D6_REPO_ROOT


@pytest.fixture(scope="session")
def d6_openapi() -> dict[str, Any]:
    """OpenAPI document of the integrated app, built under the hermetic settings."""
    from app.main import create_app

    with pytest.MonkeyPatch.context() as mp:
        _apply_env(mp, D6_HERMETIC_ENV)
        try:
            return create_app().openapi()
        finally:
            get_settings.cache_clear()


@pytest.fixture
def d6_bearer(d6_env: Callable[[str, str], None]) -> Callable[[int], dict[str, str]]:
    """`d6_bearer(user_id)` -> an `Authorization` header signed with the throwaway secret."""

    def mint(user_id: int = 1) -> dict[str, str]:
        token, _expires_at = create_access_token(user_id)
        return {"Authorization": f"Bearer {token}"}

    return mint


def _git_lines(*args: str) -> list[str]:
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    result = subprocess.run(
        ["git", "-C", str(D6_REPO_ROOT), *args],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip("not a git checkout")
    return [line for line in result.stdout.decode("utf-8").split("\0") if line]


@pytest.fixture(scope="session")
def d6_tracked_files() -> list[str]:
    """`git ls-files`: paths in the index (what a push would upload)."""
    return _git_lines("ls-files", "-z")


@pytest.fixture(scope="session")
def d6_candidate_files() -> list[str]:
    """Tracked files plus untracked files that `git add .` would pick up."""
    return _git_lines("ls-files", "-z", "--cached", "--others", "--exclude-standard")
