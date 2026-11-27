# syntax=docker/dockerfile:1
FROM python:3.12-slim

# uv, pinned to the version that writes uv.lock in development.
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

# Runtime dependencies only (the dev extra is not installed). uv.lock is optional:
# with it the build is reproducible, without it uv resolves from pyproject.toml.
COPY pyproject.toml uv.lock* ./
RUN if [ -f uv.lock ]; then \
        uv sync --locked --no-dev --no-cache; \
    else \
        uv sync --no-dev --no-cache; \
    fi

# Application code only. Configuration comes from the platform's environment
# variables at run time; no .env file is copied into the image.
COPY app/ ./app/
COPY pipelines/ ./pipelines/
COPY supabase/ ./supabase/

RUN useradd --system --uid 10001 --no-create-home appuser
USER appuser

EXPOSE 8000

# The platform injects PORT; 8000 is the local default.
# Behind the hosting platform every request arrives from its proxy, so uvicorn takes the
# client address from X-Forwarded-For (--proxy-headers) for the forwarders listed in
# FORWARDED_ALLOW_IPS; the per-client rate limits depend on it. The default `*` trusts any
# forwarder, which is acceptable only because the container is reachable solely through
# the platform's proxy. Limit of `*`: uvicorn then takes the leftmost X-Forwarded-For
# entry, which a client can pre-fill when the platform appends to the header, so a
# determined client can pick its own bucket. A deployment that knows its proxy range
# sets FORWARDED_ALLOW_IPS to it; uvicorn then takes the address the platform appended.
# The expansion is quoted so that `sh` never globs the `*`.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-*}\""]
