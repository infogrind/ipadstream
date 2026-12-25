# ffmpeg is pinned: older versions drop the Atmos marker when repackaging.
FROM mwader/static-ffmpeg:9.1 AS ffmpeg

FROM python:3.13-slim AS base
COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY src ./src

# Used by the automated tests only: docker build --target test
FROM base AS test
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY tests ./tests
RUN uv sync --locked
CMD ["uv", "run", "--no-sync", "pytest", "-q"]

# There are no Python dependencies, so the source is all it takes.
FROM base
ENV PYTHONPATH=/app/src
USER 1000:1000
EXPOSE 8780
HEALTHCHECK --interval=30s --start-period=30s --timeout=10s \
    CMD ["python", "-c", "import socket; socket.create_connection(('127.0.0.1', 8780), 5).close()"]
# Every folder mounted below /library is shown on the start page under its name.
CMD ["sh", "-c", "exec python -m ipadstream /library/* --data /data --host 0.0.0.0 --port 8780"]
