# syntax=docker/dockerfile:1
# Both tags are paired with reviewed multi-platform manifest digests. Refresh
# the tag and digest together so base or installer changes remain visible.
FROM ghcr.io/astral-sh/uv:0.12.0@sha256:606e70c71c852d03f611b1e56a195d08648507018a7057fab82c4974c4eae105 AS uv
FROM python:3.12-slim@sha256:57cd7c3a7a273101a6485ba99423ee568157882804b1124b4dd04266317710de

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:${PATH}"

# Build context is the workspace root (see build_push.sh). The image has three
# layers in order of how often they change: the locked third-party
# dependencies (they depend only on pyproject.toml and uv.lock), the engine
# itself, then the strategy source. uv is mounted from its own stage, so it is
# not in the image. --locked rejects stale project metadata instead of
# resolving new versions during an image build. The uv settings are build
# arguments, not ENV, so they stay out of the final image environment.
ARG UV_LINK_MODE=copy
ARG UV_PROJECT_ENVIRONMENT=/app/.venv
ARG UV_DEFAULT_INDEX
ARG UV_INDEX
ARG UV_FIND_LINKS
RUN --mount=from=uv,source=/uv,target=/bin/uv \
    --mount=type=secret,id=uv_config \
    --mount=type=bind,source=pyproject.toml,target=/src/pyproject.toml \
    --mount=type=bind,source=uv.lock,target=/src/uv.lock \
    if [ -f /run/secrets/uv_config ]; then \
        export UV_CONFIG_FILE=/run/secrets/uv_config; \
    fi; \
    uv sync --project /src --locked --no-dev --no-editable --no-cache \
       --no-install-project \
       --python /usr/local/bin/python --no-python-downloads \
       --extra calendars --extra cli --extra db --extra crypto-live \
       --extra telegram --extra tw-live --extra us-live

COPY uv.lock uv.lock

ARG LIBRAE_VERSION
ARG LIBRAE_REVISION
RUN --mount=from=uv,source=/uv,target=/bin/uv \
    --mount=type=secret,id=uv_config \
    --mount=type=bind,target=/src,rw \
    if [ -f /run/secrets/uv_config ]; then \
        export UV_CONFIG_FILE=/run/secrets/uv_config; \
    fi; \
    test -n "${LIBRAE_VERSION}" \
    && test -n "${LIBRAE_REVISION}" \
    && SETUPTOOLS_SCM_PRETEND_VERSION_FOR_LIBRAE="${LIBRAE_VERSION}" \
       uv sync --project /src --locked --no-dev --no-editable --no-cache \
       --python /usr/local/bin/python --no-python-downloads \
       --extra calendars --extra cli --extra db --extra crypto-live \
       --extra telegram --extra tw-live --extra us-live

LABEL org.opencontainers.image.version="${LIBRAE_VERSION}" \
      org.opencontainers.image.revision="${LIBRAE_REVISION}"

# The caller selects this named context explicitly. Its contents become the
# stable `strategies` import package used by trade.sh.
COPY --from=strategy_source . strategies/

# No CMD: trade.sh passes the strategy command via docker run.
