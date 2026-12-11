# Sandbox image for Fabro runs on source: Python 3.12, git, gh and what the
# unit tests need (numpy, pytest), plus the light runtime dependencies
# (mcp, pypdf, fastapi, uvicorn). fastembed and onnxruntime are left out on
# purpose: the tests use a fake embedder, as in CI, and no model can be
# downloaded in the sandbox.
# Build from the repo root:
#   docker build -f .fabro/docker/Dockerfile -t source-fabro:latest .
FROM python:3.12-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gh git jq make \
 && rm -rf /var/lib/apt/lists/*

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore PYTHONDONTWRITEBYTECODE=1

# Exact versions with hashes, wheels only (no setup scripts run at build time).
# To change a dependency, edit requirements.in and regenerate requirements.txt.
COPY .fabro/docker/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --only-binary :all: --require-hashes -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt
