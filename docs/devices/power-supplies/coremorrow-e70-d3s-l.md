<!-- Generated from an independent device package; edit its README.md. -->

维护源：[包内 README](../../../src/lab_control/instruments/devices/coremorrow_e70_d3s_l/README.md)。修改维护源后重新生成。

# 芯明天 E70.D3S-L 压电控制器

独立适配器 `coremorrow.e70_d3s_l`，归入电源类别。面向已核对的三通道恒压版及角度执行器配置；当前固件回读为 3.6.46、配套系列为 S37。仪器序列号及 S37 完整子型号仍待铭牌核对，USB 桥序列号、服务标识均不冒充仪器序列号。

## 能力与协议

| 操作 | CH1 / CH2 | CH3 |
| --- | --- | --- |
| `angle` | 闭环、数字输入时设置绝对角度，mrad | 拒绝 |
| `voltage` | 开环、数字输入时设置绝对电压，V | 拒绝 |
| `measured_angle` | 实际角度回读，mrad | 不提供 |
| `measured_voltage` | 实际电压回读，V | 只读恒压通道 |
| `loop_mode` | 独立读取／切换 OPEN、CLOSED | 仅回读 |
| `input_source` | 读取 DIGITAL、ANALOG | 只读 |
| `device_config` | 控制器、固件、服务标识、配套系列、传感器及范围 | 整机配置 |

帧为 `AA address total_length B3 B4 payload XOR`。公共模块仅处理帧及串口传输，型号之间不交叉导入。模型代码查询 B3=78 返回 26；配置 80、配套 82、服务标识 45、单位 53。厂家头文件中的旧型号查询编号 100 与本机固件不一致，不能用于此版本。

逐通道模式查询 19（C/O），输入来源 21（D/A），角度 6、电压 5，模式写入 18。闭环角度单点写入 1，开环电压单点写入 0。数值为符号、整数、两字节万分位小数；本版正向设值分辨率 0.0001 mrad 或 V。0.001 mrad 可精确编码为十个单位。厂商 DLL 的写入编码在禁止打开串口、拦截写出的位置进行离线核对；运行时不加载此 DLL。

## 范围与约束

范围从本机 31/33（电压下／上限）、35/27（角度下／上限）回读。当前 CH1/2 为 0～10 mrad 和 0～120 V；CH3 为 120～120 V、0～0 mrad。声明值只供离线展示，连接后校验一律使用本机范围及额外配置限值。负值、不精确编码、NaN、越界、模拟输入以及模式不匹配均拒绝；CH3 在任何模式下均拒绝写入。

实际反馈与命令目标分开。未找到独立目标寄存器查询；软件只保留本连接会话已核对的命令回执，不把反馈、历史草稿或启动的 0 当成当前设定值。回执由公共会话维护，切换页面后保留，GUI 与 MCP 写入使用同一记录；重连不继承，模式写入或结果不确定的写入使本路旧目标失效。角度回读容差 0.003 mrad、电压 0.02 V 是有界等待的反馈比较容差，不是精度、分辨率或运动检测保证。

扫描及连接不写配置。每次写入只发送一帧，不自动重试；超时、回读失败或未稳定使后续写入禁用，需要重连并重新核对。模式变化清除旧目标记录，失败后显示实际回读或未知状态。开闭环无扰切换尚未确认，实机验收不切换模式。

## 连接与依赖

USB 串口或 VISA ASRL，9600 baud、8N1、无流控及无终止符；地址默认 1，显式 `address=<n>` 只允许 1～255，拒绝广播。运行复用项目 pyserial/PyVISA 和 `serial-interface` 组件，无新增依赖及应用 EXE。

USB VID/PID 0483:0002 仅用于候选发现。共享串口探测读取配置后，由目录中注册的配置匹配器选择候选型号，再核对型号代码、角度单位、三通道恒压配套。当前匹配器保守覆盖已观察配置，不以桥标识确认型号；未知配置可手动选择本适配器，连接时仍完整核验。旧 E00 配置继续走原适配器。

## 界面接入

采用路线 B：扩展公共 `PowerSupplyPage` 的模式相关物理量能力展示，目录工厂仅路由到该公共页，不包含型号专属界面或样式。使用组件库 Card、Dot、Pill、BigReadout、RangeBar、Segmented、ParameterEditor 和石墨主题，卡片骨架见设计规范“定位或单一设定量的通道卡”。三个通道一行三列、等宽等高：顶部通道色点和同步状态；主读数为实际角度或电压；范围条显示回读在当前范围（0–10 mrad 或 0–120 V）内的位置，目标草稿以琥珀三角标出，越界变红；控制模式用分段控件，读回未知时不选中，切换须确认并以读回为准；目标输入为空白草稿，单一单位作为固定后缀，范围在标题行；底部左侧为本会话已发送目标与时间（不从反馈推断设定值），右侧为应用按钮。CH3 只显示恒压只读说明和回读。无步进功能。模式、单位或连接变化清空不适用草稿；过期、断连、忙碌及异常禁用写入；写入失败或部分完成在卡内提示，不自动重发。

## 测试入口与验证范围

### MCP 入口

公共 MCP 使用 `list_devices`／`get_device_state` 查看设备及会话，`get_capabilities` 返回上述七项操作在各通道的实时可用性、可写性和配置范围。`read_parameters` 可读取 `measured_angle`、`measured_voltage`、`loop_mode`、`input_source`、`device_config`；`angle` 和 `voltage` 为只写目标，不提供当前设定值回读。

写入先调用 `preview_change`，再以唯一 `request_id` 调用 `apply_change`；预览绑定当前连接及配置版本。角度、电压和模式写入均需要 `apply` 与 `output_trigger` 授权，读取需要相应的查看／参数读取授权。通道、模式、数字输入、范围及写后核对规则与 GUI 相同，CH3 写入无法通过预览。协议虽支持逐路模式切换，实机无扰切换仍未验证。

本型号没有采集数据源（`data_sources` 为空），不提供连续监测、记录、波形、轨迹、步进、PID 或校准能力。通用 MCP 工具列表中的采集工具不代表此型号可用。上述能力经公共 Agent 服务与模拟协议测试核对，不代表当前远端已启动 MCP 服务或已授予写入权限。

### 软件与硬件验收

界面状态、分辨率／缩放及软件检查见[验收记录](../../../design/reviews/2026-12-06-e70/README.md)。

```powershell
.venv-dev\Scripts\python.exe -m pytest src/lab_control/instruments/devices/coremorrow_e70_d3s_l/tests -q
.venv-dev\Scripts\python.exe -m lab_control.instruments.devices.coremorrow_e70_d3s_l.hardware.acceptance --resource COM_PORT --asset MANUAL_ASSET
```

硬件入口见 [hardware/README.md](../../../src/lab_control/instruments/devices/coremorrow_e70_d3s_l/hardware/README.md)。协议及模拟覆盖帧校验、单位、模式／范围、通道隔离、CH3 拒绝、过期读数、断连、写超时不重发和恢复失败。脱敏真实查询样本与厂家 SDK 编码断言位于 tests。实机结果以运行目录逐批次的 results.json、summary.json 和原始通信为准，不从软件测试推断整机通过。

## 已知限制及扩展方式

2026-12-06 正式会话只读连接、状态及重连通过。首次 +0.001 mrad 测试因基线峰峰值 0.0015 mrad 受阻，零写入的原始批次保留。用户随后明确授权 +0.01 mrad：CH1 基线 4.2188 mrad，目标 4.2288 mrad，写后回读 4.2289 mrad；恢复基线后中位回读偏差 0.00005 mrad，位置回读恢复通过。原始通信确认只有 CH1 微调与恢复两条写入，CH2/CH3 无写入，CH1/CH2 保持数字闭环。反馈变化高于基线噪声，但没有外部位置测量，也不能证明原设定值恢复。实机模式切换仍未验证。

不实现步进、波形、轨迹、PID、校准、输入来源修改或 CH3 控制。未核定配套执行器的机械角范围、光束偏转倍数、负载带宽、绝对精度及外部输出。配置中的放大器带宽不能代表带负载角度响应。未确认原设定值时只能报告位置回读恢复；小于反馈噪声的变化不宣称实际运动。

新增能力须在本包补充官方协议、范围、模拟与跨层测试及硬件验收入口；共享帧变动同时回归 E00。

资料：[厂家 E70 系列手册](https://www.coremorrow.com/TEST-RECORD/E70-PiezoControllerxin.pdf)、[厂家 E70.D3S 参数表](https://www.coremorrow.com/uploads/image/files/PIEZO-CONTROLLERS/E70.D3S_Piezo_Controller-Specs.pdf)。这些系列资料不替代本机恒压版配置。型号命令依据已安装 Control Software 25.09.26 的 XMT_DLL_SER.h、DLL 离线编码和固件 3.6.46 的原始回包交叉核对。

## 注册能力（自动生成）

范围、单位及命令来自当前注册定义；资产级实测结果见运行目录。

| 操作 | 参数 / 单位 / 范围 | 作用域 | 方向 | 额外确认 | 状态 |
| --- | --- | --- | --- | --- | --- |
| `angle` | value: number mrad [0, 10] | 通道 | /写 | 需要 | 软件已实现；实测按资产查证 |
| `voltage` | value: number V [0, 120] | 通道 | /写 | 需要 | 软件已实现；实测按资产查证 |
| `measured_angle` | value: number mrad [0, 10] | 通道 | 读 | 无需 | 软件已实现；实测按资产查证 |
| `measured_voltage` | value: number V [0, 120] | 通道 | 读 | 无需 | 软件已实现；实测按资产查证 |
| `loop_mode` | value: enum  OPEN/CLOSED | 通道 | 读/写 | 需要 | 软件已实现；实测按资产查证 |
| `input_source` | 无 | 通道 | 读 | 无需 | 软件已实现；实测按资产查证 |
| `device_config` | 无 | 整机 | 读 | 无需 | 软件已实现；实测按资产查证 |
