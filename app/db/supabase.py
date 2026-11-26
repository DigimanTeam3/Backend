"""Supabase client singleton (server-side, service-role key).

Importing this module opens no connection: the client is built on first use.
Without credentials `get_supabase()` raises `AppError(503, "SUPABASE_NOT_CONFIGURED")`.
"""

import threading
from typing import Annotated

from fastapi import Depends
from supabase import Client, ClientOptions, SupabaseException, create_client

from app.core.config import get_settings
from app.core.exceptions import AppError

# supabase-py waits 120 s for PostgREST by default, longer than a PaaS gateway allows.
POSTGREST_TIMEOUT_SECONDS = 15

_client: Client | None = None
_lock = threading.Lock()


def _not_configured() -> AppError:
    return AppError(
        503,
        "SUPABASE_NOT_CONFIGURED",
        "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are not configured",
    )


def get_supabase() -> Client:
    """Return the shared client, creating it on first use.

    In tests, replace it with `app.dependency_overrides[get_supabase] = lambda: fake`.
    """
    global _client
    if _client is not None:
        return _client
    with _lock:
        if _client is None:
            settings = get_settings()
            if not settings.supabase_url or not settings.supabase_service_role_key:
                raise _not_configured()
            options = ClientOptions(
                auto_refresh_token=False,
                persist_session=False,
                postgrest_client_timeout=POSTGREST_TIMEOUT_SECONDS,
            )
            try:
                _client = create_client(
                    settings.supabase_url, settings.supabase_service_role_key, options
                )
            except SupabaseException:
                # A malformed URL or key. The values are not echoed.
                raise _not_configured() from None
    return _client


def reset_supabase_client() -> None:
    """Drop the cached client so the next `get_supabase()` rebuilds it (for tests)."""
    global _client
    with _lock:
        _client = None


SupabaseDep = Annotated[Client, Depends(get_supabase)]
