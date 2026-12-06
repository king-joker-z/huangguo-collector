# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm

# 版本由 CI 从 app/config.py 读出后传入；本地 docker build 不传则为 dev。
ARG VERSION=dev
LABEL org.opencontainers.image.title="Huangguo Collector"
LABEL org.opencontainers.image.description="Huangguo collector: AI short-drama + creator subscription media library with Jellyfin/Emby scraping"
LABEL org.opencontainers.image.version="${VERSION}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive \
    TZ=Asia/Shanghai \
    HUANGGUO_DATA_DIR=/data \
    HUANGGUO_DOWNLOAD_ROOT=/downloads \
    PORT=8765

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata ca-certificates libgomp1 \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo "$TZ" > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
# faster-whisper 装不上不该让整个镜像构建失败，只让本地识别引擎不可用
RUN pip install --no-cache-dir -r requirements.txt \
    || (grep -v faster-whisper requirements.txt > /tmp/req-core.txt \
        && pip install --no-cache-dir -r /tmp/req-core.txt \
        && echo "[warn] faster-whisper 未安装，本地语音识别不可用" >&2)

COPY app ./app
COPY web ./web
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod 0755 /entrypoint.sh \
    && mkdir -p /data /downloads

EXPOSE 8765
VOLUME ["/data", "/downloads"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/health', timeout=4)"

ENTRYPOINT ["/entrypoint.sh"]










