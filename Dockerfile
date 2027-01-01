# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183

# ---------------------------------------------------------------------------
# Build stage: resolve the locked environment into /app/.venv.
#
# The runtime image is distroless and ships Debian's python3 (3.13 on
# trixie), so the venv is built against the same Debian python3 here. Both
# stages must stay on the same Debian release.
# ---------------------------------------------------------------------------
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS build

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /usr/local/bin/uv

WORKDIR /app

# Use the system (Debian) interpreter, never a uv-managed download, and
# precompile bytecode so the read-only runtime filesystem needs no writes.
ENV UV_PYTHON=/usr/bin/python3 \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

# Dependencies first for layer caching, then the project source.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --no-dev

COPY . /app
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev

# ---------------------------------------------------------------------------
# Runtime stage: distroless (no shell, no package manager, no pip).
# ---------------------------------------------------------------------------
FROM gcr.io/distroless/python3-debian13:nonroot@sha256:ea9e345788506e3b546f48ac256f461ab4c98bd08360878ae27fb1ec500304f0

WORKDIR /app
COPY --from=build /app /app

ENV PATH="/app/.venv/bin:/usr/local/bin:/usr/bin:/bin" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    USER=nonroot

# kopf identifies itself by user name, and uid 999 has no passwd entry in the
# distroless base, so USER above is what keeps it from failing at startup.
# Numeric uid/gid matching the chart's securityContext (runAsUser/runAsGroup 999).
USER 999:999

ENTRYPOINT ["/app/.venv/bin/kopf", "run", "/app/main.py"]
