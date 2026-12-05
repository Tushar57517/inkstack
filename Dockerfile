FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_SYSTEM_PYTHON=1

WORKDIR /app

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Copy dependency files and install dependencies into system Python
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Copy Django project source
COPY inkstack ./inkstack

WORKDIR /app/inkstack

EXPOSE 8000

CMD ["uv", "run", "--no-sync", "gunicorn", "inkstack.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--reload"]