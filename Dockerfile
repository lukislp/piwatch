# ---------- Stage 1: Frontend build ----------
FROM node:24-slim@sha256:873f586f3794f52281bd039bf02c048a0be08fde619338f9941bad1eb6b34530 AS frontend
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ---------- Stage 2: Backend runtime (arm64 + amd64 compatible) ----------
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# Pull in Debian's security updates on every build: the digest-pinned base image lags behind
# the security archive (fixed CRITICAL CVEs in the base layer blocked the Trivy gate on
# 2026-09-13) and a rebuild is cheaper than waiting for the next python:3.12-slim digest.
# HTTPS mirror because plain-http port 80 is blocked on some build hosts.
RUN sed -i 's#http://deb.debian.org#https://deb.debian.org#' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get -y --no-install-recommends upgrade \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIWATCH_STATIC_DIR=/app/static
# nvme-cli: only used by the node-agent DaemonSet's privileged "nvme-smart" sidecar (see
# deploy/daemonset-node-agent.yaml), and by node_agent.py itself only when no sidecar dump
# is configured (local dev) -- harmless/unused in the backend Deployment.
# smartmontools: only used by the "usb-nvme-smart" sidecar, for NVMe SSDs in a USB enclosure
# (smartctl -d sntasmedia/sntjmicron/sntrealtek, needs smartmontools >= 7.1) -- same remark.
RUN apt-get update && apt-get install -y --no-install-recommends nvme-cli smartmontools \
    && rm -rf /var/lib/apt/lists/*
COPY backend/requirements.txt .
# Hash-locked (pip-compile --generate-hashes): every wheel is verified against the lock.
# --root-user-action=ignore: the image has no other user and pip's "running as root" warning
# was the only warning left in the build log.
RUN pip install --no-cache-dir --require-hashes --root-user-action=ignore -r requirements.txt
COPY backend/app ./app
COPY --from=frontend /build/dist ./static
# Non-root runtime user for the backend AND the node-agent container (numeric so
# runAsNonRoot can be verified); nothing inside the image needs to be writable - the
# history db lives on a volume. Only the DaemonSet's nvme-smart and usb-nvme-smart sidecars
# override this back to root: privileged capabilities are only effective for UID 0, and the
# NVMe SMART ioctl / SG_IO passthrough need them (see deploy/daemonset-node-agent.yaml).
RUN useradd --uid 10001 --user-group --no-create-home piwatch
ENV HOME=/tmp
USER 10001
EXPOSE 8000
# Backend (default). The node-agent uses the same image with a different command
# (see deploy/daemonset-node-agent.yaml).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
