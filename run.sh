#!/usr/bin/env bash
# 启动多路实时安防监控（前端 + 后端一体，浏览器打开 http://localhost:8000）
# pkill -9 -f "app.py"
#ps aux | grep -E "ffmpeg|python.*app.py"
# bash run.sh
#一次停止整套服务
#cd /home/ydc/Documents/Trae-CN/temp_20261117_01/security-monitor
# bash stop.sh
set -e
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT/backend"

# 告警推送等敏感配置放在项目根目录的 .env（已被打包排除，不会跟着 zip 发出去）
if [ -f "$ROOT/.env" ]; then
  set -a
  . "$ROOT/.env"
  set +a
fi

if [ "${MONITOR_BACKEND_ONLY:-0}" != "1" ] && [ "${MONITOR_AGENT_ENABLED:-1}" != "0" ]; then
  exec bash "$ROOT/run-with-agent.sh"
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "未找到 ffmpeg，请先安装（Ubuntu: sudo apt install -y ffmpeg / macOS: brew install ffmpeg）"
  exit 1
fi

# 自动找一个装好依赖的 Python：项目自带虚拟环境优先，其次常见 venv/conda 环境，
# 最后才用 PATH 里的 python3（避免指向系统 Python 导致“缺少依赖”）
find_python() {
  local cands=()
  [ -n "${PYTHON:-}" ] && cands+=("$PYTHON")
  cands+=(
    "$PWD/../.venv/bin/python"
    "$PWD/.venv/bin/python"
    "$PWD/venv/bin/python"
    "$HOME/Desktop/11/venv/bin/python"
    "$(command -v python3 || true)"
    "$(command -v python || true)"
  )
  local p
  while IFS= read -r p; do cands+=("$p"); done < <(
    ls -d "$HOME"/Desktop/*/venv/bin/python 2>/dev/null || true
    ls -d "$HOME"/Desktop/*/.venv/bin/python 2>/dev/null || true
    ls -d "$HOME"/miniconda3/envs/*/bin/python 2>/dev/null || true
    ls -d "$HOME"/anaconda3/envs/*/bin/python 2>/dev/null || true
  )
  for p in "${cands[@]}"; do
    [ -n "$p" ] && [ -x "$p" ] || continue
    if "$p" -B -c "from torch_runtime import load_torch; load_torch(); import fastapi, uvicorn, cv2, ultralytics" >/dev/null 2>&1; then
      echo "$p"
      return 0
    fi
  done
  return 1
}

PY=$(find_python || true)
if [ -z "$PY" ]; then
  echo "没有找到装好依赖的 Python。请任选一种方式："
  echo "  1) 安装依赖：python3 -m pip install -r backend/requirements.txt"
  echo "  2) 指定解释器：PYTHON=/path/to/venv/bin/python ./run.sh"
  exit 1
fi
echo "使用 Python: $PY"
# Report a busy monitor port before opening cameras.
"$PY" -B - <<'PY'
import os
import socket
host, port = os.environ.get('HOST', '0.0.0.0'), int(os.environ.get('PORT', '8000'))
try:
    with socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
except OSError:
    raise SystemExit(f'监控端口 {port} 已被占用，请先停止原有实例再启动。')
PY
exec "$PY" app.py
