# WorldFoundry AP Month as an OpenEnv server.
#
# Build from the repository root:
#   docker build -f deploy/openenv/Dockerfile -t worldfoundry-ap-month:1.0.0 .
# Run with a bundle mounted read-only (one container per client bundle and split):
#   docker run --rm -p 8000:8000 --read-only --tmpfs /tmp \
#     -v /srv/bundles/acme-1.0.0:/bundle:ro -e WF_BUNDLE=/bundle -e WF_SPLIT=train \
#     worldfoundry-ap-month:1.0.0
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY pyproject.toml README.md LICENSE /app/
COPY src /app/src
RUN pip install --no-cache-dir "/app[openenv]" \
    && useradd --create-home --uid 10001 envuser
USER 10001
EXPOSE 8000
ENV WF_SPLIT=train WF_MAX_STEPS=400
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1
CMD ["uvicorn", "worldfoundry.integrations.openenv_env:app", "--host", "0.0.0.0", "--port", "8000"]
