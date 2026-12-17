#!/usr/bin/env bash
# FileHub 停止脚本（Linux）
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="${APP_DIR}/filehub.pid"

if [[ ! -f "$PID_FILE" ]]; then
  echo "未找到 ${PID_FILE}，服务可能未在运行"
  exit 0
fi

PID="$(cat "$PID_FILE" 2>/dev/null || true)"
if [[ -z "${PID}" ]] || ! kill -0 "${PID}" 2>/dev/null; then
  echo "进程 ${PID:-未知} 不存在，清理 PID 文件"
  rm -f "$PID_FILE"
  exit 0
fi

kill "$PID"
for _ in $(seq 1 20); do
  if ! kill -0 "$PID" 2>/dev/null; then
    rm -f "$PID_FILE"
    echo "FileHub 已停止，PID ${PID}"
    exit 0
  fi
  sleep 0.5
done

echo "进程 ${PID} 未在 10 秒内退出，强制结束"
kill -9 "$PID" 2>/dev/null || true
rm -f "$PID_FILE"
echo "FileHub 已强制停止"
