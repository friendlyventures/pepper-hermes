FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc
LABEL org.opencontainers.image.source="https://github.com/friendlyventures/codename-hermes" \
      org.opencontainers.image.description="Owner-only Codename bridge to a remote Hermes Agent"
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
RUN apk add --no-cache openssh-client-default ca-certificates libgcc libstdc++ \
    && addgroup -g 10001 bridge && adduser -D -u 10001 -G bridge -H -h /tmp -s /sbin/nologin bridge
WORKDIR /app
COPY requirements.txt ./
RUN pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: --require-hashes -r requirements.txt
COPY codename_hermes/*.py ./codename_hermes/
COPY runner/hermes_runner.py README.md compose.yaml /opt/setup/
USER 10001:10001
HEALTHCHECK --interval=30s --timeout=8s --start-period=30s --retries=3 CMD ["python", "-m", "codename_hermes", "healthcheck"]
ENTRYPOINT ["python", "-m", "codename_hermes"]
