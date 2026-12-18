#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
# Load the same configuration used by the existing monitoring launcher.
if [[ -f .env ]]; then
  set -a
  source ./.env
  set +a
fi
PY_AGENT="${AGENT_PYTHON:-.agent-venv/bin/python}"
if [[ ! -x "$PY_AGENT" ]] || ! "$PY_AGENT" -B -c 'import langgraph, mcp, a2a, uvicorn' 2>/dev/null; then
  echo 'Agent 依赖尚未安装，请参照 agent/README.md。' >&2
  exit 1
fi

export MONITOR_AGENT_ENABLED=1
export MONITOR_BACKEND_ONLY=1
export PYTHONDONTWRITEBYTECODE=1
export MONITOR_API_URL="${MONITOR_API_URL:-http://127.0.0.1:${PORT:-8000}}"
export MONITOR_MCP_URL="http://127.0.0.1:${AGENT_MCP_PORT:-8001}/mcp"
export MONITOR_A2A_URL="http://127.0.0.1:${AGENT_A2A_PORT:-8002}"

# Validate all listeners before opening any camera or model.
"$PY_AGENT" - <<'PY'
import os
import socket
listeners = [(os.environ.get('HOST', '0.0.0.0'), int(os.environ.get('PORT', '8000'))),
             ('127.0.0.1', int(os.environ.get('AGENT_MCP_PORT', '8001'))),
             ('127.0.0.1', int(os.environ.get('AGENT_A2A_PORT', '8002')))]
if len({port for _, port in listeners}) != len(listeners):
    raise SystemExit('监控、MCP 和 A2A 必须使用不同的端口。')
for host, port in listeners:
    try:
        family = socket.AF_INET6 if ':' in host else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
    except OSError as exc:
        raise SystemExit(f'启动前检查失败：{host}:{port} 不可用（{exc.strerror}）。请先关闭已运行的实例。')
PY

pids=()
if [[ -z "${MONITOR_REVIEW_TOKEN:-}" ]]; then
  export MONITOR_REVIEW_TOKEN
  MONITOR_REVIEW_TOKEN=$("$PY_AGENT" - <<'PY'
import os
import secrets
from pathlib import Path
path = Path("data/.review-token")
path.parent.mkdir(parents=True, exist_ok=True)
try:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
except FileExistsError:
    pass
else:
    with os.fdopen(fd, "w") as file:
        file.write(secrets.token_hex(24))
os.chmod(path, 0o600)
value = path.read_text().strip()
if not value or not value.isascii() or any(c.isspace() for c in value):
    raise SystemExit("data/.review-token 内容无效，请设置 MONITOR_REVIEW_TOKEN。")
print(value)
PY
)
  echo "复核密钥保存在项目 data/.review-token，仅当前用户可读取。"
fi

cleanup() {
  trap - EXIT INT TERM
  for pid in "${pids[@]}"; do
    kill "$pid" 2>/dev/null || true
  done
  # A browser may keep SSE requests open. Give graceful shutdown a bounded
  # window, then stop only the child processes launched by this script.
  for ((attempt=0; attempt<60; attempt++)); do
    alive=0
    for pid in "${pids[@]}"; do
      if kill -0 "$pid" 2>/dev/null; then alive=1; fi
    done
    [[ "$alive" = "1" ]] || break
    sleep 0.2
  done
  for pid in "${pids[@]}"; do
    if kill -0 "$pid" 2>/dev/null; then
      kill -KILL "$pid" 2>/dev/null || true
    fi
  done
  wait || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ "${MONITOR_LOCAL_LLM:-0}" = "1" ]]; then
  if ! "$PY_AGENT" - <<'PY'
import json
import urllib.request
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open("http://127.0.0.1:11434/health", timeout=1) as response:
        json.load(response)
except Exception:
    raise SystemExit(1)
PY
  then
    if [[ ! -x .local-llm/llama/llama-server || ! -s models/qwen2.5-1.5b-q4.gguf ]]; then
      echo "本地 LLM 运行程序或模型缺失，Agent 将使用规则研判，页面显示 LLM 未配置。" >&2
      unset MONITOR_LLM_URL MONITOR_LLM_MODEL
    else
      .local-llm/llama/llama-server \
      --model "$PWD/models/qwen2.5-1.5b-q4.gguf" --alias qwen2.5:1.5b \
      --host 127.0.0.1 --port 11434 --n-gpu-layers 0 --threads 4 --threads-batch 4 \
      --batch-size 256 --ubatch-size 128 --ctx-size 4096 --parallel 1 --cache-ram 0 \
      > "$PWD/data/llm.log" 2>&1 &
      pids+=("$!")
      if ! "$PY_AGENT" - <<'PY'
import json
import time
import urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
for _ in range(60):
    try:
        with opener.open("http://127.0.0.1:11434/health", timeout=1) as response:
            if json.load(response).get("status") == "ok":
                print("本地 LLM 已就绪，接入 Agent。")
                break
    except Exception:
        pass
    time.sleep(0.5)
else:
    raise SystemExit(1)
PY
      then
        echo "本地 LLM 尚未就绪，Agent 将保留规则降级能力，详情见 data/llm.log。" >&2
      fi
    fi
  fi
fi

source ./agent/local-vision.sh

"$PY_AGENT" -m uvicorn agent.device_service:app --host 127.0.0.1 --port "${AGENT_A2A_PORT:-8002}" &
pids+=("$!")
service_pids=("$!")
"$PY_AGENT" -m uvicorn agent.service:app --host 127.0.0.1 --port "${AGENT_MCP_PORT:-8001}" &
pids+=("$!")
service_pids+=("$!")
./run.sh &
monitor_pid=$!
pids+=("$monitor_pid")
service_pids+=("$monitor_pid")
wait -n "${service_pids[@]}"
