# ISP高频日志自动重启功能指南

## 功能概述

此功能用于自动检测SA62/SA69系列芯片ISP模块输出的高频错误日志，并在检测到异常时自动发送重启命令，防止系统长时间处于异常状态。

## 功能特点

- 实时监控串口输出，检测特定的ISP错误日志
- 当检测到高频ISP错误时自动发送两次回车唤醒系统，然后发送reboot命令
- 包含重启冷却机制，防止频繁重启
- 可配置的检测参数

## 检测到的错误模式

系统会监控以下错误模式：

1. `StatisticalData_Check dev:0 mod:3 histsum not equal to pixelsum`
2. `StatisticalData_Check dev:0 mod:4 histsum not equal to pixelsum`
3. `ISP Module:Dev 0 isp_run drop frame`

## 触发条件

当满足以下所有条件时，会触发自动重启：

1. 在15秒内检测到至少10条上述错误日志
2. 距离上次重启至少60秒（冷却时间）

## 配置参数

可以在 `sa62_serial_monitor.py` 中修改以下参数来调整检测行为：

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `high_frequency_threshold` | 15秒 | 检测时间窗口大小（秒） |
| `min_log_count_for_reboot` | 10条 | 最小触发重启的日志数量 |
| `reboot_cooldown` | 60秒 | 两次重启之间的最小间隔（秒） |

## 使用方法

此功能已集成在 `sa62_serial_monitor.py` 中，无需额外配置，直接运行即可：

```bash
python sa62_serial_monitor.py
```

当检测到高频ISP日志时，会在控制台看到类似输出：

```
[自动重启] 检测到高频ISP日志输出（12条在8.3秒内），正在发送重启命令...
[发送] 第一次回车
[发送] 第二次回车
[发送] 命令: reboot
```

## 重启流程

1. 检测到高频ISP错误日志
2. 发送两次回车（间隔0.5秒）以唤醒系统
3. 发送 `reboot` 命令
4. 进入60秒冷却时间，防止频繁重启

## 注意事项

- 此功能仅在高频ISP错误时触发，偶尔的错误不会导致重启
- 冷却时间可以防止系统进入重启循环
- 重启前不会发送确认，操作不可逆
