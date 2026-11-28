# Incident Copilot service image (runs the API or the worker; command selects which).
#   docker build -t incident-copilot:dev .
FROM python:3.12-slim

RUN pip install --no-cache-dir uv==0.13.7
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

# Install locked runtime deps + the project (no dev deps).
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --locked --no-dev

# App data the services read at runtime.
COPY runbooks ./runbooks
COPY faults ./faults

ENV PATH="/app/.venv/bin:$PATH"
RUN useradd --create-home appuser && chown -R appuser /app
USER appuser

EXPOSE 8000
# Default: the API. The worker deployment overrides this command in Helm.
CMD ["uvicorn", "incident_copilot.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
