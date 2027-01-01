# --- stage 1: build the React SPA ---
# Produces /build/dist which is copied into the python image at /app/warn_v2/api/static
# so FastAPI (StaticFiles mount, see warn_v2/api/__init__.py) can serve it.
FROM node:24-alpine AS frontend
WORKDIR /build

COPY frontend/package.json frontend/package-lock.json* ./
# Cache npm downloads in a BuildKit cache mount so they persist across runs on the
# shared persistent buildkitd. Only re-downloads when lockfile changes.
RUN --mount=type=cache,target=/root/.npm \
    if [ -f package-lock.json ]; then npm ci; else npm install; fi

COPY frontend/ ./
RUN npm run build


# --- stage 2: python app ---
FROM python:3.13-slim AS base

# MALLOC_ARENA_MAX: glibc gives each thread its own heap arena by default,
# and the API's threadpool fragments them until RSS reaches the pod limit
# (see warn_v2/api/timeline_warm.py); two arenas cap that.
# ORT_DISABLE_TELEMETRY: onnxruntime otherwise reports its use to Microsoft.
ENV PYTHONDONTWRITEBYTECODE=1 \
    ORT_DISABLE_TELEMETRY=1 \
    PYTHONUNBUFFERED=1 \
    MALLOC_ARENA_MAX=2 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# Cache apt package downloads across builds.
# tesseract-ocr + poppler-utils power the OCR fallback in warn_v2/pdf_extract for
# scanned-image WARN PDFs that carry no text layer (e.g. WV/HI).
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
        curl \
        tesseract-ocr \
        poppler-utils \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -g 1000 warn \
    && useradd -u 1000 -g warn -m -s /bin/bash warn

COPY --from=ghcr.io/astral-sh/uv:0.14 /uv /usr/local/bin/uv

# The model for search by meaning (warn_v2/evidence/vectors.py). Before the code,
# so its 436 MB stay one cached layer. The checksums pin it.
ARG EVIDENCE_MODEL_URL="https://huggingface.co/BAAI/bge-base-en-v1.5/resolve/a5beb1e3e68b9ab74eb54cfd186867f64f240e1a"
RUN mkdir -p /models/bge-base-en-v1.5 && cd /models/bge-base-en-v1.5 \
    && curl -fsSL --retry 3 -o model.onnx "$EVIDENCE_MODEL_URL/onnx/model.onnx" \
    && curl -fsSL --retry 3 -o tokenizer.json "$EVIDENCE_MODEL_URL/tokenizer.json" \
    && echo "9bc579acdba21c253c62a9bf866891355a63ffa3442b52c8a37d75b2ccb91848  model.onnx" | sha256sum -c - \
    && echo "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66  tokenizer.json" | sha256sum -c -

WORKDIR /app
# One flag list for both syncs below: uv sync is exact, so a mismatch would
# silently uninstall an extra in the second sync.
ARG UV_SYNC_FLAGS="--frozen --no-dev --extra browser --extra ocr"
COPY pyproject.toml uv.lock* ./
# Dependencies only: this layer stays cached while only source files change.
# Cache uv's download cache so wheels are not re-fetched either.
# playwright install is a normal layer (browsers live in the image, not a mount).
# The venv is handed to the runtime user in the SAME layer that creates it:
# derived images (warn-enrich-dnb) `uv pip install` into /app/.venv as warn,
# and a separate `chown -R` layer both duplicated the ~1GB venv and, on
# 2026-11-10, came out of a cached build as a 4kB no-op that left /app
# root-owned (#475).
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync $UV_SYNC_FLAGS --no-install-project \
    && .venv/bin/playwright install chromium --with-deps \
    && chmod -R 755 /ms-playwright \
    && chown -R warn:warn /app

# README.md is project metadata (hatchling), so it goes with the source and a
# README edit doesn't rebuild the dependency layer.
COPY --chown=warn:warn README.md ./README.md
COPY --chown=warn:warn warn_v2 ./warn_v2
COPY --chown=warn:warn alembic.ini ./alembic.ini

# Copy the built SPA bundle from stage 1 into the package directory so
# warn_v2.api.__init__ can StaticFiles-mount it.
COPY --chown=warn:warn --from=frontend /build/dist /app/warn_v2/api/static

# Install the project itself now that its source is here (deps are already in
# place, so this is quick). Runs as root so it succeeds even when the
# persistent BuildKit builder serves a stale cached first-sync layer with
# root-owned .venv; chown in the same RUN keeps everything warn-owned for
# derived images that `uv pip install` as warn (#475, #487).
RUN UV_CACHE_DIR=/tmp/uv-cache uv sync $UV_SYNC_FLAGS \
    && chown -R warn:warn /app/.venv

# pip is only needed to build. Its bundled urllib3, msgpack and setuptools
# (pip/_vendor/vendor.txt) carry High CVEs; nothing installs packages at runtime.
RUN /usr/local/bin/python -m pip uninstall -y -q --root-user-action=ignore pip

USER warn

# Containers start the venv's own binaries (warn-v2, alembic, python), so
# nothing at runtime depends on uv. uv stays in the image for derived images
# and for one-off Jobs that still call `uv run`; UV_NO_SYNC keeps those from
# syncing or rebuilding at container start.
ENV PATH="/app/.venv/bin:$PATH" \
    UV_NO_SYNC=1

# The tests don't have the model, so a library update that breaks it fails here.
RUN python -c "from warn_v2.evidence.vectors import Embedder; Embedder().question('test')"

# Absolute path: a derived image that sets its own PATH still starts.
ENTRYPOINT ["/app/.venv/bin/warn-v2"]
CMD ["--help"]
