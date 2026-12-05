FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Slow/flaky links: give pip a long read timeout and many retries.
ENV PIP_DEFAULT_TIMEOUT=600 \
    PIP_RETRIES=20

WORKDIR /app

COPY requirements.txt .

# Cache mount keeps downloaded wheels across failed/interrupted builds, so a
# retry resumes instead of re-downloading everything on a slow connection.
# The base image's pip is new enough; upgrading it is an extra download.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r requirements.txt

COPY . .

RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /var/lib/celery \
    && chown -R appuser:appuser /app /var/lib/celery

USER appuser

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]