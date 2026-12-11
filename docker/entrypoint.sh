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

# A3：--forwarded-allow-ips 不再无条件信任 "*"。
# 之前写死 "*" 意味着任何直连来源都能伪造 X-Forwarded-For/Proto，日志与
# 限流会按伪造 IP 记账；默认只信任本机，反向代理在别处时显式设置
# HUANGGUO_FORWARDED_ALLOW_IPS（如 "172.18.0.1" 或 "*"）。
FORWARDED_ALLOW_IPS="${HUANGGUO_FORWARDED_ALLOW_IPS:-127.0.0.1}"

# A3：--limit-concurrency 16 让 uvicorn 在排队超过 16 个请求时直接返回 503，
# 避免前端轮询在慢查询上无限堆叠成内存与 CPU 雪崩；
# --timeout-keep-alive 15 缩短空闲长连接占用。
exec python -m uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "$PORT" \
  $ACCESS_LOG \
  --proxy-headers \
  --forwarded-allow-ips="$FORWARDED_ALLOW_IPS" \
  --limit-concurrency 16 \
  --timeout-keep-alive 15
