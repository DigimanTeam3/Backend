from functools import lru_cache
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """환경변수(.env)에서 읽는 서버 설정. 값 목록은 .env.example 참고."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    APP_NAME: str = "Digiman Team3 API"
    ENV: str = "local"  # local | dev | prod
    DEBUG: bool = False
    API_PREFIX: str = "/api"
    # 업로드 이미지 등 절대 URL을 만들 때 쓰는 서버 주소 (끝에 / 없이)
    PUBLIC_BASE_URL: str = "http://localhost:8000"

    DATABASE_URL: str = "postgresql+psycopg://postgres:postgres@localhost:5432/team3"

    JWT_SECRET_KEY: str = "change-me-in-env"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24

    # 콤마로 구분: "https://localhost:5173,https://xxx.vercel.app"
    CORS_ORIGINS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173", "https://localhost:5173"]
    )
    # Vercel 미리보기처럼 매번 바뀌는 주소용 정규식 (예: https://.*\.vercel\.app)
    CORS_ORIGIN_REGEX: str | None = None

    # LINE Login (https://developers.line.biz) — 비어 있으면 LINE 로그인 API는 503을 돌려준다.
    LINE_CHANNEL_ID: str | None = None
    LINE_CHANNEL_SECRET: str | None = None
    # LINE 콘솔에 등록한 callback URL과 같아야 한다. 콤마로 구분.
    LINE_REDIRECT_URIS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:8000/dev", "http://localhost:5173/auth/line/callback"]
    )

    LINE_REQUEST_EMAIL: bool = False

    DEMO_LOGIN_ENABLED: bool = True
    # 개발용 테스트 페이지(/dev). 운영에서는 끈다.
    DEV_PAGE_ENABLED: bool = False

    # 위치 인증
    DEFAULT_VERIFICATION_RADIUS_M: int = 300
    MAX_LOCATION_ACCURACY_M: float = 200

    # 이미지 업로드 (EC2 로컬 디스크)
    MEDIA_ROOT: str = "media"
    MEDIA_URL_PATH: str = "/media"
    MAX_UPLOAD_MB: int = 10

    # 서울 열린데이터광장 (scripts/import_seoul_events.py)
    SEOUL_OPEN_API_KEY: str | None = None

    @field_validator("CORS_ORIGINS", "LINE_REDIRECT_URIS", mode="before")
    @classmethod
    def _split_csv(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @property
    def media_base_url(self) -> str:
        return f"{self.PUBLIC_BASE_URL.rstrip('/')}{self.MEDIA_URL_PATH}"

    @property
    def line_configured(self) -> bool:
        return bool(self.LINE_CHANNEL_ID and self.LINE_CHANNEL_SECRET)


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
