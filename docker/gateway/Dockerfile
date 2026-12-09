ARG GATEWAY_PYTHON_IMAGE=docker.io/python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159
FROM ${GATEWAY_PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY gateway/pyproject.toml /app/gateway/pyproject.toml
COPY gateway/app /app/gateway/app

RUN pip install --no-cache-dir /app/gateway

WORKDIR /app/gateway
EXPOSE 8080

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--loop", "uvloop", "--no-access-log", "--timeout-graceful-shutdown", "15"]
