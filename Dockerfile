# syntax=docker/dockerfile:1
# 运行镜像：只叠加应用代码。依赖已在 base 镜像里，普通发版只产生 1–2MB 新层。
FROM jokermelove/huangguo-collector:base-py312-ffmpeg-1

# 版本由 CI 从 app/config.py 读出后传入；本地 docker build 不传则为 dev。
ARG VERSION=dev
LABEL org.opencontainers.image.title="Huangguo Collector"
LABEL org.opencontainers.image.description="Huangguo collector: AI short-drama + creator subscription media library with Jellyfin/Emby scraping"
LABEL org.opencontainers.image.version="${VERSION}"

ENV HUANGGUO_DATA_DIR=/data \
    HUANGGUO_DOWNLOAD_ROOT=/downloads \
    PORT=8765

WORKDIR /app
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
