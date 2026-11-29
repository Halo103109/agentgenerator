#!/usr/bin/env bash
# agentgenerator 装配工作台一键启动脚本
# 用法：./start.sh [选项 | stop | status | logs]

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

DATA_DIR="$ROOT_DIR/.agentgenerator"
PID_FILE="$DATA_DIR/server.pid"
LOG_FILE="$DATA_DIR/server.log"

usage() {
  cat <<'EOF'
agentgenerator 服务启动脚本

用法:
  ./start.sh [选项]          前台启动工作台服务（默认 127.0.0.1:8800，Ctrl+C 停止）
  ./start.sh -d [选项]       后台守护模式启动（日志写入 .agentgenerator/server.log）
  ./start.sh stop            停止后台运行的服务
  ./start.sh status          查看服务运行状态
  ./start.sh logs            实时查看后台服务日志

常用选项:
  -d, --daemon               后台启动并等待服务就绪
  -b, --build                启动前重新构建前端静态资源（frontend/ -> web_dist/）
  -p, --port <PORT>          指定工作台监听端口（覆盖 .env 中的 API_PORT，默认 8800）
      --host <HOST>          指定监听地址（覆盖 .env 中的 API_HOST，默认 127.0.0.1）
  -h, --help                 显示本帮助信息

示例:
  ./start.sh                 # 直接前台启动
  ./start.sh -d              # 后台启动
  ./start.sh -b              # 重新构建前端后前台启动
  ./start.sh -p 8801 -d      # 指定 8801 端口后台启动
  ./start.sh stop            # 停止后台服务
EOF
}

find_python() {
  if [[ -n "${PYTHON:-}" && -x "${PYTHON:-}" ]]; then
    echo "$PYTHON"
  elif [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
    echo "$ROOT_DIR/.venv/bin/python"
  elif [[ -x "$ROOT_DIR/.venv/Scripts/python.exe" ]]; then
    echo "$ROOT_DIR/.venv/Scripts/python.exe"
  elif command -v python3 >/dev/null 2>&1; then
    command -v python3
  elif command -v python >/dev/null 2>&1; then
    command -v python
  else
    echo ""
  fi
}

is_our_pid() {
  local pid="$1"
  [[ -n "$pid" ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  local cmd
  cmd="$(ps -p "$pid" -o args= 2>/dev/null || true)"
  [[ "$cmd" == *"agentgenerator.api"* ]]
}

read_pid() {
  [[ -f "$PID_FILE" ]] || return 1
  local pid
  pid="$(tr -d '[:space:]' < "$PID_FILE")"
  is_our_pid "$pid" || return 1
  echo "$pid"
}

cmd_stop() {
  local pid
  if ! pid="$(read_pid)"; then
    rm -f "$PID_FILE"
    echo "服务未在后台运行。"
    return 0
  fi
  echo "正在停止 agentgenerator 服务（PID: $pid）..."
  kill -TERM "$pid" 2>/dev/null || true
  for _ in $(seq 1 30); do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$PID_FILE"
      echo "服务已停止。"
      return 0
    fi
    sleep 0.2
  done
  echo "进程未及时退出，强制结束（PID: $pid）..."
  kill -KILL "$pid" 2>/dev/null || true
  rm -f "$PID_FILE"
  echo "服务已停止。"
}

cmd_status() {
  local pid
  if pid="$(read_pid)"; then
    echo "agentgenerator 服务运行中（PID: $pid）"
    echo "日志文件: $LOG_FILE"
    return 0
  else
    rm -f "$PID_FILE"
    echo "agentgenerator 后台服务未运行。"
    return 1
  fi
}

cmd_logs() {
  if [[ ! -f "$LOG_FILE" ]]; then
    echo "暂无日志文件：$LOG_FILE（请先使用 ./start.sh -d 启动后台服务）"
    return 1
  fi
  exec tail -f "$LOG_FILE"
}

build_frontend() {
  if ! command -v npm >/dev/null 2>&1; then
    echo "错误：未检测到 npm，无法构建前端。请安装 Node.js 18+ 后重试。" >&2
    exit 1
  fi
  echo "正在构建前端静态资源..."
  (
    cd "$ROOT_DIR/frontend"
    if [[ ! -d node_modules ]]; then
      npm install
    fi
    npm run build
  )
}

# 解析子命令与选项
DAEMON=false
FORCE_BUILD=false
OVERRIDE_HOST=""
OVERRIDE_PORT=""

case "${1:-}" in
  stop)
    cmd_stop
    exit 0
    ;;
  status)
    cmd_status
    exit $?
    ;;
  logs)
    cmd_logs
    exit $?
    ;;
esac

while [[ $# -gt 0 ]]; do
  case "$1" in
    -d|--daemon)
      DAEMON=true
      shift
      ;;
    -b|--build)
      FORCE_BUILD=true
      shift
      ;;
    -p|--port)
      [[ $# -ge 2 ]] || { echo "错误：$1 需要一个端口号参数。" >&2; exit 2; }
      OVERRIDE_PORT="$2"
      shift 2
      ;;
    --host)
      [[ $# -ge 2 ]] || { echo "错误：$1 需要一个主机地址参数。" >&2; exit 2; }
      OVERRIDE_HOST="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数：$1" >&2
      echo "使用 ./start.sh --help 查看帮助。" >&2
      exit 2
      ;;
  esac
done

PYTHON="$(find_python)"
if [[ -z "$PYTHON" ]]; then
  echo "错误：未找到 Python 解释器。请先安装 Python 3.11+ 并创建虚拟环境：" >&2
  echo "  python3 -m venv .venv && .venv/bin/pip install -e \".[dev]\"" >&2
  exit 1
fi

export PYTHONPATH="$ROOT_DIR/src${PYTHONPATH:+:$PYTHONPATH}"
[[ -n "$OVERRIDE_HOST" ]] && export API_HOST="$OVERRIDE_HOST"
[[ -n "$OVERRIDE_PORT" ]] && export API_PORT="$OVERRIDE_PORT"

# 检查依赖是否就绪
if ! "$PYTHON" -c "import fastapi, uvicorn, pydantic_settings" >/dev/null 2>&1; then
  echo "错误：当前 Python 环境（$PYTHON）缺少运行依赖。" >&2
  echo "请先安装依赖：" >&2
  echo "  $PYTHON -m pip install -e \".[dev]\"" >&2
  exit 1
fi

# 首次无静态包或指定 --build 时自动构建前端
if [[ "$FORCE_BUILD" == true || ! -f "$ROOT_DIR/src/agentgenerator/web_dist/index.html" ]]; then
  build_frontend
fi

# 未配置 .env 时给出温和提示（不阻塞启动，也不输出任何密钥内容）
if [[ ! -f "$ROOT_DIR/.env" ]]; then
  echo "提示：未检测到 .env 文件（可复制 .env.example 为 .env 配置大模型；不配置也可体验导入、缺口体检与试调）。"
fi

# 读取最终生效的 host / port 并检查端口占用
read -r EFF_HOST EFF_PORT < <("$PYTHON" -c "
from agentgenerator.config import get_settings
s = get_settings()
print(s.api_host, s.api_port)
")

CHECK_HOST="$EFF_HOST"
if [[ "$CHECK_HOST" == "0.0.0.0" || "$CHECK_HOST" == "::" ]]; then
  CHECK_HOST="127.0.0.1"
fi
URL_HOST="$CHECK_HOST"
if [[ "$URL_HOST" == *:* ]]; then
  URL_HOST="[$URL_HOST]"
fi

if "$PYTHON" -c "
import socket, sys
try:
    with socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=0.5):
        sys.exit(0)
except OSError:
    sys.exit(1)
" "$CHECK_HOST" "$EFF_PORT"; then
  echo "错误：端口 ${EFF_HOST}:${EFF_PORT} 已被占用。" >&2
  if read_pid >/dev/null 2>&1; then
    echo "检测到后台服务已在运行，可先执行 ./start.sh stop 停止后再启动。" >&2
  else
    echo "请关闭占用该端口的程序，或改用其他端口，例如：./start.sh --port $((EFF_PORT + 1))" >&2
  fi
  exit 1
fi

mkdir -p "$DATA_DIR"

if [[ "$DAEMON" == true ]]; then
  nohup "$PYTHON" -m agentgenerator.api >"$LOG_FILE" 2>&1 &
  PID=$!
  echo "$PID" >"$PID_FILE"

  # 等待服务健康检查通过（最多 15 秒）
  READY=false
  for _ in $(seq 1 50); do
    if ! kill -0 "$PID" 2>/dev/null; then
      break
    fi
    if "$PYTHON" -c "
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=1) as r:
        sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
" "http://${URL_HOST}:${EFF_PORT}/api/health"; then
      READY=true
      break
    fi
    sleep 0.3
  done

  if [[ "$READY" == true ]]; then
    echo "agentgenerator 装配工作台已在后台启动（PID: $PID）"
    echo "  工作台页面：http://${URL_HOST}:${EFF_PORT}/"
    echo "  接口文档：  http://${URL_HOST}:${EFF_PORT}/docs"
    echo "  日志文件：  $LOG_FILE"
    echo "  停止服务：  ./start.sh stop"
    exit 0
  else
    echo "错误：服务启动失败或超时，最近日志如下：" >&2
    tail -n 30 "$LOG_FILE" >&2 || true
    kill -TERM "$PID" 2>/dev/null || true
    rm -f "$PID_FILE"
    exit 1
  fi
else
  exec "$PYTHON" -m agentgenerator.api
fi
