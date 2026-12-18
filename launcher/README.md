# 智域启动中心

桌面双击 **智域启动中心**，或在应用菜单搜索同名入口。启动中心位于 `http://127.0.0.1:18760`，只监听本机。进入后可启动、停止、重启、检查环境、查看服务状态和日志，并进入监控工作台。

## 使用行为

- 已经运行的系统会被识别，不重复创建取流、Agent 或模型进程。原有命令行启动的实例显示“原有启动方式”；首次点击“重启系统”才会停止原实例并切换到系统托管。
- 新启动由当前用户的 systemd 管理，关闭终端、启动页或工作台页面不停止服务。需要停止时使用启动中心的“停止系统”。
- 托管运行异常退出后间隔 5 秒重启，180 秒内最多启动 3 次，避免错误配置下无限重启。主动停止不重启。
- 启动前检查环境与端口；端口冲突不会终止其他应用。启动阶段逐项展示实际健康状态，最多等待 180 秒，可点击“取消启动并停止”。
- 核心监控与 Agent 已就绪、本地模型不可用时显示降级运行；页面如实显示各模型状态。
- 停止托管进程使用 systemd 的进程组清理；清理原有启动实例复用项目 `stop.sh` 的路径与进程身份校验。
- 安装不启用登录自启。不配置系统级服务、不要求 sudo。用户注销后的生命周期遵循用户级 systemd 的现有会话配置。

## 命令入口

```bash
./monitorctl panel       # 打开图形启动中心，默认命令
./monitorctl start       # 一键启动并等待就绪
./monitorctl stop        # 停止整套系统
./monitorctl restart     # 重启并切换到系统托管
./monitorctl status      # 状态 JSON
./monitorctl doctor      # 环境检查
./monitorctl logs        # 查看最近日志，隐藏常见凭据
./monitorctl open        # 就绪后打开监控工作台
./monitorctl install     # 安装或更新桌面入口与用户级服务
```

原有 `run.sh` 和 `stop.sh` 保留。桌面入口位于用户 Desktop 和应用菜单；安装时写入 `~/.config/systemd/user/vision-monitor.service` 与 `vision-monitor-launcher.service`。项目迁移路径后重新运行 `./monitorctl install`，并在没有启动操作进行时重启启动中心服务。

## 日志和排障

启动中心的“运行日志”汇总 systemd 最近 100 行及已有本地模型日志。历史文件日志标注更新时间，不把旧日志视为当前进度。完整托管日志使用：

```bash
journalctl --user -u vision-monitor.service --no-pager
systemctl --user status vision-monitor.service
```

启动中心与监控服务独立。仅重启启动中心不会影响摄像头：

```bash
systemctl --user restart vision-monitor-launcher.service
```

控制 API 仅允许指定本机 Host，写操作需要同源 Origin 和随机控制令牌；操作由一个管理进程串行执行。只暴露 start / stop / restart / doctor 四种操作，不提供任意命令执行接口。

## 验证

```bash
/usr/bin/python3 -m unittest discover -s launcher/tests -v
node --check launcher/web/app.js
systemd-analyze --user verify ~/.config/systemd/user/vision-monitor.service ~/.config/systemd/user/vision-monitor-launcher.service
```

测试覆盖重复启动、原有进程处理、端口占用、启动取消、停止范围、模型降级、日志脱敏和本机控制接口。浏览器检查使用当前系统的只读状态及环境检查；没有为验收而停止或重启正在工作的现场监控。

正常停止的退出码 130/143 被视为成功退出，避免把主动停止记作故障。
