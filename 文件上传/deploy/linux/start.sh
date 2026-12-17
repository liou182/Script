#!/usr/bin/env bash
# FileHub 启动脚本（Linux）
# 端口配置：PORT=9090 ./start.sh  或  FILEHUB_ADDR=0.0.0.0:9090 ./start.sh
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="${APP_DIR}/filehub"
PID_FILE="${APP_DIR}/filehub.pid"

PORT="${PORT:-8080}"
ADDR="${FILEHUB_ADDR:-0.0.0.0:${PORT}}"
DATA_DIR="${FILEHUB_DATA:-${APP_DIR}/data}"
LOG_DIR="${FILEHUB_LOG:-${APP_DIR}/logs}"
CONSOLE_LOG="${LOG_DIR}/console.log"

if [[ ! -x "$BIN" ]]; then
  echo "未找到可执行文件 ${BIN}，请先执行：chmod +x ${BIN}" >&2
  exit 1
fi

if [[ -f "$PID_FILE" ]]; then
  OLD_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [[ -n "${OLD_PID}" ]] && kill -0 "${OLD_PID}" 2>/dev/null; then
    echo "FileHub 已在运行，PID ${OLD_PID}，如需重启请先执行 ./stop.sh"
    exit 0
  fi
  rm -f "$PID_FILE"
fi

mkdir -p "$DATA_DIR" "$LOG_DIR"

nohup "$BIN" -addr "$ADDR" -data "$DATA_DIR" -log "$LOG_DIR" >>"$CONSOLE_LOG" 2>&1 &
NEW_PID=$!
echo "$NEW_PID" >"$PID_FILE"

sleep 1
if kill -0 "$NEW_PID" 2>/dev/null; then
  echo "FileHub 已启动，PID ${NEW_PID}"
  echo "监听地址：${ADDR}（访问 http://<服务器IP>:${ADDR##*:}）"
  echo "数据目录：${DATA_DIR}"
  echo "日志目录：${LOG_DIR}"
  echo "控制台日志：${CONSOLE_LOG}"
else
  echo "启动失败，请查看 ${CONSOLE_LOG}" >&2
  rm -f "$PID_FILE"
  exit 1
fi
