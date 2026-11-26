from datetime import datetime
from enum import Enum

from sqlalchemy import DateTime, MetaData, func
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# 제약조건 이름을 고정해 두면 Alembic autogenerate 결과가 팀원마다 달라지지 않는다.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def str_enum(enum_cls: type[Enum]) -> SAEnum:
    """코드값을 VARCHAR로 저장 (PostgreSQL ENUM 타입을 쓰지 않아 값 추가 시 마이그레이션이 단순)."""
    return SAEnum(
        enum_cls,
        native_enum=False,
        length=30,
        values_callable=lambda members: [m.value for m in members],
        validate_strings=True,
    )


def tz_datetime() -> DateTime:
    return DateTime(timezone=True)


class CreatedAtMixin:
    created_at: Mapped[datetime] = mapped_column(tz_datetime(), server_default=func.now(), nullable=False)


class TimestampMixin(CreatedAtMixin):
    updated_at: Mapped[datetime] = mapped_column(
        tz_datetime(), server_default=func.now(), onupdate=func.now(), nullable=False
    )
