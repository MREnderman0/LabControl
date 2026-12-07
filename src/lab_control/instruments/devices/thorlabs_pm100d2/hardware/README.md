# PM100D2 硬件验收

默认只读；`--exercise` 执行用户授权的 1 nm 波长改变及 W/dBm 切换，每项回读后恢复并核对。不修改量程、平均时间或归零设置。

```powershell
.venv-dev\Scripts\python.exe -m lab_control.instruments.devices.thorlabs_pm100d2.hardware.acceptance --resource USB_RESOURCE --serial SERIAL
.venv-dev\Scripts\python.exe -m lab_control.instruments.devices.thorlabs_pm100d2.hardware.acceptance --resource USB_RESOURCE --serial SERIAL --exercise
.venv-dev\Scripts\python.exe -m lab_control.instruments.devices.thorlabs_pm100d2.hardware.recording_check --resource USB_RESOURCE --serial SERIAL
```

仅在正式运行目录及进程锁下操作所选资产。设备或探头缺失、读回失败及恢复失败必须保留批次，不能声明原参数恢复。桌面连续记录和 MCP 限时记录分别留档，核对逐帧 W、原始单位、波长、完整结束、回放及 CSV；无标准光源时测量精度未验证。

`recording_check` 使用真实桌面页的离屏实例启动和停止记录，再通过 MCP 公共服务记录 5 秒后显式停止。核对任务结束、原始二进制帧回放、W 与原始单位/波长元数据，以及非空 CSV 导出。该入口不修改设备参数。
