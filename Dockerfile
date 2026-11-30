FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    SOURCE_DIRECTORY_ROOT=/app/source-directory

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
RUN python -m pip install --upgrade pip && python -m pip install .

COPY alembic.ini ./
COPY alembic ./alembic
COPY docs/source-directory ./source-directory
COPY scripts/bootstrap_local_editor.py ./scripts/bootstrap_local_editor.py

RUN useradd --create-home --uid 10001 app \
    && chown -R app:app /app
USER app

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "india_global_news_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
