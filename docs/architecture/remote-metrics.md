# 远程指标处理与自动采集

指标处理复用桌面 Runtime、设备会话与 MCP。型号通过 `metric_profiles` 声明支持的处理项，客户端根据返回的指标值和质量执行试验判定。当前型号绑定见[生成矩阵](../generated/capability-matrix.md#mcp-指标处理)。

## 型号契约

在型号 `DEFINITION.metric_profiles` 引用 `MetricProfile`，通过唯一 `devices/catalog.py` 生效。根据型号实际可保存的测量数据选择共享指标，按物理量、单位、横轴和记录形态校验输入。测试示例见 [test_agent_metrics.py](../../tests/integration/test_agent_metrics.py)。

| 处理项 | 适用数据 |
| --- | --- |
| `voltage.waveform_statistics` v2 | 示波器单帧电压波形，样本 V、时轴 s，逐通道返回均值、峰峰值、含直流分量的 RMS 和总体标准差（`ddof=0`） |
| `optical_power.fluctuation`、`optical_power.reference_deviation` | 光功率计的 W 或 dBm 标量帧，计算前统一换算为 W。波动需至少两个读数，参考偏差按通道传入参考功率 |
| `spectrum.peak_and_snr` | 射频频谱仪的单条 dBm 扫频轨迹，频率轴为 Hz |
| `phase_noise.at_offset` | 相噪仪单帧 dBc/Hz 曲线，正偏频轴为 Hz |
| `temperature.stability` | 温控仪同一通道的温度标量序列。算法已实现，真实温控仪型号待接入 |

上述已注册处理项通过 `start_experiment` 或 `start_processing` 接收已保存记录。采集窗口由对应型号的采集接口定义，例如 RTM3004 的现有导出窗口和 DHO924 的 `screen` 模式。

每项定义包含稳定 `id`、算法 `version`、说明、继承 `MetricParameters` 的严格参数模型、命名指标及固定单位、`process(source, parameters)`。参数默认值展开后用于缓存身份；改变算法或算法所依赖的解释必须更新版本。所有声明指标都须返回 `MetricValue`：有限数值和质量；无法计算时为 `None/unavailable`，不填零或 NaN。最多 128 项指标，结果文件不超过 256 KiB，不返回曲线数组。模拟来源的有效数值始终标记 simulated。

声明 `per_channel_metrics=True` 的处理项将指标定义作为每通道的模板。服务端按已核验的实际通道展开指标名，形如 `ch9.fluctuation_percent`，并检查总指标数。客户端可从 `get_processing_capabilities` 的 `per_channel_metrics` 字段识别这类处理项。

`MetricInput` 只提供原始记录元数据、完整性、可重开帧迭代器、取消检查和进度回调。迭代器按原精度读取统一测量格式；处理器须有界读取并定期检查取消，纯 CPU 循环也要主动检查。处理器只消费测量帧及算法参数。通用算法可跨型号复用，型号专属数据解释与能力绑定留在型号包。

可选 `capture_parameters` 与 `capture` 必须同时声明。纯方案函数返回 `CapturePlan`，支持单帧 `single`、固定帧数 `count`，以及由型号现有 `run_acquisition` 管理结束的 `finite`；后者必须给定 duration。无限连续采集仍使用 `start_recording`、`stop_task` 后单独处理。开始自动流程前验证全部参数、采集/处理/结果权限及输出与初始化权限；不自动连接、设置额外参数或扩大授权。

## 一次采集多通道与直接判读

`get_capabilities.data_sources[]` 包含 `sample_form` 和 `channel_selection`。后者的 `channels` 是当前授权能访问的通道，`max_count` 是一次请求的上限。多通道采集按型号的 `DeviceDefinition.multi_channel_sources` 登记数据源键，同一轮必须由一条授权覆盖全部所选通道。旧服务没有这些字段时，客户端按单通道使用。

单点数值数据源可用 `acquire_once` 提交 `points=1` 和 `channels`。客户端等任务完成并确认记录 ID，再从本轮任务的 `result.measurements` 按通道和物理量匹配唯一读数，检查单位、质量及点数。此方式无需指标处理权限。曲线走记录和指标流程，逐通道指标保持 `chN.<指标>` 命名。

## 接口与生命周期

| 工具 | 主要参数及行为 |
| --- | --- |
| `get_processing_capabilities` | 使用 `grant_id` 和 `device_id` 查询型号内置的指标处理项。 |
| `list_recordings` | `grant_id`，可选 `device_id`、`recording_id`、`offset`、`limit`。每页默认 50 条，最多 200 条。返回记录 ID、类型、核验状态、可用性及已核实的通道、帧数和完整性 |
| `start_processing` | `grant_id, device_id, request_id, recording_id, profile_id`，可选 parameters、allow_partial、force |
| `start_experiment` | 使用 `grant_id, device_id, request_id, profile_id`，可选 `parameters`。通过 `recording_ids` 或 `capture_parameters` 选择输入。 |
| `list_processing_results` | `grant_id`，可按 device_id、recording_id、profile_id 过滤 |
| `get_processing_result` | 使用 `grant_id` 和 `result_id` 读取已保存的指标。 |

任务提交后，将响应的 `data.id` 传给 `get_task_status.task_id`。通用 state 包括 accepted/running/stopping/completed/partial/failed/interrupted/cancelled。`phase` 区分 queued、acquiring、saving、validating、processing、publishing、completed 或 reused。progress 是处理器提供的 done/total。completed 只表示任务完成，partial 和每项 unavailable 必须由调用方单独判读。

记录列表按元数据、摘要和源文件时间及大小复用已核验结果，`verification` 分别标记 `cached`、`verified`、`unverified` 或 `changed`。每页最多为四份合计不超过 8 MiB 的新记录或变更记录使用空闲指标线程核验。遇到 `verification_required` 可用 `recording_id` 单独查询。线程繁忙或五秒内未完成时返回 `verification_pending`。未能核实通道范围的待核验项只向整机授权显示。处理前仍逐项完整校验原始文件。单份损坏记录可返回 `recording_unavailable`，其余记录仍可列举。

`recording_ids` 接收 1 至 4096 个不同的记录 ID，与 `capture_parameters` 互斥。多个输入要求处理项声明 `supports_multiple_recordings=True`，记录均来自同一台授权设备且各含一帧。算法从 `MetricInput.frames()` 按提交顺序逐帧读取，并可用 `MetricInput.recording_ids` 获取完整来源。多条记录的结果以首条 `recording_id` 为索引，另存有序的 `recording_ids` 和包含全部记录内容的组合指纹。查询 `list_processing_results` 时按首条记录 ID 过滤。

一个指标线程、最多九个在途任务（一个执行和八个等待）。提交阶段只检查身份、参数、收尾摘要及文件版本快照；完整文件校验、实际通道授权和算法均在有界后台执行，返回任务 ID 不代表数据已通过验证。验证完成前任务可见性绑定提交授权的完整通道范围，之后收窄到源文件实际通道。同授权通道范围、同输入、同算法版本和有效参数的处理正在执行时，非 force 请求引用已有任务，并登记各 request_id 的防重关联。相同 request_id 不同参数拒绝。重复计算默认复用完整结果，force 另存新结果。若共享任务的原授权撤销，它会停止，加入者不会扩大其权限。

客户端断线不取消任务；`stop_task` 协作取消处理或停止本任务自有采集，并等待原始记录收尾，不停止其他设备任务。排队取消不会运行算法。软件退出等待已接受 I/O 和计算器协作退出；重启后未完成任务记为 interrupted，不重放。授权在运行期间无时间限制，撤销或重启后失效。

## 记录、授权与结果

规范记录须保存版本、run_id、device_id、adapter_id、厂家和型号。有可读序列号时按序列号匹配，无可读序列号时按采集会话保存的连接地址与当前授权映射匹配。缺少这两种凭据的旧记录无法远程处理。记录 ID 由 device_id 与 run_id 派生，重命名、移动及算法更新不改变；重复 ID 的多目录副本报冲突。

仅从本机已登记的数据目录检索，客户端用记录 ID 引用数据。查看和选择记录需要当前 view/results 授权。执行普通处理项另需 process，并检查源文件实际全部通道。自动采集还检查 acquire 或 record、必要的 output_trigger/acquisition_setup。桌面自动授权包含 process。解析或校验失败标记不可用，未完成保存的记录拒绝处理，不完整来源仅在声明 supports_partial 且请求 allow_partial 时允许。

原始输入指纹包括文件内容、相对名称与大小，不以绝对位置或修改时间作为内容身份。处理前后复核，排队期间变化也拒绝；不把处理结果和自动 CSV 纳入原始输入。公共目录预约与桌面处理、重命名、移动、回收站操作互斥，批量记录按整个批次保护。

直接连续采集在 `acquisition-events.jsonl` 保留结束证据：是否达到声明结束条件、请求帧数、停止及错误。有限任务提前停止、失败和通信缺口不会因为已保存的帧本身有效而被视为完整；后续分步处理同样要求显式允许不完整记录。

小型结果保存在采集目录 `指标结果/<结果ID>.json`，包含 schema_version、记录/资产身份、实际通道、原始指纹、处理项/版本、有效参数、完成时间、来源完整性与质量、命名指标（value/unit/quality）。原子发布成功并登记索引后才报告结果；失败不覆盖已有结果。数据库只维护文件引用及校验索引，移动后从稳定记录 ID 更新位置。历史结果不因算法下线被删除；读取不要求仪器连接或处理器仍存在，也不隐式重新计算。

## 验证边界

软件回归使用 Mock 验证生产型号的注册、采集保存、指标计算、结果读取及 MCP 连接器，也用测试专用能力覆盖缓存、权限、取消和重启。真实设备验收按[留档规范](../testing/records.md)执行。
