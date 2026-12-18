# 运行保障与证据保护

落地监控需要分别判断预览、检测源、模型结果、事件待办与证据存储。新“运行保障”工作区统一展示这些信息；不新开摄像头连接，也不调用模型做巡检。参考 Frigate 对视频处理指标和录像留存分别配置的做法：

- https://docs.frigate.video/configuration/metrics/
- https://docs.frigate.video/configuration/record/

## 接口

- `GET /api/operations/status`：各镜头帧龄、检测结果年龄、抓拍回退、事件库积压与磁盘容量。
- `GET /api/operations/report?day=2026-12-01`：指定事件发生日的全库统计。
- `GET /api/operations/report.csv?day=2026-12-01`：CSV 值班日报，UTF-8 BOM，摄像头名称与编号防表格公式注入。

日报使用 `Asia/Shanghai`，采用开始日零点（含）到次日零点（不含）的范围。复核结论取查询时状态，因此同一历史日期的报告可能随复核完成而变化。没有启用事件库时返回 503，不把缺数据显示为零事件。

运行巡检默认在工作区中每 5 秒刷新，在其他工作区每 30 秒更新一次。后端对巡检结果缓存 2 秒，影像文件清单缓存 30 秒，降低多个浏览器同时访问时的数据库与目录扫描压力。前端后台标签不轮询。断线后显示上次快照并暂停巡检与导出。

## 配置

`config/operations.json`，修改后重启后端生效：

| 字段 | 默认 | 含义 |
|---|---|---|
| frame_stale_seconds | 8 | 预览和检测源帧超过此时长则不再计为有效画面 |
| detection_stale_seconds | 6 | 检测更新阈值；实际取此值与 3 倍配置检测间隔的较大者 |
| review_overdue_minutes | 30 | 自事件发生起，超过此时间仍待人工复核则进入待办 |
| storage_warning_gib | 5 | 可用容量低于此值预警 |
| storage_warning_percent | 10 | 可用比例低于此值预警 |
| video_reserve_gib | 2 | 保留此容量供系统与元数据使用，低于该值阻止新增告警录像 |
| snapshot_reserve_mib | 256 | 低于该值跳过新增截图，仍尝试记录告警元数据 |

写录像前额外考虑原始码流、临时 MP4 与输出文件共存所需空间。正在写入的其他应用仍可能影响磁盘可用容量，预留检查不替代磁盘配额和容量规划。

## 证据留存变化

过去 `max_events=200` 同时触发内存裁剪和旧 JPG/MP4 删除。现在 200 条仅限制进程内列表，事件库与证据文件保留；待复核事件的截图及随后完成的录像均不会因列表滚出而删除。

不自动删除旧证据。磁盘容量预警提示值班员归档或扩容；录像受限时使用 `video_status=storage_blocked`，截图受限时使用 `snapshot_status=storage_blocked`。模型复核继续按证据不足处理，页面可查看事件记录。磁盘完全不可写时 SQLite 等组件同样可能失败，因此仍需人工及时处理容量问题。

已有历史清理删除的影像不能恢复；本次只保护后续保留的文件。当前影像“占用”统计已识别的事件 JPG、MP4 和临时码流，忽略符号链接。数据库影像引用计数不等于磁盘文件完整性核验。

## 验证与边界

```bash
/home/ydc/Desktop/11/venv/bin/python -B -m unittest discover -s backend/tests -v
.agent-venv/bin/python -B -m unittest discover -s backend/tests -p test_operations.py -v
.agent-venv/bin/python -B -m unittest discover -s agent/tests -p test_flow.py -v
node frontend/tests/overlay.test.js
node frontend/tests/stream_recovery.test.js
```

后端环境未安装 HTTPX 时，HTTP API 用例在 Agent 环境执行。使用临时数据库与独立合成摄像头状态测试保护、统计及浏览器交互，不触发实际邮件、告警复核提交或物理设备控制。该验证不证明现场检测准确率或 24 小时运行稳定性。

启动器用户级服务补充 `SuccessExitStatus=130 143`，将正常中断和停止识别为正常退出。安装时只重载服务配置，不拉起监控。

## 现场评测与证据巡检（2026-12-04）

运行保障页新增人工标注时段评测、证据文件巡检。事件新增持续/恢复/中断状态，邮件冷却按岗位隔离。完整用法、指标口径、停服备份和临时恢复演练见 [现场评测与证据维护说明](FIELD_QUALITY.md)。快速巡检接口为 `GET /api/operations/evidence-integrity`，缓存 60 秒，不修改或删除事件。

样本迭代页现已接入人员框、场景/行为、录像取帧及区间标注，支持草稿、完成、排除和 YOLO/COCO 导出。详见 [样本标注与导出](ANNOTATIONS.md)。
