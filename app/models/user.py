from sqlalchemy import Boolean, String, false
from sqlalchemy.orm import Mapped, mapped_column

from app.core.enums import AuthProvider, Language
from app.db.base import Base, TimestampMixin, str_enum


class User(Base, TimestampMixin):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[AuthProvider] = mapped_column(str_enum(AuthProvider), nullable=False)
    # LINE의 사용자 식별자(sub). 데모 계정은 NULL.
    line_user_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    # LINE은 이메일 권한 승인을 받은 채널에서만 이메일을 주므로 선택값.
    email: Mapped[str | None] = mapped_column(String(255))
    nickname: Mapped[str] = mapped_column(String(50), nullable=False)
    language: Mapped[Language] = mapped_column(str_enum(Language), default=Language.ja, nullable=False)
    profile_image: Mapped[str | None] = mapped_column(String(500))
    bio: Mapped[str | None] = mapped_column(String(500))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
