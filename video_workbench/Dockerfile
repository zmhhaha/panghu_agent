ARG PYTHON_BASE_IMAGE=python@sha256:cf50a4f6ac4f026458b08d5222023d700ac806410dff5e9ca8728fa44f2b850f
FROM ${PYTHON_BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    VIDEO_WORKBENCH_DB=/data/workbench.db

WORKDIR /app
ARG DEBIAN_MIRROR=https://mirrors.tuna.tsinghua.edu.cn/debian
RUN sed -i "s|http://deb.debian.org/debian|${DEBIAN_MIRROR}|g" /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client ffmpeg poppler-utils libpango-1.0-0 libpangoft2-1.0-0 fonts-noto-cjk libfontconfig1 libgl1 libegl1 libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY video_workbench/requirements.txt /app/requirements.txt
ARG PYPI_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
RUN pip install --no-cache-dir --index-url "${PYPI_INDEX_URL}" -r /app/requirements.txt \
    && python -m pip check \
    && python -c "from sherpa_onnx import OfflineRecognizer; assert callable(OfflineRecognizer.from_zipformer_ctc)" \
    && groupadd --gid 10001 workbench \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin workbench \
    && mkdir /data \
    && chown 10001:10001 /data

# The pinned rendering ABI must not replace the workbench's Pillow/NumPy.
COPY video_workbench/requirements-python2d-renderer.txt /tmp/python2d-requirements.txt
RUN python -m pip install --target=/opt/python2d --index-url "${PYPI_INDEX_URL}" \
    --no-cache-dir --only-binary=:all: --require-hashes -r /tmp/python2d-requirements.txt

# Build context is the repository root; no Agent runtime is started here.
COPY agent_service /app/agent_service
COPY video_workbench /app/video_workbench
COPY service_auth /app/service_auth
# The preview exporter embeds this module at runtime; fail the image build if a
# staged or incremental context dropped the otherwise non-Python dependency.
RUN python -c "from pathlib import Path; p=Path('/app/video_workbench/web/python2d-frame-layer.mjs'); assert 'export function createPython2DFrameLayer' in p.read_text(encoding='utf-8'), 'python2d_preview_layer_missing'"
RUN python -c "from agent_service.evaluation_skills import configured_repository,SURFACES; r=configured_repository(); [r.freeze(s) for s in SURFACES]"
ARG SOURCE_REVISION
LABEL org.opencontainers.image.source="https://github.com/zmhhaha/panghu_agent" \
      org.opencontainers.image.revision="${SOURCE_REVISION}"

USER 10001:10001
RUN python -c "from video_workbench.python2d_production import PrefabRenderer; PrefabRenderer().probe()"
VOLUME ["/data"]
EXPOSE 8089
CMD ["python", "-m", "video_workbench", "--host", "0.0.0.0", "--port", "8089"]
