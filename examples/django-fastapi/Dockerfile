# One image for both services: the framework from this checkout, with what the
# Django catalog and the FastAPI orders service need, and an OTLP exporter.
# Built from the repository root (compose sets the context), so the example
# runs the framework as it is in this tree, not the last release.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY remote_framework ./remote_framework
RUN pip install ".[server,fastapi,sqlalchemy,otel]" \
        "uvicorn>=0.30" \
        "opentelemetry-sdk>=1.20" \
        "opentelemetry-exporter-otlp-proto-http>=1.20"

WORKDIR /app
COPY examples/django-fastapi/shared ./shared
COPY examples/django-fastapi/catalog ./catalog
COPY examples/django-fastapi/orders ./orders
ENV PYTHONPATH=/app/shared

RUN useradd --create-home shop && mkdir /data && chown shop /data
USER shop
