# 跨镜人员外观 ReID

单镜头局部轨迹采用全局一对一空间匹配与最长四秒短时恢复；本功能在局部 `track` 之外增加匿名 `global_id`，不替代睡岗、离岗状态机。匿名编号只是外观关联结果，不对应实名身份。面板展示最近摄像头出现顺序，不推断摄像头间的实际空间路线。

## 模型与运行

使用 Intel Open Model Zoo 的 `person-reidentification-retail-0288`，模型基于 OmniScaleNet，对 BGR 人体图像进行 128×256 缩放，输出归一化的 256 维特征。输入不另做 RGB 转换或均值标准差归一化。XML/BIN 已按官方 `model.yml` 中的 SHA-384 校验，记录保存在 `models/reid/manifest.json`。

参考：[模型说明](https://docs.openvino.ai/2023.3/omz_models_model_person_reidentification_retail_0288.html)、[官方文件校验值](https://github.com/openvinotoolkit/open_model_zoo/blob/master/models/intel/person-reidentification-retail-0288/model.yml)。该模型面向站立人体，对遮挡有范围限制；官方数据集指标不代表本项目现场准确率。

依赖为 OpenVINO 2025.4.0，已安装在当前监控所用解释器中。更换 Python 环境时执行：

```bash
/path/to/python -m pip install -r backend/requirements.txt
```

`bash run.sh` 联合启动时会加载 ReID。特征抽取在独立的单工作线程中执行，OpenVINO 使用 CPU 2 线程。每路最多排队一个采样任务；默认每秒抽样一次，每次最多处理 10 个裁剪，按最近处理时间轮转，低置信度、过小或过模糊的裁剪不入库。原检测广播只查询已有编号并提交后台任务，不等待特征推理。缺少模型或运行库时显示不可用，不生成伪造特征。

## 关联约束

配置文件为 `config/reid.json`，修改后重启生效：

- `threshold=0.86`：候选余弦相似度下限，不是身份概率。
- `margin=0.06`：最佳与次佳候选分差不足时继续采样、暂不分配全局编号，避免强行合并或创建重复图库条目。
- `confirmations=3`：至少三次稳定的有效采样后分配编号。
- `sample_interval=1.0`、`max_crops=10`：抽样频率和每次处理上限。
- `gallery_seconds=900`：外观匹配检索窗口为 15 分钟，内存图库最多 500 个目标。
- `min_transition_seconds=2.0`：默认跨镜关联至少需要两秒出现间隔，并避免与其他镜头最近三秒仍活跃的局部轨迹重叠。
- `overlap_pairs=[]`：默认不假定任何两个镜头视野重叠。若现场证实两路镜头能同时看到同一区域，可填写实际相机 ID 对，例如 `[["cam-01", "cam-03"]]`。未确认的相机对不要作为重叠对配置。
- `retention_hours=24`：出现记录与裁剪图默认保留一天，采样处理时定期清理。

同一镜头同时活跃的两条局部轨迹不会分配同一全局编号。已绑定轨迹出现明显外观变化时会重新确认。不同镜头的人穿相似服装、身体被桌子遮挡、分辨率低或强光照变化时，仍可能误关联或漏关联，需要用实际跨镜配对样本调整阈值。

## 数据与接口

`data/reid.sqlite3` 保存匿名编号、外观特征、最近一张人体裁剪图和分镜头出现记录；编号与记录可跨重启恢复。读取接口不返回特征向量。相机画面中的 `P-xxxxxx` 与面板使用相同编号和颜色，睡岗红色提示优先保留。

- `GET /api/reid/status`：模型状态、抽样计数、最近一次特征推理耗时和关联参数。
- `GET /api/reid/identities?camera_id=cam-01&limit=30`：最近的匿名目标及出现记录。
- `GET /api/reid/identities/P-000001`：单目标最近 50 条出现记录。
- `GET /api/reid/identities/P-000001/thumbnail`：最近人体裁剪图。
- MCP 工具 `list_reid_tracks`、`get_reid_track`：供 Agent 查询同一组匿名候选记录。

页面摄像头网格和 Agent 协作中心下方提供“跨镜人员追踪”。支持摄像头筛选、“仅跨镜候选”、目标选择与最近出现顺序。没有观察到真实跨镜移动时，跨镜候选数为零是正常状态，不补写演示路线。

## 验证

```bash
/path/to/monitor/python -B -m unittest discover -s backend/tests -v
```

`test_reid.py` 覆盖跨镜接续、同镜排他、默认重叠限制、明确重叠配置、相似目标歧义、图库过期、外观改变及重启持久化。这些是关联逻辑验证；实时产出匿名编号与实际多摄像头身份准确率需要分别核验。
