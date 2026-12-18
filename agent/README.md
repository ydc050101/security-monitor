# 安防 Agent

实时检测通过现有 FastAPI、FFmpeg 和 YOLO 运行。启用 Agent 后，监控进程将新告警及截图和录像状态写入 SQLite。LangGraph 主 Agent 从同一个库领取任务，调用 MCP 查询证据，通过 A2A 查询检测子 Agent。当录像缺失、检测源异常或使用抓拍时，主 Agent 再委托视频流 Agent 查询设备当前状态。事件等待值班员复核，复核提交后恢复图并归档。告警、回放和训练候选也可分别作为 A2A 任务查询。

## 安装与启动

在项目根目录执行，首次部署选择 Python 3.12 或较新版本。

```bash
uv venv --python 3.12 .agent-venv
uv pip install --python .agent-venv/bin/python -r agent/requirements.txt
bash run.sh
```

访问 [监控页面](http://127.0.0.1:8000/)，从“告警”打开事件的分析与复核。默认 `bash run.sh` 启动监控、LangGraph/MCP 和五个 A2A 子 Agent。`MONITOR_AGENT_ENABLED=0 bash run.sh` 可单独启动监控。联合启动沿用监控的摄像头、模型和告警邮件配置，端口也沿用 `PORT`。如果监控已经在运行，需要通过现有运维方式安排切换，确保同一时间只有一个监控实例连接同一批摄像头和写入同一个事件库。

在项目使用的 `.env` 或启动环境中设置以下可选项。给复核密钥使用随机 ASCII 字符串，例如用 `openssl rand -hex 24` 生成。复核接口校验 Bearer 密钥，记录所配置的值班角色和复核时间，单密钥适合单一班组，个人审计可对接现有账号系统。

| 配置 | 用途 |
|---|---|
| `MONITOR_REVIEW_TOKEN` | 值班员提交复核使用的密钥。联合启动未设置时自动生成并保存在 `data/.review-token`，文件权限 600 |
| `MONITOR_REVIEW_OPERATOR` | 对应值班角色，默认“值班员” |
| `MONITOR_EVENT_DB` | 事件库路径，默认项目的 `data/monitor-events.sqlite3`。自定义时使用绝对路径 |
| `MONITOR_LLM_URL` | 可选的 OpenAI 兼容 Chat Completions 完整地址，例如本地 `http://127.0.0.1:11434/v1/chat/completions` |
| `MONITOR_LLM_MODEL`、`MONITOR_LLM_KEY` | 模型名称及可选 API 密钥 |
| `AGENT_MCP_PORT`、`AGENT_A2A_PORT` | 本机服务端口，默认 8001、8002 |
| `MONITOR_API_URL` | Agent 调用的监控 HTTP 地址，默认本机的监控端口 |

默认使用规则生成摘要，配置模型后，模型只补充复核建议。模型输入包括事件类型、持续时间、证据状态和诊断结果。复核结论需要人工提交。录像完成后开始分析，最长等待 50 秒。流程进度和人工复核可跨进程重启恢复。告警数据库记录保留，最近 200 条只限制内存展示，截图和录像不因列表滚出而删除。启用前的截图和录像仍可按已有链接打开，只有启用后的告警才有完整事件记录。持久化时备份事件库以及同目录下的 `.graph.sqlite3` 检查点库；应使用 SQLite 的在线备份方式，或停机后备份。

## 接口

- MCP Streamable HTTP 使用 `http://127.0.0.1:8001/mcp`。工具有 `list_cameras`、`get_camera_status`、`list_alerts`、`get_alert_detail`、`get_alert_report` 和 `list_training_candidates`。报表工具接受 Unix 秒的半开时间区间，按摄像头、事件和复核结论统计。
- A2A 0.3 的五张 Agent Card 同在端口 8002，在下表的路径后加 `/.well-known/agent-card.json`。通过 JSON-RPC 发送含 DataPart 的消息，例如 `{"skill":"diagnose_camera","camera_id":"cam-01"}`。A2A 任务做短时查询，任务状态存于进程内，主流程拿到的检测核对和设备诊断产物随事件保存。
- MCP 和 A2A 启动时监听本机。跨主机接入时需要部署带身份验证的入口。网页跨主机使用时，请通过 HTTPS 传输复核密钥。

| 子 Agent | 路径 | 技能 | 入参 |
|---|---|---|---|
| 视频流 | 根路径 | `diagnose_camera` | `camera_id` |
| 检测 | `/detection` | `inspect_detection` | `event_id` |
| 告警 | `/alerts` | `inspect_alert` | `event_id` |
| 回放与复核回流 | `/feedback` | `get_feedback` | `event_id` |
| 训练样本 | `/training` | `prepare_retraining` | `event_id` 或可选 `camera_id`、`limit` |

训练候选来自已人工确认或驳回且仍有截图或录像的告警。结果保存的是事件、复核结论和证据引用，并标记为待标注。训练还需要完成数据标注、独立验证和模型发布。

复核后，LangGraph 继续委托告警、回放与复核回流、训练样本 Agent，将任务产物写回事件的 handoffs 字段。已确认或驳回且有证据的事件生成待标注候选。网页顶栏显示 Agent 就绪或离线状态。

## Agent 协作中心（2026-12-01）

监控页面摄像头网格下方提供“Agent 协作中心”。上方六张阶段卡片展示视频感知、事件研判、告警处置、任务协作、证据回流与训练准备的状态；下方左侧为事件队列，右侧为所选事件的 LLM 摘要、复核状态和执行时间线。点击阶段可筛选，再次点击或点击“全部阶段”取消筛选。选择事件或筛选阶段后固定当前事件；“跟随最新”可恢复自动切换。支持摄像头筛选、暂停展示、收起及查看重训请求。点击“证据与复核”打开原复核弹窗。统计仅针对已加载的执行记录。

执行路径：检测候选写入 → MCP 收集证据 → A2A 检测核对 → 必要时 A2A 视频源诊断 → LangGraph 规则/可选 LLM 分析 → A2A 告警核对 → A2A 回流保存 → 等待人工复核。复核后恢复执行，再次核对告警、回流复核结果，经训练 Agent 筛选生成重训请求。现有检测告警与通知由监控后端产生；“告警核对”不代表重新发送通知。

记录存入事件库的 `agent_flow` 表，通过 SSE 每秒读取新日志推送，支持 `Last-Event-ID` 重连续传。初次连接显示最近 100 条，浏览器保留最近 300 条，完整历史仍在 SQLite 中。旧事件不补写虚构阶段日志，升级后继续发生的处理会产生记录。A2A 不可用、LLM 降级和证据缺失显示实际状态。

反馈 Agent 通过 MCP `save_feedback` 保存证据引用与复核状态到 `agent_feedback`；训练 Agent 通过 `create_retraining_request` 为已确认或驳回、有证据且已回流的事件保存一条幂等请求到 `retraining_requests`，状态为 `pending_annotation`。证据不足不生成请求。证据不因超过 200 条自动删除；显式证据过期操作会将请求改为 `evidence_expired`，需要补充样本。请求并不启动训练，实际训练需要先标注、准备数据集、独立验证及模型发布流程。

新增接口：

- `GET /api/agent/flow`：最近执行记录，可带 `after`、`event_id`、`limit`。
- `GET /api/agent/flow/stream`：浏览器 SSE 实时订阅，支持 `Last-Event-ID`。
- `GET /api/agent/events/{event_id}`：单事件详情，隐藏复核人和备注。
- `GET /api/agent/retraining-requests`：持久化重训请求。
- MCP 新增 `save_feedback`、`create_retraining_request`、`list_retraining_requests`、`get_agent_flow`。现有 A2A 技能入口保持一致。

`bash run.sh` 默认联合启动监控和 Agent。若端口已占用，脚本在打开摄像头前退出并提示。先在原启动终端按 Ctrl+C 停止原实例，再运行启动命令。MCP/A2A 与监控中的任一必要服务退出，联合启动会清理其余本次启动的服务；可选 LLM 失败则按接口错误降级处理。

验证命令（项目根目录）：

```bash
.agent-venv/bin/python -B -m unittest discover -s agent/tests -v
.agent-venv/bin/python -B -m agent.tests.protocol_smoke
```

协议联调使用独立临时 SQLite 库、测试事件和本机端口，不连接摄像头、不加载检测模型、不发送邮件。验证真实 MCP HTTP、五张 A2A Agent Card 与任务产物、人工复核中断恢复、SSE 游标续传、幂等重训请求及重建服务后的 SQLite 检查点恢复。可加 `--serve` 保留测试页面用于浏览器检查，退出用 Ctrl+C。测试数据不代表现场检测效果。

## 本地 LLM（2026-12-01 已完成部署与真实调用验证）

本机使用 Qwen2.5 1.5B Instruct Q4_K_M，通过 llama.cpp b12887 提供本地 OpenAI 兼容接口。运行程序为 `.local-llm/llama/llama-server`，模型为 `models/qwen2.5-1.5b-q4.gguf`。两项文件均已按上游 SHA-256 校验，来源及摘要分别保存在 `.local-llm/llama/runtime-manifest.json` 和 `models/qwen2.5-1.5b-q4.manifest.json`。

模型来源：[Qwen 官方 GGUF 仓库](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF)。下载使用 Qwen 的 ModelScope 仓库续传，最终文件与 Hugging Face 官方固定版本 `91cad51170dc346986eccefdc2dd33a9da36ead9` 的 SHA-256 完全一致。运行程序来源：[llama.cpp b12887](https://github.com/ggml-org/llama.cpp/releases/tag/b12887)。

本地配置已写入项目 `.env`：

```dotenv
MONITOR_LOCAL_LLM=1
MONITOR_LLM_URL=http://127.0.0.1:11434/v1/chat/completions
MONITOR_LLM_MODEL=qwen2.5:1.5b
MONITOR_LLM_TIMEOUT=60
MONITOR_LLM_SELF_TEST=1
```

CPU 生成和提示处理均使用 4 个线程，GPU 层数为 0，上下文 4096 tokens，单次最多输出 768 tokens，单并发处理。此设置旨在减少与摄像头 GPU 检测争用资源；没有做系统负载下的正式性能基准。

运行 `bash run.sh` 会联合启动监控、MCP/LangGraph、五个 A2A Agent 和本地模型服务。模型只监听本机 11434。启动时等待模型健康检查，再启动 Agent。Agent 使用明确标记的合成事实进行真实模型自检，不创建告警、不通知、不写入现场事件库。`/api/agent/status` 中 `llm.last_call.purpose` 区分 `startup_self_test` 与真实事件 `event`。页面顶栏显示 LLM 待调用、已响应或调用失败。

已验证独立模型自检和生产 Agent 对已有真实事件的调用：示例事件返回有效中文摘要、`incomplete` 证据判断及复核建议，结果随事件保存，状态为待人工复核。单次自检约 3 秒、示例事件约 4.9 秒，仅用于说明调用已成功，不代表吞吐或准确率基准。

文本模型接收事件类型、岗位、持续时间、触发阈值、证据可用性、YOLO 人员框、视觉模型观察及工具返回结果。实际 JPEG 仅发送至视觉模型；文本模型通过观察结果参与研判。摄像头账号不进入提示词，最终结论仍需人工提交。

超时、连接失败、输出格式无效会回退规则提示，错误类型与耗时随事件保存。模型或运行程序缺失时联合启动会提示并以规则研判继续运行。模型运行日志为 `data/llm.log`，联合启动日志为 `data/agent-launcher.log`。

## 停止服务与页面离线状态

前台执行 `bash run.sh` 后，可在该终端按 Ctrl+C 退出。若实例由后台启动，或需要确认整套服务均已停止，在项目根目录执行 `bash stop.sh`。该脚本根据本项目目录和进程身份匹配监控、MCP、A2A、本地模型及子进程，不按端口或通用 Python 进程名停止其他项目。

浏览器中已加载的 HTML 页面不会随 Python 进程退出自动关闭。页面每三秒检查连接，单次检查最多三秒；断线后显示“后端已断开”，隐藏旧视频、暂停流重试与解码，将 Agent、ReID 标记为历史记录，并停止显示实时活跃状态。后端重新启动后自动连接。彻底停止浏览器中的页面计时与连接检查，可关闭该标签页。


## 视觉感知与模型工具决策（2026-12-01）

现有视频取流和 YOLO 持续检测保持原有职责。检测产生候选事件后，LangGraph 自动执行：

```text
MCP 读取事件和设备状态 → A2A 检测核对与必要的设备诊断
→ MCP 获取告警截图 / 录像关键帧 → 本地视觉模型实际读图
→ Qwen 结合 YOLO 和视觉观察生成结构化建议、选择工具
→ MCP 执行最多三个不同工具 → 结合真实工具结果再次研判
→ A2A 告警核对 / 证据回流 → 等待人工复核 → 训练候选筛选
```

本地视觉模型为 SmolVLM-500M-Instruct Q8_0，模型与视觉 projector 共约 546 MB（十进制）。来源是 [ggml-org 官方 GGUF 仓库](https://huggingface.co/ggml-org/SmolVLM-500M-Instruct-GGUF)，固定版本和两个文件的 SHA256 保存在 `models/vision/manifest.json`。通过现有 llama.cpp 的 `--mmproj` 和 OpenAI 兼容图片消息接入，参见 [llama.cpp 多模态文档](https://github.com/ggml-org/llama.cpp/blob/master/docs/multimodal.md)。权重可用以下命令重新安装；完整校验后才替换正式文件：

```bash
.agent-venv/bin/python agent/install-vision.py
```

项目 `.env` 已配置：

```dotenv
MONITOR_LOCAL_VISION=1
MONITOR_VISION_URL=http://127.0.0.1:11435/v1/chat/completions
MONITOR_VISION_MODEL=smolvlm:500m
MONITOR_VISION_TIMEOUT=45
```

`bash run.sh` 会在本机启动视觉服务，CPU 四线程、单并发，不占用 YOLO 的 GPU。文本模型仍由本机 11434 提供。`bash stop.sh` 或启动终端 Ctrl+C 同时清理本次启动的模型、Agent 与监控进程。缺少视觉模型、图像过期、接口超时或格式错误时明确记录降级状态，继续保留规则与人工复核；配置就绪与实际读图成功分别显示。

视觉模型以英文返回简短原始观察，Qwen 输出中文摘要与建议。每个事件最多读取一张告警截图和两张录像关键帧；录像帧的时间是片段内偏移，不伪造现场绝对时间。长边缩放到 640 像素。补取的当前帧仅来自已运行检测源的最近十秒缓存，不创建额外 RTSP 会话，不将当前画面视为历史证据。原始 Base64 图像不写入 LangGraph 检查点或执行日志。新事件将保存检测时的人员框、岗位区域与坐标类型；旧事件没有该字段时正常降级。

可由模型选择的 MCP 工具：

| 工具 | 行为 |
| --- | --- |
| `get_camera_frame` | 取本事件摄像头当前帧，并真实调用视觉模型读取，返回带 current 范围的观察 |
| `get_camera_status` | 复查本事件摄像头当前状态与阈值 |
| `list_reid_tracks` | 查询本镜头近期最多五个匿名外观候选，不证明历史身份 |
| `save_feedback` | 幂等保存本事件证据引用与复核状态 |

工具参数由程序绑定到当前事件和摄像头，模型无法改成任意 URL、路径、命令或其他摄像头。证据缺项且未执行补证工具时，结构化输出至少选择一个工具尝试补充或保存证据；已执行工具不重复，最多一轮计划。实际工具结果进入第二次研判，第二次输出不再发起动作。模型无法调用人工确认、邮件发送、训练执行或物理设备控制。`MONITOR_LLM_STRUCTURED=1`（默认）使用 JSON Schema 约束生成；不支持该格式的其他兼容接口可设为 0 使用 JSON 对象，仍需通过本地字段和白名单校验。

前端“画面理解与行动”展示读取张数、图片来源、模型、耗时、原始观察、工具选择原因及真实返回结果。展开状态在自动刷新后保留。顶栏独立显示视觉待事件、已读图或调用失败。

验证包含 Agent 单测、图像缩放与录像抽帧测试、真实 MCP/A2A/LangGraph 协议测试，以及独立临时事件库的真实本地双模型联调。双模型联调用 Ultralytics 自带 `bus.jpg` 进行离线 YOLO 推理，不连接现场摄像头、不发送邮件、不写现场事件库。可使用以下入口复现（fixture 目录需包含实际 JPEG、frames.json、yolo.json）：

```bash
.agent-venv/bin/python -B -m agent.tests.vision_smoke --fixture /path/to/fixture --report /path/to/report.json
```

当前实现是事件驱动的关键帧视觉 Agent，不是逐帧多模态视频模型。500M 视觉模型是轻量基础版本，可能漏人、误判姿态或生成错误描述；单图功能联调不能证明现场睡岗、离岗、入侵识别准确率。必须在现场独立样本和人工真值上继续验证。当前没有新增无人机或机器人实际控制功能。

## 人工样本标注（2026-12-04）

“样本迭代”中可对有证据的候选点击“开始标注”，标记人员框、行为及录像区间，保存草稿或完成后导出 YOLO/COCO。操作沿用人工复核密钥；详见 [样本标注与导出](../backend/ANNOTATIONS.md)。标注完成不会自动启动训练。
