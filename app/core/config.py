"""Application settings loaded from the environment (and an optional `.env` file).

Every field has a default, so the app imports and serves `/api/health` with no
`.env` and no credentials. Features that need a credential check for it at call
time and answer with a `*_NOT_CONFIGURED` error instead of failing at import.
"""

from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Repository root, so the `.env` file is found whatever the working directory is.
PROJECT_ROOT = Path(__file__).resolve().parents[2]


SPEECH_PROVIDERS = ("openai", "elevenlabs")


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    env: str = "local"
    api_prefix: str = "/api"
    cors_origins: str = "http://localhost:5173,https://localhost:5173"
    cors_origin_regex: str = r"https://.*\.vercel\.app"

    # Supabase (server-side only: the service-role key never leaves the backend)
    supabase_url: str = ""
    supabase_anon_key: str = ""
    supabase_service_role_key: str = ""
    supabase_storage_bucket: str = "digiman-media"

    # Service JWT & LINE OAuth
    jwt_secret_key: str = ""
    access_token_expire_minutes: int = 1440
    demo_login_enabled: bool = True
    line_channel_id: str = ""
    line_channel_secret: str = ""
    line_redirect_uris: str = "http://localhost:5173/login"

    # External APIs
    seoul_open_api_key: str = ""
    tour_api_key: str = ""  # data.go.kr key for KTO TourAPI (JpnService2); empty = step skipped
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    openai_transcribe_model: str = "gpt-4o-mini-transcribe"
    # D12 concierge speech (text to mp3)
    openai_tts_model: str = "gpt-4o-mini-tts-2025-12-15"
    openai_tts_voice: str = "coral"
    # Speech requests per client per minute. The frontend asks sentence by sentence, so one
    # reply is 5 to 11 requests, and many phones at the venue share one address.
    speech_rate_limit_per_minute: int = 300
    # D15: who makes the speech audio, `openai` (above) or `elevenlabs` (below)
    speech_provider: str = "openai"
    elevenlabs_api_key: str = ""
    elevenlabs_voice_id: str = "n7534fCgBXcPEM82JQYu"  # "Pipi", chosen by the team
    elevenlabs_tts_model: str = "eleven_v4"
    # Asked once when the first model is slow or fails; empty = no second try.
    elevenlabs_tts_fallback_model: str = "eleven_flash_v2_5"
    # The frontend waits 4 s per sentence, so the first try plus the second must end before.
    elevenlabs_primary_timeout_seconds: float = 2.5
    # D11 mission assignment: local decision model (LM Studio), called by the pipeline only
    decision_api_base_url: str = "http://127.0.0.1:1234/v1"
    decision_model: str = "d1-2b"
    decision_timeout_seconds: float = 60

    # D9 new-event LINE alerts (empty token = push step skipped, rows still written)
    line_messaging_channel_access_token: str = ""
    frontend_base_url: str = "https://digiman-frontend.vercel.app"
    alert_max_per_user: int = 3
    alert_max_per_run: int = 50
    alert_max_rows_per_user: int = 20  # notification rows per user per run, soonest start first

    # Check-in tuning
    default_verification_radius_m: int = 300
    max_location_accuracy_m: int = 200

    @field_validator("speech_rate_limit_per_minute")
    @classmethod
    def _positive_speech_limit(cls, value: int) -> int:
        if value < 1:
            raise ValueError("speech_rate_limit_per_minute must be at least 1")
        return value

    @field_validator("speech_provider")
    @classmethod
    def _known_speech_provider(cls, value: str) -> str:
        provider = value.strip().lower()
        if provider not in SPEECH_PROVIDERS:
            raise ValueError("speech_provider must be one of: " + ", ".join(SPEECH_PROVIDERS))
        return provider

    @field_validator("elevenlabs_primary_timeout_seconds")
    @classmethod
    def _positive_primary_timeout(cls, value: float) -> float:
        if not value > 0:
            raise ValueError("elevenlabs_primary_timeout_seconds must be greater than 0")
        return value

    @field_validator("api_prefix")
    @classmethod
    def _normalize_api_prefix(cls, value: str) -> str:
        """`api/`, `/api/` and `/api` all become `/api`; an empty value stays empty."""
        stripped = value.strip().strip("/")
        return f"/{stripped}" if stripped else ""

    @property
    def cors_origin_list(self) -> list[str]:
        return _split_csv(self.cors_origins)

    @property
    def line_redirect_uri_list(self) -> list[str]:
        return _split_csv(self.line_redirect_uris)


@lru_cache
def get_settings() -> Settings:
    """Cached settings. Tests that change the environment call `get_settings.cache_clear()`."""
    return Settings()
