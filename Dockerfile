FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.lock .
RUN python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements.lock \
    && python -m pip check \
    && install -d -o 10001 -g 10002 -m 0750 /run/salon \
    && install -d -o 10001 -g 10001 -m 0755 /pulse \
    && install -d -o 10001 -g 10001 -m 0700 /vault
COPY alembic.ini .
COPY app app
COPY migrations migrations
COPY scripts/vault_report.py scripts/
COPY deploy/runtime.py deploy/collector.py deploy/
USER 10001:10002
ENTRYPOINT ["python", "-m", "deploy.runtime"]
CMD ["api"]
