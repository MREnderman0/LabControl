# 实际能力矩阵（自动生成）

由 `scripts/generate_device_docs.py` 从实际注册表生成。下面的操作均有实现；单项参数、命令定位与软件测试标记见 [JSON](capability-matrix.json)。未列出的功能返回 `unsupported`；选件或 TSERVE 配置缺失会禁用相应能力。具体资产的实机证据保存在运行目录，不将个别资产的验证结果推广到整个型号。

软件测试分为通用参数约束、特定协议夹具、SDK 生命周期和应用集成；协议夹具通过不代表目标固件通过，也不代表所有高级组合已经验证。

JSON 保留 hardware_tested/hardware_passed 兼容字段；固定 false 不代表现场设备失败或全部未测。资产证据见[离线台账说明](../testing/records.md)。

JSON 的 control_page 表示型号所在页面，不保证每项底层能力都有 GUI 控件。ui_location 作为兼容字段保留空值；实际操作入口以[使用指南](../guides/control-and-monitoring.md)为准，不从协议能力推断常用、高级或诊断按钮。

| 型号 | 注册 ID | 操作数 | 采集 | 详情 |
| --- | --- | --- | --- | --- |
| Moku:Pro | `liquid.moku_pro` | 15 | waveform/spectrum | [型号卡片](../devices/oscilloscopes/moku-pro.md) |
| PicoScope 6404E | `pico.6404e` | 6 | block/streaming | [型号卡片](../devices/oscilloscopes/picoscope-6404e.md) |
| Thorlabs PM100D + S154C | `thorlabs.pm100d` | 8 | scalar | [型号卡片](../devices/measurement-analyzers/thorlabs-pm100d-s154c.md) |
| Thorlabs PM100D2 | `thorlabs.pm100d2` | 3 | scalar | [型号卡片](../devices/measurement-analyzers/thorlabs-pm100d2.md) |
| Thorlabs KDC101 + PRM1-Z8 | `thorlabs.kdc101` | 5 | 外部仪器测量输出 | [型号卡片](../devices/motion-controllers/thorlabs-kdc101.md) |
| R&S RTM3004 | `rs.rtm3004` | 34 | rtm | [型号卡片](../devices/oscilloscopes/rtm3004.md) |
| R&S RTO64 | `rs.rto64` | 16 | rto | [型号卡片](../devices/oscilloscopes/rto64.md) |
| RIGOL DS1202Z（待确认后缀）/ DS1202Z-E | `rigol.ds1202ze` | 21 | rigol_scope | [型号卡片](../devices/oscilloscopes/rigol-ds1202z.md) |
| Teledyne LeCroy WaveRunner 9254 | `lecroy.9254` | 14 | lecroy | [型号卡片](../devices/oscilloscopes/waverunner-9254.md) |
| R&S ZNB3004 | `rs.znb3004` | 14 | vna | [型号卡片](../devices/measurement-analyzers/rs-znb3004.md) |
| Keysight / Agilent / HP 3458A | `keysight.3458a` | 16 | dmm | [型号卡片](../devices/measurement-analyzers/keysight-3458a.md) |
| Siglent SDG6032X | `siglent.sdg6032x` | 36 | 外部仪器测量输出 | [型号卡片](../devices/signal-sources/sdg6032x.md) |
| Siglent SDG6032X-E | `siglent.sdg6032xe` | 13 | 外部仪器测量输出 | [型号卡片](../devices/signal-sources/sdg6032xe.md) |
| Keithley 2231A-30-3 | `keithley.2231a` | 15 | power | [型号卡片](../devices/power-supplies/keithley-2231a.md) |
| Keithley 2701 | `keithley.2701` | 4 | scalar | [型号卡片](../devices/measurement-analyzers/keithley-2701.md) |
| Keysight E36313A | `keysight.e36313a` | 5 | power | [型号卡片](../devices/power-supplies/keysight-e36313a.md) |
| Siglent SPD4306X | `siglent.spd4306x` | 22 | power | [型号卡片](../devices/power-supplies/spd4306x.md) |
| SIGLENT SPS5000X 系列 | `siglent.sps5000x` | 6 | power | [型号卡片](../devices/power-supplies/sps5000x.md) |
| ITECH IT6322 | `itech.it6322` | 8 | power | [型号卡片](../devices/power-supplies/it6322.md) |
| DUOHEYI DH-8318 | `duoheyi.dh8318` | 8 | power | [型号卡片](../devices/temperature-load-drivers/duoheyi-dh8318.md) |
| RIGOL DG5504 Pro | `rigol.dg5504pro` | 41 | 外部仪器测量输出 | [型号卡片](../devices/signal-sources/dg5504-pro.md) |
| Tektronix AFG31252 | `tek.afg31252` | 37 | 外部仪器测量输出 | [型号卡片](../devices/signal-sources/afg31252.md) |
| Siglent SDG2082X | `siglent.sdg2082x` | 42 | 外部仪器测量输出 | [型号卡片](../devices/signal-sources/sdg2082x.md) |
| R&S SMA100B | `rs.sma100b` | 33 | 外部仪器测量输出 | [型号卡片](../devices/signal-sources/sma100b.md) |
| GW Instek GPD-4303S | `gwinstek.gpd4303s` | 10 | power | [型号卡片](../devices/power-supplies/gpd-4303s.md) |
| RIGOL DSA815 | `rigol.dsa815` | 45 | dsa | [型号卡片](../devices/spectrum-analyzers/rigol-dsa815.md) |
| Teledyne LeCroy WaveRunner 9404M | `lecroy.9404m` | 23 | lecroy | [型号卡片](../devices/oscilloscopes/waverunner-9404m.md) |
| Teledyne LeCroy WaveRunner 8254M | `lecroy.8254m` | 23 | lecroy | [型号卡片](../devices/oscilloscopes/waverunner-8254m.md) |
| RIGOL DHO924 | `rigol.dho924` | 36 | dho924 | [型号卡片](../devices/oscilloscopes/rigol-dho924.md) |
| R&S FPH02 / FPH13 | `rs.fph` | 35 | fph | [型号卡片](../devices/spectrum-analyzers/rs-fph.md) |
| 思仪 4959E 微波综合测试仪 | `ceyear.4959e` | 20 | spectrum | [型号卡片](../devices/spectrum-analyzers/ceyear-4959e.md) |
| R&S FSPN-26 | `rs.fspn26` | 5 | trace | [型号卡片](../devices/measurement-analyzers/phase-noise-fspn26.md) |
| Keysight / Agilent N9030A PXA | `keysight.n9030a` | 17 | spectrum | [型号卡片](../devices/spectrum-analyzers/keysight-n9030a.md) |
| Ceyear 6362D | `ceyear.6362d` | 23 | ceyear_6362d | [型号卡片](../devices/measurement-analyzers/ceyear-6362d.md) |
| Microchip 53100A | `microchip.53100a` | 10 | phase_noise/am_noise/stability/streaming/timed_phase | [型号卡片](../devices/measurement-analyzers/phase-noise-53100a.md) |
| Joinwit JW8105 | `joinwit.jw8105` | 6 | jw8105-power | [型号卡片](../devices/measurement-analyzers/joinwit-jw8105.md) |
| 芯明天 XMT（完整型号待核） | `coremorrow.xmt` | 8 | 外部仪器测量输出 | [型号卡片](../devices/power-supplies/coremorrow-xmt.md) |
| 芯明天 E70.D3S-L 压电控制器 | `coremorrow.e70_d3s_l` | 7 | 外部仪器测量输出 | [型号卡片](../devices/power-supplies/coremorrow-e70-d3s-l.md) |
| RIGOL M300 | `rigol.m300` | 20 | scalar | [型号卡片](../devices/measurement-analyzers/rigol-m300.md) |
| 盘古 KT616R | `pangu.kt616r` | 1 | scalar | [型号卡片](../devices/measurement-analyzers/pangu-kt616r.md) |
| K+K FXE / FXE2 | `kplusk.fxe` | 3 | scalar:frequency | [型号卡片](../devices/measurement-analyzers/kplusk-fxe.md) |
| Keysight / Agilent 53220A | `keysight.53220a` | 15 | scalar:frequency | [型号卡片](../devices/measurement-analyzers/keysight-53220a.md) |
| 光梳地检泵浦驱动 | `custom.optical_comb_pump` | 7 | scalar | [型号卡片](../devices/temperature-load-drivers/pump-driver.md) |
| DC / CH3 / CH4 开关板 | `custom.dc_switch` | 5 | 外部仪器测量输出 | [型号卡片](../devices/temperature-load-drivers/dc-switch-board.md) |
| NI 9230 (BNC) | `ni.9230` | 1 | scalar | [型号卡片](../devices/measurement-analyzers/ni-9230.md) |

## MCP 指标处理

型号按实际输出的数据契约引用共享指标。输入和参数见[远程指标处理规范](../architecture/remote-metrics.md)。

| 设备类型 | 注册 ID | 指标及版本 |
| --- | --- | --- |
| 光功率计 | `joinwit.jw8105` | `optical_power.fluctuation` v1、`optical_power.reference_deviation` v1 |
| 光功率计 | `thorlabs.pm100d` | `optical_power.fluctuation` v1、`optical_power.reference_deviation` v1 |
| 示波器 | `lecroy.9254` | `voltage.waveform_statistics` v2 |
| 示波器 | `lecroy.9404m` | `voltage.waveform_statistics` v2 |
| 示波器 | `pico.6404e` | `voltage.waveform_statistics` v2 |
| 示波器 | `rigol.dho924` | `voltage.waveform_statistics` v2 |
| 示波器 | `rigol.ds1202ze` | `voltage.waveform_statistics` v2 |
| 示波器 | `rs.rtm3004` | `voltage.waveform_statistics` v2 |
| 示波器 | `rs.rto64` | `voltage.waveform_statistics` v2 |
| 相噪仪 | `microchip.53100a` | `phase_noise.at_offset` v1 |
| 相噪仪 | `rs.fspn26` | `phase_noise.at_offset` v1 |
| 频谱仪 | `ceyear.4959e` | `spectrum.peak_and_snr` v1 |
| 频谱仪 | `keysight.n9030a` | `spectrum.peak_and_snr` v1 |
| 频谱仪 | `rigol.dsa815` | `spectrum.peak_and_snr` v1 |
| 频谱仪 | `rs.fph` | `spectrum.peak_and_snr` v1 |

## 未实现 / 待补项

通用协议错误处理与已注册功能可进入实测。下列功能尚未作为真实能力开放，调用返回 `unsupported`，不能仅靠配置开启：

- 函数发生器复杂序列编辑；SMA100B 未注册的选件专用功能（频率、扫频边界和功率范围已按实机查询适配）。
- 电源斜率、触发链以及未核实型号的远端采样/列表（SPD4306X 已实现列表与 CH2/3 远端采样）。
- 示波器分段逐段时间戳、多帧/数学波形导出；Pico 无间隙无限 streaming。
- 频谱仪前置放大与带宽/信道功率应用；网络分析仪分段表写入及完整校准向导。
- PM100D 校准证书导出；未知厂家设备真实协议。

这些是后续能力扩展任务，不标记为硬件不具备。

| 原始条目 | 状态 |
| --- | --- |
| PSW160 | 待补信息：Manufacturer and complete suffix required |
| DS1202Z | 待补信息：Confirm exact suffix; DS1202Z-E adapter is deliberately not an alias |
| GOCA-8-NK2603212 | 待补信息：Manufacturer/protocol required |
| multi-channel optical power meter | 待补信息：Model and protocol required |
| temperature_controller | 待补信息：Model and protocol required |
| other electronic loads | 待补信息：Exact model and protocol required |
| other optical_spectrometers | 待补信息：Exact model and protocol required; Ceyear 6362D has an independent module |
