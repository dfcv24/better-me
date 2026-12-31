# Multi-arch Better Me Brain image (linux/amd64 & linux/arm64)
ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}

ARG INSTALL_OCR=true
ARG INSTALL_FEISHU=true

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BETTER_ME_WORKSPACE=/workspace \
    BETTER_ME_BRAIN_HOST=0.0.0.0 \
    BETTER_ME_BRAIN_PORT=8790 \
    PUID=1000 \
    PGID=1000

RUN apt-get update && apt-get install -y --no-install-recommends \
      git \
      ca-certificates \
      gosu \
      libgl1 \
      libgomp1 \
      libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY deploy/entrypoint.sh /usr/local/bin/better-me-entrypoint.sh
RUN chmod +x /usr/local/bin/better-me-entrypoint.sh

RUN pip install --no-cache-dir . \
    && if [ "$INSTALL_FEISHU" = "true" ]; then pip install --no-cache-dir "lark-oapi>=1.4"; fi \
    && if [ "$INSTALL_OCR" = "true" ]; then pip install --no-cache-dir "rapidocr-onnxruntime>=1.3"; fi

VOLUME ["/workspace"]
EXPOSE 8790

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8790/v1/health', timeout=3)" || exit 1

ENTRYPOINT ["/usr/local/bin/better-me-entrypoint.sh"]
CMD ["better-me", "brain", "--host", "0.0.0.0", "--port", "8790"]
