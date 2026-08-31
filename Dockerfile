FROM python:3.12.13-slim-bookworm@sha256:d50fb7611f86d04a3b0471b46d7557818d88983fc3136726336b2a4c657aa30b

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates fonts-dejavu-core fonts-noto-cjk libreoffice-writer \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md requirements.lock requirements-build.lock ./
COPY src ./src
COPY migrations ./migrations
COPY scripts ./scripts
COPY alembic.ini ./

RUN pip install --no-cache-dir --require-hashes --only-binary=:all: \
        -r requirements.lock -r requirements-build.lock \
    && pip install --no-cache-dir --no-build-isolation --no-deps .

RUN useradd --create-home --uid 10001 reportflow
USER reportflow

EXPOSE 8000 9091
CMD ["python", "-m", "reportflow.api_server"]
