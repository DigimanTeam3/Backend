from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.router import api_router
from app.core.config import settings
from app.core.exceptions import register_exception_handlers
from app.schemas.common import ErrorResponse

APP_DIR = Path(__file__).parent


@asynccontextmanager
async def lifespan(_: FastAPI):
    Path(settings.MEDIA_ROOT).mkdir(parents=True, exist_ok=True)
    yield


def create_app() -> FastAPI:
    Path(settings.MEDIA_ROOT).mkdir(parents=True, exist_ok=True)  # StaticFiles는 생성 시점에 폴더가 있어야 함

    app = FastAPI(
        title=settings.APP_NAME,
        debug=settings.DEBUG,
        openapi_url=f"{settings.API_PREFIX}/openapi.json",
        docs_url=f"{settings.API_PREFIX}/docs",
        redoc_url=None,
        lifespan=lifespan,
        # 프론트 타입 생성 시 에러 형식도 같이 생성되도록 공통 에러 응답을 문서에 등록
        responses={401: {"model": ErrorResponse}, 422: {"model": ErrorResponse}, 500: {"model": ErrorResponse}},
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_origin_regex=settings.CORS_ORIGIN_REGEX,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    register_exception_handlers(app)
    app.include_router(api_router, prefix=settings.API_PREFIX)

    # 업로드 이미지 (EC2 디스크). 운영에서는 Nginx가 직접 서빙하도록 바꿔도 된다.
    app.mount(settings.MEDIA_URL_PATH, StaticFiles(directory=settings.MEDIA_ROOT), name="media")
    # 기본 뱃지 이미지 등
    app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")

    if settings.DEV_PAGE_ENABLED:
        # 백엔드 단독 테스트용 페이지 (LINE 로그인 callback, 실제 GPS 인증, 사진 제출)
        @app.get("/dev", include_in_schema=False)
        def dev_page() -> FileResponse:
            return FileResponse(APP_DIR / "dev" / "index.html")

    return app


app = create_app()
