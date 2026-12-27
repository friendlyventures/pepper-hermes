FROM python:3.15-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b
LABEL org.opencontainers.image.source="https://github.com/friendlyventures/pepper-hermes" \
      org.opencontainers.image.description="Owner-only Pepper bridge to a remote Hermes Agent"
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
RUN apk add --no-cache openssh-client-default ca-certificates libgcc libstdc++ \
    && addgroup -g 10001 bridge && adduser -D -u 10001 -G bridge -H -h /tmp -s /sbin/nologin bridge
WORKDIR /app
COPY requirements.txt ./
RUN pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: --require-hashes -r requirements.txt
COPY pepper_hermes/*.py ./pepper_hermes/
COPY runner/hermes_runner.py README.md compose.yaml /opt/setup/
USER 10001:10001
HEALTHCHECK --interval=30s --timeout=8s --start-period=30s --retries=3 CMD ["python", "-m", "pepper_hermes", "healthcheck"]
ENTRYPOINT ["python", "-m", "pepper_hermes"]
