#!/usr/bin/env bash
set -euo pipefail

# ============================================================
#  AIStock4A 后台服务管理脚本
#  默认直接执行重启：./restart.sh
#  可选子命令：      ./restart.sh [restart|start|stop|status|logs]
# ============================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

HOST="${AISTOCK_HOST:-0.0.0.0}"
PORT="${AISTOCK_PORT:-58000}"
VPY="$SCRIPT_DIR/.venv/bin/python"
PID_FILE="$SCRIPT_DIR/.aistock.pid"
LOG_FILE="$SCRIPT_DIR/start.log"

find_pids() {
  local pids=""
  if [ -f "$PID_FILE" ]; then
    local p
    p="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then
      pids="$p"
    fi
  fi
  # 兜底查找占用该端口的 uvicorn 进程
  local extra
  extra="$(pgrep -f "uvicorn main:app.*--port ${PORT}" 2>/dev/null || true)"
  for p in $extra; do
    case " $pids " in
      *" $p "*) ;;
      *) pids="${pids:+$pids }$p" ;;
    esac
  done
  echo "$pids"
}

do_stop() {
  local pids
  pids="$(find_pids)"
  if [ -z "$pids" ]; then
    rm -f "$PID_FILE"
    echo "[STOP] 当前没有运行中的服务 (port $PORT)"
    return 0
  fi

  echo "[STOP] 正在停止进程: $pids"
  kill $pids 2>/dev/null || true

  for _ in $(seq 1 20); do
    local alive=""
    for p in $pids; do
      if kill -0 "$p" 2>/dev/null; then
        alive="$alive $p"
      fi
    done
    if [ -z "$alive" ]; then
      rm -f "$PID_FILE"
      echo "[STOP] 已停止"
      return 0
    fi
    sleep 0.25
  done

  echo "[STOP] 进程未响应 SIGTERM，强制结束: $pids"
  kill -9 $pids 2>/dev/null || true
  rm -f "$PID_FILE"
}

do_start() {
  if [ ! -x "$VPY" ]; then
    echo "[错误] 未找到虚拟环境 Python: $VPY（请先运行一次 ./start.sh 初始化）"
    exit 1
  fi

  local running
  running="$(find_pids)"
  if [ -n "$running" ]; then
    echo "[START] 服务已在运行中 (PID: $running, port $PORT)"
    return 0
  fi

  : > "$LOG_FILE"
  export PYTHONUNBUFFERED=1
  nohup "$VPY" -m uvicorn main:app --host "$HOST" --port "$PORT" --app-dir backend >> "$LOG_FILE" 2>&1 < /dev/null &
  local new_pid=$!
  echo "$new_pid" > "$PID_FILE"

  echo -n "[START] 正在启动 (PID: $new_pid, port $PORT)..."
  for _ in $(seq 1 40); do
    if ! kill -0 "$new_pid" 2>/dev/null; then
      echo " 失败！"
      echo "---- 最近日志 ($LOG_FILE) ----"
      tail -n 30 "$LOG_FILE" || true
      rm -f "$PID_FILE"
      exit 1
    fi
    if "$VPY" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT}/api/health', timeout=1)" >/dev/null 2>&1; then
      echo " 就绪！"
      echo "  主看板:     http://127.0.0.1:${PORT}/static/index.html"
      echo "  战略看板:   http://127.0.0.1:${PORT}/static/topdown.html"
      echo "  日志文件:   $LOG_FILE"
      echo "---- 启动日志 ----"
      grep -E "Uvicorn running|hourly-macro-watch|STORAGE_READ" "$LOG_FILE" || tail -n 8 "$LOG_FILE"
      return 0
    fi
    sleep 0.25
  done

  echo " 超时（进程仍在运行 PID: $new_pid，请查看 $LOG_FILE）"
  tail -n 20 "$LOG_FILE" || true
}

do_status() {
  local pids
  pids="$(find_pids)"
  if [ -n "$pids" ]; then
    echo "[STATUS] 运行中 | PID: $pids | 端口: $PORT | 日志: $LOG_FILE"
  else
    echo "[STATUS] 未运行 (port $PORT)"
  fi
}

do_logs() {
  if [ ! -f "$LOG_FILE" ]; then
    echo "[LOGS] 暂无日志文件: $LOG_FILE"
    exit 0
  fi
  tail -n 50 -f "$LOG_FILE"
}

CMD="${1:-restart}"
case "$CMD" in
  restart)
    do_stop
    do_start
    ;;
  start)
    do_start
    ;;
  stop)
    do_stop
    ;;
  status)
    do_status
    ;;
  logs)
    do_logs
    ;;
  *)
    echo "用法: $0 {restart|start|stop|status|logs}"
    exit 1
    ;;
esac