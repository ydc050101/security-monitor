# 现场评测、事件合并与证据维护

2026-12-04。适用于当前单机监控与 Agent。此版本新增评测工具和事件生命周期；工具测试不代表现场准确率已经验收。

## 页面使用

重启监控后强制刷新浏览器，进入“运行保障”。

1. 在“值班日报”选择日期，点击“现场评测基线”的“下载标注模板”。模板为每个配置岗位生成一个可重复的随机 5 分钟抽查计划，所有时段初始均为 `unlabelled`，不会自动当成正常。
2. 从原始录像核对时段，填写 JSON 中的标签，再选择文件、点击“计算评测”。没有原始录像的时段继续保留 `unlabelled`。当前项目主要保存告警片段，不保证随机抽查时段有录像；需要从现场 NVR 或独立采集补齐。
3. 点击“下载报告”保存本次基线。报告包含逐时段结果、摄像头/岗位/场景分组指标；服务器不保存上传标注，不改写告警和人工复核。
4. “证据完整性巡检”按需扫描全库引用，区分文件缺失、空文件、不安全路径及无引用影像。结果缓存 60 秒。该操作不删除文件、不更改证据状态。

## 标注约定与指标

JSON 的 `version` 必须为 1，`observations` 最多 10000 个，上传不超过 2 MB。时间使用 Unix 秒；模板日期使用 Asia/Shanghai。

```json
{
  "version": 1,
  "observations": [
    {
      "camera_id": "cam-01",
      "workstation_id": 1,
      "start": 1796342400,
      "end": 1796342700,
      "label": "normal",
      "expected_at": null,
      "condition": "白天/部分遮挡",
      "source": "现场NVR录像编号",
      "note": "人工核对完整时段"
    },
    {
      "camera_id": "cam-01",
      "workstation_id": 1,
      "start": 1796343000,
      "end": 1796343300,
      "label": "leave",
      "expected_at": 1796343030,
      "condition": "白天/无遮挡",
      "source": "现场NVR录像编号",
      "note": "一次完整离岗事件，达到业务阈值时刻为 expected_at"
    }
  ]
}
```

- `workstation_id` 为实际岗位整数；整幅 ROI 使用 `null`。相同摄像头与岗位的时段不能重叠，时间范围为开始包含、结束不包含，每段最多 24 小时。
- 标签为 `normal`、`leave`、`sleep`、`unknown`、`unlabelled`。无法判断用 `unknown`，尚未核对用 `unlabelled`，两者均不进入精确率/召回率分母。
- 每个异常时段对应一次完整真实事件，应包含其实际触发时刻；多次异常需要拆开标注。随机窗口恰好截断异常时，应扩展到完整事件并消除与其他窗口重叠，不能将中途观察到的异常当作新事件。
- `expected_at` 为应达到业务阈值的时刻，不是姿态出现的第一帧。它必须位于异常时段内。未填写时只计算匹配，不计算延迟；提前触发不算命中。
- 匹配要求摄像头、岗位、异常类型一致，触发时间落在对应区间；一个真实事件最多匹配一条告警。额外重复触发、类型错误、正常时段告警均算误报；未匹配异常时段算漏报。其他时段的告警不计入本次评测。
- 精确率 = 命中/(命中+误报)，召回率 = 命中/(命中+漏报)。无有效分母返回空值，页面显示“暂无样本”。
- 每岗位小时误报 = 误报数/有效标注岗位小时。该值不是“每班次误报”，不能直接外推到全部班次。
- 标注覆盖率 = 可判定标注时长/全部抽查计划时长。它不是监测在线率；当前报告的 `monitoring_coverage` 明确为 null。
- 不同日期/连续录像段用于训练、验证、测试，避免相邻帧泄漏。必须包含无告警的正常与异常录像，单靠已复核告警不能测召回率。首轮建议先逐路积累样本、记录样本量，再约定验收阈值。

接口：`GET /api/evaluation/template?day=YYYY-MM-DD`；`POST /api/evaluation/report`。后者仅计算，不触发模型、不修改业务数据。

## 事件合并与恢复

新事件按摄像头、岗位、异常类型维护独立生命周期，人工复核流程保持独立。

- `active`：持续异常；同一活动事件的重复触发合并，保留首次截图/前后录像，累计 `occurrences`。持续时长来自检测计时，不用失联墙钟时间填补。
- `recovering`：有效检测已不再显示原异常，等待连续 5 秒确认。短于此窗口再次出现原异常，合并回原事件。
- `recovered`：连续有效检测确认恢复。记录恢复开始时刻；确认之后再发生异常建立新事件。
- `interrupted`：检测中断、配置变更、岗位停用/休息/排班结束或进程停止。检测间隔超过既有 3 秒断续边界会中断事件；看门狗在 10 秒无观察时兜底关闭。中断不代表恢复。

生命周期在“证据与复核”详情中显示。首次升级后不会为历史事件伪造起止记录。新事件保存检测配置与配置摘要版本；该版本不是模型权重内容哈希。进程重启将遗留活动事件标为中断，不跨停机时间拼接。事件更新不会覆盖人工复核结论和 Agent 分析。

邮件冷却现在按摄像头、岗位、异常类型独立；同一路不同岗位不再共用冷却。通知仍遵循现有冷却时长，不增加自动升级/恢复邮件。首次告警录像仍为触发前后各 10 秒，不声称保存了整个长事件录像。

复核新增原因分类：遮挡、区域不准、正常工作、排班、视频源、其他。历史复核无需补填。

## 深度证据巡检

在项目根目录执行，使用带 Pillow 的监控解释器，系统需安装 ffprobe：

```bash
/home/ydc/Desktop/11/venv/bin/python -B -m backend.maintenance audit
/home/ydc/Desktop/11/venv/bin/python -B -m backend.maintenance audit --deep
```

默认事件库为 `data/monitor-events.sqlite3`；自定义时使用全局参数 `--db /绝对路径/事件库.sqlite3`，放在 `audit` 前。命令不自动读取 `.env`，也支持已经导出的 `MONITOR_EVENT_DB`。

快速巡检检查文件存在、大小与符号链接；深度巡检用 Pillow 校验图片结构、ffprobe 探测视频流元数据（单视频最多 10 秒）。这不等于逐帧解码验收。缺少工具记为 `unchecked`，超时单独记录。最多列出 100 个问题样例，计数覆盖全库。历史缺失文件不会因此恢复，也不会被自动删除或自动判定为误报。

## 一致性备份与恢复演练

事件库与 Agent 检查点必须停写后成对备份。本工具使用维护锁防止新版本服务在备份中启动；同时检查旧版本进程。先用原启动方式停止监控与 Agent，保留启动器即可。systemd 管理的当前安装可按以下步骤逐条执行：

```bash
systemctl --user stop vision-monitor.service
/home/ydc/Desktop/11/venv/bin/python -B -m backend.maintenance backup
systemctl --user start vision-monitor.service
```

无论备份成功或失败，原来处于运行状态的服务都应重新启动。命令输出备份路径，用实际路径替换下面示例：

```bash
/home/ydc/Desktop/11/venv/bin/python -B -m backend.maintenance verify /实际备份路径
/home/ydc/Desktop/11/venv/bin/python -B -m backend.maintenance rehearse /实际备份路径
```

备份范围：事件 SQLite、存在时的 `.graph.sqlite3` 检查点、`config/*.json`、全部规范事件 JPG/MP4；包含无引用但名称规范的影像。SQLite 使用 backup API 导出并检查完整性，文件记录 SHA-256 与字节数。目录权限 0700，文件 0600；配置可能含摄像头凭据，应保管好备份。默认输出到 `data/maintenance-backups/`，也支持 `backup --destination /备份父目录`。

备份不包含 `.env`、模型权重、ReID 数据库或临时录像文件，不能单独用于整机重建。没有检查点时在清单中明确 `graph_included=false`。历史缺失证据列入清单，不把“备份成功”解释为“证据全部完整”。清单记录的是当前已保存文件，备份本身不修复业务数据。

`verify` 核验文件哈希与 SQLite 完整性。`rehearse` 复制到系统临时目录，执行影像深度巡检，结束后删除临时副本；不覆盖现场数据、不启动摄像头/模型/Agent。它验证备份可读取，完整现场恢复仍需管理员停机、还原环境并验收。

## 验证

```bash
/home/ydc/Desktop/11/venv/bin/python -B -m unittest discover -s backend/tests -v
.agent-venv/bin/python -B -m unittest discover -s backend/tests -p test_field_quality.py -v
.agent-venv/bin/python -B -m unittest discover -s agent/tests -v
.agent-venv/bin/python -B -m unittest discover -s launcher/tests -v
node frontend/tests/overlay.test.js
node frontend/tests/stream_recovery.test.js
```

主监控解释器包含 scipy，Agent 解释器不保证安装模型与跟踪依赖；全量检测测试应在主监控解释器执行。专项 HTTP 测试在带 HTTPX 的 Agent 环境执行。测试使用临时数据库、合成状态与临时影像，不发送真实通知。
