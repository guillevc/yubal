# Build frontend
FROM oven/bun:1.4.5-alpine AS web-builder

ARG VERSION=dev
ARG COMMIT_SHA=dev
ARG IS_RELEASE=false

WORKDIR /app/web
COPY web/package.json web/bun.lock ./
RUN bun install --frozen-lockfile

COPY web/ ./
RUN VITE_VERSION=$VERSION \
    VITE_COMMIT_SHA=$COMMIT_SHA \
    VITE_IS_RELEASE=$IS_RELEASE \
    bun run build

# Install Python dependencies
FROM python:3.12.16-slim-trixie AS python-builder
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /uvx /bin/

# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages/ ./packages/
RUN uv sync --package yubal-api --no-dev --frozen --no-cache --no-editable

# Final runtime image
FROM python:3.12.16-slim-trixie

ARG TARGETARCH
ARG RSGAIN_VERSION=3.8

WORKDIR /app
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# Install runtime dependencies in a single layer:
#   1. ffmpeg (static binary)
#   2. rsgain (ReplayGain tagger, amd64 only)
#   3. Cleanup temp packages
#   4. Create non-root user
# hadolint ignore=DL3008
RUN set -eux \
    # --- Runtime/setup deps ---
    && apt-get update \
    && apt-get install -y --no-install-recommends curl xz-utils ca-certificates gosu \
    #
    # --- ffmpeg (static) ---
    && curl -fsSL --retry 3 --retry-delay 5 -o /tmp/ffmpeg.tar.xz \
       "https://johnvansickle.com/ffmpeg/builds/ffmpeg-git-${TARGETARCH}-static.tar.xz" \
    && tar -xJf /tmp/ffmpeg.tar.xz --strip-components=1 -C /usr/local/bin/ \
       --wildcards '*/ffmpeg' '*/ffprobe' \
    && rm /tmp/ffmpeg.tar.xz \
    #
    # --- rsgain (AMD64 release, ARM64 Debian package) ---
    && if [ "$TARGETARCH" = "amd64" ]; then \
         curl -fsSL --retry 3 --retry-delay 5 -o /tmp/rsgain.tar.xz \
           "https://github.com/complexlogic/rsgain/releases/download/v${RSGAIN_VERSION}/rsgain-${RSGAIN_VERSION}-Linux.tar.xz" \
         && tar -xJf /tmp/rsgain.tar.xz -C /tmp \
         && install -m 0755 "/tmp/rsgain-${RSGAIN_VERSION}-Linux/rsgain" /usr/local/bin/rsgain \
         && install -d /usr/local/share/rsgain/presets \
         && install -m 0644 "/tmp/rsgain-${RSGAIN_VERSION}-Linux/presets/"*.ini /usr/local/share/rsgain/presets/ \
         && rsgain --version \
         && rm -rf "/tmp/rsgain-${RSGAIN_VERSION}-Linux" /tmp/rsgain.tar.xz; \
       elif [ "$TARGETARCH" = "arm64" ]; then \
         apt-get install -y --no-install-recommends rsgain; \
       fi \
    #
    # --- gosu (for entrypoint privilege drop) ---
    && gosu nobody true \
    #
    # --- Cleanup ---
    && apt-get purge -y curl xz-utils \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/* \
    #
    # --- Non-root user ---
    && groupadd -g 1000 yubal \
    && useradd -u 1000 -g yubal -d /app -s /sbin/nologin yubal

# Copy built artifacts
COPY --from=python-builder --chown=yubal:yubal /app/.venv /app/.venv
COPY --from=web-builder --chown=yubal:yubal /app/web/dist ./web/dist
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    YUBAL_ROOT=/app \
    YUBAL_HOST=0.0.0.0 \
    YUBAL_PORT=8000

EXPOSE 8000
ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "yubal_api"]
