"""Auth routes (S01): `/api/auth/line/authorize-url`, `/api/auth/line`, `/api/auth/demo-login`."""

from typing import Annotated

from fastapi import APIRouter, Body, Query, status

from app.db.supabase import SupabaseDep
from app.schemas.auth import (
    AuthorizeUrlResponse,
    DemoLoginRequest,
    LineLoginRequest,
    LoginResponse,
)
from app.services import line_auth

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/line/authorize-url", response_model=AuthorizeUrlResponse)
def line_authorize_url(
    redirect_uri: Annotated[str | None, Query(alias="redirectUri")] = None,
    code_challenge: Annotated[str | None, Query(alias="codeChallenge")] = None,
) -> AuthorizeUrlResponse:
    return line_auth.build_authorize_url(redirect_uri, code_challenge)


@router.post("/line", response_model=LoginResponse)
def line_login(
    supabase: SupabaseDep,
    body: Annotated[LineLoginRequest | None, Body()] = None,
) -> LoginResponse:
    return line_auth.login_with_line(supabase, body)


@router.post("/demo-login", response_model=LoginResponse, status_code=status.HTTP_201_CREATED)
def demo_login(
    supabase: SupabaseDep,
    body: Annotated[DemoLoginRequest | None, Body()] = None,
) -> LoginResponse:
    return line_auth.demo_login(supabase, body)
