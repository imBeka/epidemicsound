# syntax=docker/dockerfile:1
FROM python:3.12-slim

# Minimal system dep needed before Playwright takes over with --with-deps
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# uv for fast, reproducible installs
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:$PATH" \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# Install Python dependencies (cached layer — only reruns on requirements change)
COPY requirements.txt ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv /app/.venv && \
    uv pip install --python /app/.venv/bin/python -r requirements.txt

# Install Chromium + all required OS libraries in one step.
# Must happen in the image (not at container start-up).
RUN /app/.venv/bin/playwright install chromium --with-deps

# Application source — es_profile/ is NOT included; it is bind-mounted at runtime.
COPY bot_studio.py studio_worker.py login.py ./

CMD ["python", "bot_studio.py"]
