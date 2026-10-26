FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_SYSTEM_PYTHON=1

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

# Install deps first for layer caching.
COPY pyproject.toml ./
RUN uv pip install --system .

COPY . .

# SQLite + downloaded files volume mount point.
RUN mkdir -p /app/data
VOLUME ["/app/data"]

CMD ["python", "main.py"]
