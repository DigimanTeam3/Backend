"""Pydantic schemas. Domain schema modules build on `CamelModel`."""

from app.schemas.base import ApiErrorBody, CamelModel, PageResponse

__all__ = ["ApiErrorBody", "CamelModel", "PageResponse"]
