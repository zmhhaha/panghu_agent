# syntax=docker/dockerfile:1
# Build context: panghu_agent repository root.
FROM node:22-bookworm-slim AS web
WORKDIR /build/web
COPY stock_workbench/web/package.json stock_workbench/web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY stock_workbench/web/ ./
RUN npm run build

FROM python:3.13-slim-bookworm AS runtime
ARG RELEASE_REVISION=unrecorded
ARG RELEASE_CREATED=unrecorded
ARG RELEASE_SOURCE=unrecorded
LABEL org.opencontainers.image.title="Panghu A-share research workbench" \
      org.opencontainers.image.description="Evidence-based research and signal observation; no order execution" \
      org.opencontainers.image.revision="${RELEASE_REVISION}" \
      org.opencontainers.image.created="${RELEASE_CREATED}" \
      org.opencontainers.image.source="${RELEASE_SOURCE}" \
      com.panghu.stock-workbench.default-rule="stock-rules.v1" \
      com.panghu.stock-workbench.feature-contract="stock-feature-snapshot.v1" \
      com.panghu.stock-workbench.review-contract="stock-research-review.v1"
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    STOCK_DATA_ROOT=/var/lib/stock-workbench
WORKDIR /app
COPY stock_workbench/requirements-server-linux-py313.lock.txt /tmp/requirements-server.lock.txt
RUN python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r /tmp/requirements-server.lock.txt \
    && groupadd --gid 10001 stock \
    && useradd --uid 10001 --gid stock --no-create-home --shell /usr/sbin/nologin stock \
    && mkdir -p /var/lib/stock-workbench \
    && chown stock:stock /var/lib/stock-workbench
COPY stock_workbench/*.py ./stock_workbench/
COPY stock_workbench/schemas/ ./stock_workbench/schemas/
COPY stock_workbench/capabilities/ ./stock_workbench/capabilities/
# Reuse the shared client/contracts. This does not configure or start an Agent runtime.
COPY agent_service/*.py ./agent_service/
COPY --from=web /build/web/dist/ ./stock_workbench/web/dist/
USER 10001:10001
EXPOSE 8788
# Production must initialize its schema with the separate migration command.
# local authentication deliberately refuses this non-loopback bind address.
CMD ["python", "-m", "stock_workbench", "serve", "--host", "0.0.0.0", "--port", "8788"]
