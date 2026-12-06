# syntax=docker/dockerfile:1.7
ARG PYTHON_IMAGE=python:3.12.8-slim-bookworm

# ---- 1. dipendenze in un venv (non finiscono nell'immagine finale compilatori/cache) ----
FROM ${PYTHON_IMAGE} AS builder
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
WORKDIR /build
COPY requirements.txt requirements.loc[k] ./
ARG REQUIRE_HASHES=0
RUN python -m venv /opt/venv && \
    if [ "$REQUIRE_HASHES" = "1" ]; then \
        /opt/venv/bin/pip install --require-hashes -r requirements.lock; \
    else \
        /opt/venv/bin/pip install -r requirements.txt; \
    fi

# ---- 2. base: utente non root + codice ----
FROM ${PYTHON_IMAGE} AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    MEMORA_DATA_DIR=/data \
    MEMORA_HOST=0.0.0.0 \
    MEMORA_PORT=8080
RUN groupadd --system --gid 10001 memora \
 && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin memora \
 && install -d -o memora -g memora -m 0750 /data
COPY --from=builder /opt/venv /opt/venv
WORKDIR /srv
COPY app ./app
RUN python -m compileall -q app

# ---- 3. test (docker build --target test .) ----
FROM base AS test
ENV MEMORA_TEST_BIG_MIB=128
COPY tests ./tests
RUN python -m unittest discover -s tests -t . 2>&1 | tail -n 5

# ---- 4. immagine finale (default) ----
FROM base AS runtime
USER 10001:10001
EXPOSE 8080
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-m", "app", "healthcheck"]
ENTRYPOINT ["python", "-m", "app"]
CMD ["serve"]
