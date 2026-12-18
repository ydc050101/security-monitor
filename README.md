# Security Monitor / 多路智能安防监控

基于 FastAPI、FFmpeg 和 YOLO 的本地多摄像头监控系统，包含实时预览、人员与姿态检测、岗位排班、睡岗/离岗候选告警、证据回放、人工复核、样本标注与 Agent 协作。

## 功能

- 多路 RTSP 视频、H.264 直通预览、MJPEG 与设备抓拍回退。
- 人员/姿态检测、逐岗位区域、班次与休息管理。
- 告警截图及触发前后录像，人工复核与误报原因分类。
- 可选 LangGraph、MCP、A2A、本地语言与视觉模型。
- 匿名跨镜外观关联，运行巡检、日报、现场评测、证据巡检与备份。
- 人工人员框/行为/录像区间标注，YOLO 与 COCO 数据导出。

## 源码发布范围

此仓库从当前工作目录导出源码，使用独立提交历史。真实摄像头配置、密码、密钥、数据库、现场影像、日志、虚拟环境和模型权重均不随代码上传。

Mask R-CNN 尚未接入此源码版本；现有检测使用 YOLO。训练与模型自动发布尚未接通。运行与测试通过不代表现场检测准确率已验收。

## 快速开始

需要 Linux、Python 3.12 或合适的兼容环境，以及 FFmpeg/ffprobe。

```bash
chmod +x monitorctl run.sh run-with-agent.sh stop.sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r backend/requirements.txt
cp .env.example .env
cp config/cameras.example.json config/cameras.json
mkdir -p models data/alerts
bash run.sh
```

示例使用 FFmpeg 测试画面且关闭检测。启动后访问 http://127.0.0.1:8000 。项目按本地环境自动寻找 Python，也可在 `.env` 设置 `PYTHON`。

连接真实摄像头时，编辑本地 `config/cameras.json`，配置设备 RTSP 地址与账号，按现场情况设置 `live_passthrough`、`detect_url` 与岗位区域；不要提交真实配置。

启用检测前需准备兼容的 YOLO 人员/姿态模型，并配置 PyTorch 与推理设备。原项目中的 TensorRT `.engine` 依赖生成时的硬件和运行时，迁移机器应重新导出。ReID 模型、本地语言与视觉模型同样需要另行准备。

## 文档

- [Agent 安装与运行](agent/README.md)
- [启动中心](launcher/README.md)
- [岗位与排班](backend/WORKSTATIONS.md)
- [运行保障](backend/OPERATIONS.md)
- [现场评测、事件合并与证据维护](backend/FIELD_QUALITY.md)
- [样本标注与导出](backend/ANNOTATIONS.md)
- [跨镜 ReID](backend/REID.md)

## 验证

```bash
python -B -m unittest discover -s backend/tests -v
node frontend/tests/overlay.test.js
node frontend/tests/stream_recovery.test.js
```

部分 HTTP 用例需要 HTTPX；Agent 测试还需要 `agent/requirements.txt`；模型与录像测试需要各自依赖。连接真实现场前应完成独立评测与持续运行验证。
