# Sourced by run-with-agent.sh; model PID joins the same shutdown group.
if [[ "${MONITOR_LOCAL_VISION:-0}" = "1" ]]; then
  vision_model="$PWD/models/vision/SmolVLM-500M-Instruct-Q8_0.gguf"
  vision_projector="$PWD/models/vision/mmproj-SmolVLM-500M-Instruct-Q8_0.gguf"
  if [[ ! -x .local-llm/llama/llama-server || ! -s "$vision_model" || ! -s "$vision_projector" ]]; then
    echo '视觉模型缺失，Agent 使用规则与文本复核；运行 .agent-venv/bin/python agent/install-vision.py 安装。' >&2
    unset MONITOR_VISION_URL MONITOR_VISION_MODEL
  elif "$PY_AGENT" - <<'PY'
import json,urllib.request
try:
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open('http://127.0.0.1:11435/v1/models',timeout=1) as r:
        assert any(m['id']=='smolvlm:500m' for m in json.load(r)['data'])
except Exception:raise SystemExit(1)
PY
  then
    echo '本地视觉模型已就绪。'
  else
    "$PY_AGENT" - <<'PY'
import socket
with socket.socket() as s:
    s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
    try:s.bind(('127.0.0.1',11435))
    except OSError:raise SystemExit('视觉端口 11435 被其他服务占用，请先检查。')
PY
    .local-llm/llama/llama-server --model "$vision_model" --mmproj "$vision_projector" \
      --alias smolvlm:500m --host 127.0.0.1 --port 11435 --n-gpu-layers 0 \
      --no-mmproj-offload --threads 4 --threads-batch 4 --ctx-size 2048 \
      --batch-size 256 --ubatch-size 128 --parallel 1 --cache-ram 0 > data/vision.log 2>&1 &
    pids+=("$!")
    if ! "$PY_AGENT" - <<'PY'
import json,time,urllib.request
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
for _ in range(60):
    try:
        with opener.open('http://127.0.0.1:11435/health',timeout=1) as r:
            if json.load(r).get('status')=='ok':break
    except Exception:pass
    time.sleep(.5)
else:raise SystemExit(1)
print('本地视觉模型已加载，将在事件发生时读取实际画面。')
PY
    then
      echo '视觉服务尚未就绪，保留规则降级；详情见 data/vision.log。' >&2
    fi
  fi
fi
