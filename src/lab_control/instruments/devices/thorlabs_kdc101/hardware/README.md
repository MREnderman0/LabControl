# KDC101 硬件验收

默认只读。每次只选择一个完整串号，使用正式运行目录、设备资源锁和单线程会话。先保存身份、位置计数、角度、回零状态、限位、速度、加速度及回差参数。

```powershell
.venv-dev\Scripts\python.exe -m lab_control.instruments.devices.thorlabs_kdc101.hardware.acceptance --serial SERIAL
.venv-dev\Scripts\python.exe -m lab_control.instruments.devices.thorlabs_kdc101.hardware.acceptance --serial SERIAL --exercise
```

`--exercise` 以可编码的、绝对值不超过 10° 的增量逐段定位并恢复原计数目标。往返及现有回差路径限制在基准 ±10° 和有效行程内。每段上限 30 秒；每次只发送一次，三次新鲜读数稳定且原计数误差 ≤2 才判恢复。异常中止并尝试一次停止；未知坐标或恢复路径时不自动再次移动。

追加实际回零必须有明确授权。本轮用户已明确“可以回零”，使用：

```powershell
.venv-dev\Scripts\python.exe -m lab_control.instruments.devices.thorlabs_kdc101.hardware.acceptance --serial SERIAL --exercise --home-first
```

此选项先回零，按当前回差将测试基准移到行程内安全位置（约 2°），完成 10° 往返和原计数恢复，再单独回零。回零及准备移动属于追加授权，不能与原始未知坐标的恢复混淆。全程不调整速度、加速度、回差、PID 或校准。另一台资产不得收到控制命令。

回读计数恢复不等于外部角度精度通过。每批原始 results.json、SDK 调用、summary.json、record.md 和最终状态保存在运行目录，运行索引由公共维护器刷新。

独立的真实停止测试同样需要回零和运动授权：

```powershell
.venv-dev\Scripts\python.exe -m lab_control.instruments.devices.thorlabs_kdc101.hardware.stop_check --serial SERIAL --exercise-and-home
```

该入口先回零并建立约 2° 的基准，向基准 +10° 定位，确认运动中后经 MCP 公共服务停止；核对重复请求去重、停止后的新鲜位置、返回基准和最终回零。只对所选串号创建会话。
