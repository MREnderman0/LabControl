<!-- Generated from an independent device package; edit its README.md. -->

维护源：[包内 README](../../../src/lab_control/instruments/devices/thorlabs_pm100d2/README.md)。修改维护源后重新生成。

# Thorlabs PM100D2

## 能力与协议

独立标识 `thorlabs.pm100d2`，归入光功率计。使用 TLPMX x64 C API，固定传感器通道 1。只提供 `wavelength`（nm）、`unit`（W / DBM）的读写，以及 `power` 实际功率回读和公共标量记录。无量程、平均时间、归零、峰值或能量控制。官方依据为 [PM100D2 手册 DOC-102793 Rev A](https://media.thorlabscms.cn/globalassets/items/p/pm/pm1/pm100d2/doc-102793.pdf)和安装目录中的 TLPMX.h。

SDK 发现读取型号与串号；同一 DLL 只枚举一次，PM100D 与 PM100D2 精确分流。枚举不打开仪器。连接调用 `TLPMX_init`，身份查询开启、复位关闭；随后核对完整型号、串号、固件、探头和波长范围。旧 PM100D 独立维护，不由本包导入。

## 连接与驱动

复用现有 TLPMX `5.7.5315.905` 和 TMC 驱动，不自动升级或切换 USB 驱动。依赖登记为 `thorlabs-opm`；OPM 安装包版本与其 DLL 文件版本是不同字段。SDK 路径可显式指定，也可由公共环境检查发现。串号、USB 资源地址和探头身份仅保存到运行目录。

## 范围与约束

- 波长上下界由探头真实回读；缺少或热插拔探头后拒绝使用旧范围，须重新连接核验。
- 每次设置后调用真实 getter 核对；SDK 写入成功但读回失败，结果为不确定，不自动重发。
- 每帧读取设备单位、波长、功率并核对采样期间配置未改变。W 原值保留，dBm 通过 `1e-3 × 10^(dBm/10)` 转为 W；拒绝非有限值、过载和换算溢出。
- 记录统一保存 W；逐帧元数据保留原始数值、原始单位、波长和探头信息。记录期间锁定设备参数，软件显示单位换算不写设备。
- 未提供有标定依据的光源或参考仪表时，只验证协议及记录完整性，不声明功率测量精度通过。

## 界面接入

路线 B：扩展公共光功率页，复用 ParameterGroup、ParameterEditor、公共曲线、记录和回放入口。每个所选设备独立显示波长和设备单位；变更须点击“应用修改”。参数来自会话真实回读；纯显示 W / dBm 切换与设备单位设置分别处理。采用石墨主题，无型号专属 QSS。

## 测试入口与验证范围

软件入口：`python -m pytest src/lab_control/instruments/devices/thorlabs_pm100d2/tests`。涵盖精确身份、串号、通道隔离、探头范围、单位换算、热插拔、过载、写入超时不重发、读回不符及恢复失败；GUI 和 MCP 共享正式会话校验、去重和记录参数锁。

硬件入口及前提见 [hardware/README.md](../../../src/lab_control/instruments/devices/thorlabs_pm100d2/hardware/README.md)。每批保存 results.json、SDK 调用、summary.json、record.md，并更新运行目录索引。当前连接、参数及记录的实测结论以对应资产批次为准。

2026-12-07 在固件 1.0.5.59、S132C 探头及 TLPMX 5.7.5315.905 组合下通过功能实机验收：发现仅枚举不打开，真实波长范围 700～1800 nm，波长 1550→1551→1550 nm、W/DBM 切换及恢复均以设备回读核对。桌面正式页面（离屏 Qt）和 MCP 公共服务完成 W 记录，MCP 另完成 DBM 记录；核对二进制回放、逐帧原始单位/波长、DBM 转 W、CSV 导出、停止结束状态以及断开重连。最终回读为 1550 nm、W。此结论限于上述组合与功能，不包含光学功率精度、其他探头或 MCP HTTP/stdio 客户端链路验收。

## MCP 支持范围

公共能力查询、读取、预览和应用支持 wavelength、unit、power；可用数据源为 power 标量记录。写入需要 apply 授权，不涉及输出触发。记录使用既有开始、停止、结果、回放与导出入口；限时验收由调用方计时后调用停止，不声明仪器原生定时采集。请求 ID 去重由公共服务执行。

## 已知限制及扩展方式

不推断未知探头型号或接口能力，不把设备功率回读作为光学精度标定。传感器变更需要重新连接。后续功能须在本包补充手册依据、范围、模拟与硬件验收，公共 TLPMX 元数据发现位于共享传输模块。

## 注册能力（自动生成）

范围、单位及命令来自当前注册定义；资产级实测结果见运行目录。

| 操作 | 参数 / 单位 / 范围 | 作用域 | 方向 | 额外确认 | 状态 |
| --- | --- | --- | --- | --- | --- |
| `wavelength` | value: number nm [0, None] | 通道 | 读/写 | 无需 | 软件已实现；实测按资产查证 |
| `unit` | value: enum  W/DBM | 通道 | 读/写 | 无需 | 软件已实现；实测按资产查证 |
| `power` | value: number W [None, None] | 通道 | 读 | 无需 | 软件已实现；实测按资产查证 |
