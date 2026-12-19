# Orrery — Railway / container deploy.
#
# Build context is the repo root:
#     docker build -t orrery .
#
# Chirp reads PORT / RAILWAY_* via AppConfig.from_env().
FROM python:3.14-slim@sha256:a7fb1e634c4a578f9e0bd6327f11a3cde11b7a9395f48e24360c0988bcc5c2bc

COPY --from=ghcr.io/astral-sh/uv@sha256:2d890623d310b57771ce840f0da5eed5fc6d657da05ffaa45d82797b53fa3abc /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

# Install the locked runtime dependencies before copying app source so the
# dependency layer can be reused when only application code changes.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# The .dockerignore excludes local/editor artifacts while this copies every
# runtime module, page, template, and static asset added to the repository.
COPY . /app/

EXPOSE 8000
CMD ["python", "app.py"]
