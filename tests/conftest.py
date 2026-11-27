"""Shared D6 fixtures. Nothing here is autouse, so other test modules are unaffected.

Every fixture name starts with `d6_` so it cannot shadow a fixture of another module.
The worktree `.env` holds real values and pydantic-settings reads it even after
`monkeypatch.delenv`, so settings are neutralised by setting them to "" (or to a
throwaway value), with `get_settings.cache_clear()` before and after.
"""

import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from app.core.config import get_settings
from app.core.security import create_access_token
from app.db.supabase import reset_supabase_client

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
