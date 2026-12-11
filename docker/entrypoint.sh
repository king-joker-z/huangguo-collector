#!/bin/sh
set -eu

DATA_DIR="${HUANGGUO_DATA_DIR:-/data}"
DOWNLOAD_DIR="${HUANGGUO_DOWNLOAD_ROOT:-/downloads}"
PORT="${PORT:-8765}"

mkdir -p "$DATA_DIR" "$DOWNLOAD_DIR"

echo "[huangguo] data=${DATA_DIR}"
echo "[huangguo] downloads=${DOWNLOAD_DIR}"
echo "[huangguo] listening on 0.0.0.0:${PORT}"

# 访问日志默认关闭（前端秒级轮询时每次请求都写日志，放大 I/O 与 CPU）；
# 排障时设 HUANGGUO_ACCESS_LOG=1 打开。
if [ "${HUANGGUO_ACCESS_LOG:-0}" = "1" ]; then
  ACCESS_LOG=""
else
  ACCESS_LOG="--no-access-log"
fi

exec python -m uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "$PORT" \
  $ACCESS_LOG \
  --proxy-headers \
  --forwarded-allow-ips="*"
