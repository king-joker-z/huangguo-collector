# syntax=docker/dockerfile:1
# 运行镜像：只叠加应用层 + 少量「额外依赖」层。
#
# base 镜像（base-py312-ffmpeg-1）已冻结、只手动重建：
#   - 普通发版只改 app/ 与 web/，只产生 1–2MB 新层；
#   - 新增/升级 Python 依赖写 requirements-extra.txt，在下面这一层安装（很小），
#     永远不会触发 base 重建、不会再让客户端重下约 170MB。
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

# 额外依赖层：文件不变则整层复用；改了也只下这一小层，不动 base。
COPY requirements-extra.txt ./
RUN if grep -qvE '^[[:space:]]*(#|$)' requirements-extra.txt; then \
        pip install --no-cache-dir -r requirements-extra.txt; \
    else \
        echo "no extra deps"; \
    fi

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
