FROM python:3.14-slim AS base
WORKDIR /app
ARG INSTALL_FFMPEG=true
RUN if [ "$INSTALL_FFMPEG" != "false" ]; then \
      apt-get update \
      && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
      && ffmpeg -version && ffprobe -version \
      && rm -rf /var/lib/apt/lists/*; \
    fi
COPY --from=ghcr.io/astral-sh/uv:0.10.8 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache
COPY client/*.py client/
COPY client/web/ client/web/
EXPOSE 8787
ARG APP_VERSION=0.1.0
ENV APP_VERSION=${APP_VERSION} PATH="/app/.venv/bin:$PATH" \
    MEDIA_STATE=/state MEDIA_KEEP_LOCAL=true MEDIA_OUTPUT=/downloads MEDIA_OUTPUT_TV="" MEDIA_OUTPUT_MOVIE="" \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
LABEL org.opencontainers.image.version=${APP_VERSION}
RUN mkdir /downloads /state && chown 10001:10001 /downloads /state
USER 10001:10001
ENTRYPOINT ["python", "-m", "client"]
CMD ["daemon"]

FROM base AS test
COPY tests/*.py tests/

FROM base AS runtime
