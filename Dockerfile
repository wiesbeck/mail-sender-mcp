# Index digest, so that it covers amd64 and arm64. docs/RELEASING.md says when and how to change it.
FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

LABEL org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MAIL_SENDER_CONFIG=/config/settings.yaml \
    REPLY_DRAFT_STATE_DB=/data/reply-drafts.sqlite3 \
    MAIL_SENDER_SEND_DB=/data/audit.sqlite

WORKDIR /app

COPY LICENSE /app/LICENSE
COPY app/requirements.txt /app/requirements.txt
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates openssl \
    && apt-get clean \
    && pip install --no-cache-dir --require-hashes -r /app/requirements.txt \
    && mkdir -p /config /data \
    && chown 10001:10001 /data

COPY app/container_config.py app/container_server.py app/draft_tools.py app/imap_store.py app/message_body.py app/reply_draft_state.py /app/
COPY app/audit.py app/audit_report.py app/certificate_tools.py app/forward_message.py app/forward_tools.py app/gate.py app/inbox.py app/mail_tools.py app/mailer.py app/signing.py /app/
COPY app/config_store.py app/console.py app/console_auth.py app/runtime.py app/status_report.py /app/
COPY app/console_templates /app/console_templates

USER 10001:10001
EXPOSE 8000 8443
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"

CMD ["python", "/app/container_server.py"]
