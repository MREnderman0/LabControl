<!-- Generated from an independent device package; edit its README.md. -->

维护源：[包内 README](../../../src/lab_control/instruments/devices/thorlabs_kdc101/README.md)。修改维护源后重新生成。

# Thorlabs KDC101 + PRM1-Z8

## 能力与协议

独立标识 `thorlabs.kdc101`，归入“运动控制”。每个串号是独立单轴资产，支持 position、motion_status 回读，以及 move_absolute、home、stop。没有连续采集数据源、步进、相对移动、速度、加速度、回差、PID 或校准修改。

依据[官方 KDC101 C API 头文件](https://github.com/Thorlabs/Motion_Control_Examples/blob/main/C%2B%2B/Kinesis/KCube/KDC101/Thorlabs.MotionControl.KCube.DCServo.h)及已安装 `Thorlabs.MotionControl.C_API.chm`。DLL 使用 cdecl、固定宽度整型和 pack(1) 结构。SDK 命令返回只证明受理；位置、停止及到位来自后续新鲜状态。

## 连接与驱动

使用 `kinesis` 原生 USB 传输，复用已安装 `1.14.59.26708`，不切换 USB 驱动。组件登记为 `thorlabs-kinesis`；固定版本安装材料的来源、哈希、许可和干净机器验收尚待补齐，不将现有安装可运行视为完整离线安装包通过。

资源形式为 `KINESIS::SERIAL`。发现只调用 TLI 枚举，不 Open、LoadSettings、Home 或加载默认配置。连接读完整硬件型号、串号、固件，并按该串号读取已安装 XML 的 PRM1-Z8 配套记录。

## 范围与约束

PRM1-Z8 配置换算为 `512 × 67 / 17.87` 计数/度，最小计数约 0.00052093°。校核 XML 中型号、角度单位、换算及 0～360° 行程；配置不足保持只读。角度换算来源明确标为串号配套的安装配置，不冒充硬件自识别的执行器型号。

未调用 LoadSettings 时，SDK 的 GetMotorParamsExt / GetRealValueFromDeviceUnit 可能返回未初始化数据，不能用于推断比例。本实现不调用它们，直接使用已核对的配套比例将绝对角度转换成原始计数；不加载或下发默认参数。

每次写入前读实际速度、加速度、回零参数、限位与回差，保留原值。未回零拒绝绝对定位；回零仍要求输出授权。反向定位按现有正回差补偿计算完整路径，超出行程拒绝。软件没有自动重发、重连续动或隐式回零。

静止时 Kinesis 可能不发状态变化事件，因此不能用“缓存值相同”或事件缺失证明新鲜。位置和状态逐项请求，核对 SDK 接收时间更新，超时不显示为新读数。到位要求新鲜位置在目标两个计数内且运动位清除；硬件往返验收另要求连续三次稳定。

## 界面接入

路线 B：公共 MotionControlPage，石墨主题，只用组件库（Card、PageHeader、BigReadout、RangeBar、ReadoutStrip、ParameterEditor）。页头为设备下拉卡和常驻“停止运动”；下方两张等高卡：“实际位置”显示控制器回读角度、运动状态、行程条（目标位置标记，越界目标同样标出）以及序列号、原始计数和坐标有效性；“绝对定位”含目标角度（标题行右侧为范围）、提示与受理反馈，底部为“回零”和“执行定位”。宽度低于 720 逻辑像素时两卡上下堆叠。目标输入为空，只有点击执行才发送。回零经明确确认；停止始终通过同一设备资源锁和会话通信队列，不绕过物理句柄所有权。

公共 safe_stop 标记默认为关闭，仅 stop 开启。连接仍可用但普通操作因不确定状态或过期范围被禁止时，停止允许发送，无需普通范围刷新。停止受理不表示设备已停止，也不解除原有故障门禁。

## 测试入口与验证范围

软件入口：`python -m pytest src/lab_control/instruments/devices/thorlabs_kdc101/tests`。覆盖 ABI、计数换算、范围、回差路径、未回零、串号隔离、新鲜读数、非阻塞受理、停止、断连、写超时、恢复失败和 MCP 去重。

[硬件入口](../../../src/lab_control/instruments/devices/thorlabs_kdc101/hardware/README.md)使用正式项目会话与资产锁。2026-12-06 经用户追加“可以回零”授权，两台实机逐台完成回零、9.99978195° 定位往返、原始基准计数恢复及最终回零。恢复依据为三次新鲜读数稳定且偏差不超过两个计数；两台最终计数均为 0。现有 1920 计数回差补偿未修改，测试先在约 2° 建立安全基准以留出反向补偿空间。

随后两台逐台通过独立的运动中停止验收：确认运动状态后经 MCP 公共服务发送停止，核对停止、恢复基准、最终回零；重复请求返回同一任务，没有重复停止。结果不是外部角度精度标定。具体串号、SDK 调用、原始状态、请求、恢复及最终状态只在运行目录保存。

## MCP 支持范围与扩展方式

公共查询、读取、预览、应用工具暴露 position、motion_status、move_absolute、home、stop，数据源为空。定位和回零要求 apply 与 output_trigger 授权；停止仅需限定设备的 apply 授权。重复 request_id 不会重发运动命令。

新增执行器或参数须核定对应配置、路径和单位；不通过通用旋转台名称猜测配套型号，不导入其他型号包。

## 注册能力（自动生成）

范围、单位及命令来自当前注册定义；资产级实测结果见运行目录。

| 操作 | 参数 / 单位 / 范围 | 作用域 | 方向 | 额外确认 | 状态 |
| --- | --- | --- | --- | --- | --- |
| `position` | value: number deg [None, None] | 整机 | 读 | 无需 | 软件已实现；实测按资产查证 |
| `motion_status` | 无 | 整机 | 读 | 无需 | 软件已实现；实测按资产查证 |
| `move_absolute` | value: number deg [0, 360] | 整机 | /写 | 点击即发送 | 软件已实现；实测按资产查证 |
| `home` | 无 | 整机 | /写 | 需要 | 软件已实现；实测按资产查证 |
| `stop` | 无 | 整机 | /写 | 无需 | 软件已实现；实测按资产查证 |
