FROM python:3.15-slim AS base

WORKDIR /app
# Use the image's Python, never a uv-downloaded one, and install everything at build time:
# the container must start without the network (the old `uv run` CMD synced packages on every start).
ENV UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir uv

# Dependencies first, so code changes rebuild in seconds.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project

COPY . .

# `docker build --target test .` then run it: the test suite on the same Python as production.
FROM base AS test
RUN uv sync --frozen --no-install-project
CMD ["/app/.venv/bin/python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

FROM base AS bot
CMD ["/app/.venv/bin/python", "-m", "app.main"]
