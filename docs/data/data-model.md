# 数据模型与运行文件（0.3.0）

实机验证的原始批次与派生摘要遵循[记录规范](../testing/records.md)。`summary.json` 和 `overview/` 仅用于离线证据检索，不参与库存状态、会话或控制判断；原始通信、快照和恢复文件保留原样。

身份、能力及测量定义在 domain/instruments.py，连接值对象在 domain/connections.py，不可变帧与容量校验在 domain/frames.py，记录完成证据在 domain/recording.py。原 application 导入路径保留兼容，存储层直接依赖领域契约。持久化由 storage/repository.py 等存储模块完成。新记录统一使用设置中的数据保存一级目录；新记录的工作区标识为 `general`，不增加目录层；旧接口仍接受 `electronic`、`optical` 元数据。历史 data/electronic 与 data/optical 保留原样。

`AcquisitionRequest.consistency` 支持 `full`、`live`、`stream`，默认 `full`；`stream` 需要本次运行的非空 `context_id` 且不能启动物理扫描。批次 `validation=cached` 表示曲线为新读取、配置沿用已有快照，`settings_timestamps` 保留原时间。连续记录缓存帧在 `performance.acquisition_context_id` 中带来源编号，监测缓存不具备记录来源；不能把后者当作完整记录帧。手动显示快照可导出监测缓存及 live 帧，但保留原校验级别、时间及配置来源，不升级为 full。`_session_configuration_version` 和 `monitor_*` 是软件调度元数据，不是仪器读回。历史文件保持原样。

`AcquisitionRequest.duration`（秒）和 `sample_rate`（samples/s）为可选字段，给定时必须为有限正数；旧请求省略后保持原行为。有限任务还需由型号校验档位、时长与点数上限，未声明支持的适配器明确拒绝。它们不表示界面刷新或写盘间隔。公共会话通过型号的 `run_acquisition(request, stop)` 接收有效批次，逐帧保存，禁止同时指定 `count` 或抽帧保存间隔；收尾语义见[监测一致性规则](../architecture/live-acquisition.md)。型号专属的完成标记、实际样本数、坐标来源与统计方法随配置/元数据保存，定义留在型号包。

会话快照 `controlsLocked` 只表示本软件连续采集/记录期间的参数锁，包含有限任务及二进制收尾，纯监测为否；不代表仪器物理面板被锁定。后台 CSV 转换不延长该锁。`acquisitionPreparation` 和运行日志记录可选二进制初始化的前后格式、字节序、写入是否尝试及成功/失败状态；不会删除失败后的最后可确认状态。

## 实际存储结构

    %LOCALAPPDATA%/LabControl/       # LAB_CONTROL_HOME 可覆盖
      config/                         # 用户自行保存的 UTF-8 TOML
      inventory.sqlite3               # WAL 模式
      logs/YYYY-MM-DD.jsonl           # UTF-8 审计
      data/                           # 未配置时的新记录根目录
      reports/<UUID>.json
      simulation/                     # --mock 独立存储

用户选择的数据保存一级目录（默认是运行目录下的 data）：

```text
一级目录/
  单设备采集/YYYY-MM-DD/
    HH-mm-ss-SSS_型号_序列号_continuous_批次标识/
      记录说明.txt
      数据_00001.csv
      帧索引.csv                 # 连续数组数据需要
      _raw/
        recording.json
        segment-00001.sqlite3
        summary.json
        analysis-checkpoint.json
    HH-mm-ss-SSS_型号_序列号_single_frame_批次标识/
      记录说明.txt
      数据_00001.csv
      _raw/
        recording.json
        snapshot.json
        samples.npz
  批量采集/YYYY-MM-DD/HH-mm-ss-SSS_batch_批次标识/
    型号_序列号_采集类型_记录标识/
```

日期使用接收操作时的电脑本地日期，同一天共用日期层。每次记录独立创建末级目录，时间精确到毫秒，随机标识防止重名覆盖。型号及序列号清理 Windows 非法字符、保留名及尾部空格/句点；缺失时使用适配器、稳定设备 ID 或明确的未知占位。原始身份仍完整保存在 recording.json。

storage/paths.py 的不可变 `SaveContext` 固定根目录、带时区开始时间、身份、设备 ID、适配器、模式、类型和记录标识。实时监测总览一次启动至少两台有效勾选设备时，创建一个共用根目录、开始时间及批次标识的 `BatchSaveContext`，经监测服务传给每台设备的记录上下文；数据位于同一个批量采集目录的设备子目录。再次启动创建新批次，即使开始时间相同也不会复用旧目录。设备页单独启动、总览只勾选一台及单帧保存仍使用单设备目录。构造上下文不创建目录或曲线文件，各设备的目录准备仍在后台执行；单台失败不改存到单设备目录，也不阻止其他设备保存。

保存上下文同时固定 `slot`（稳定槽位 ID，如 `optical_power_meter:1`）和 `slot_label`（显示名，如 `功率计1`），两者写入 `_raw/recording.json`。仓储按设备 ID 读取接受保存操作时的通用绑定；通用键不存在时兼容请求模式的历史绑定，显式空绑定不回退。槽位显示名与 UI 共用领域层定义。有绑定时目录在型号前加槽位名，记录说明、分析 CSV 及曲线帧索引增加“设备槽位”；未绑定的 CSV 不增加该列。记录开始后的改绑、后台转换及离线导出不能重新读取当前槽位替换原标注；旧清单缺少该字段时不推测历史绑定。

`Repository.export()`、`create_recording()` 和 `Recording` 可选接收 `context`；未传入时仍支持原调用方式并生成新目录。仓储接口省略 `mode` 时使用上下文的标签，没有上下文则默认 `general`；显式标签与上下文不一致仍拒绝。界面保存当前帧、兼容的新读帧导出、连续记录及 CLI 在接受操作时建立上下文，再排队读取/写盘。修改根目录、跨午夜和后台 CSV 转换都不会改变已固定路径；单帧内容保留原帧时间及配置来源。

连续记录开始时立即独占创建目录、中文记录说明及 `_raw/recording.json`。清单版本 1 保存 `kind`、`mode`、`scope`、`run_id`、可选 `batch_id`、`device_id`、`adapter_id`、原始 `identity`、`started_local` 与 `started_utc`。`layout_version=2` 表示分析文件在顶层、原始文件在 `_raw`。目录布局和 SQLite 格式各自独立编号。缺少布局版本的历史目录按版本 1 读取，保存上下文可显式使用旧布局。准备失败明确报错并撤销记录状态及参数锁，不切换备用位置。无有效帧即停止仍保留说明、清单和零帧摘要，不产生曲线 CSV 或分段文件。

自定义目录只影响采集数据。真实与 Mock 的偏好分别保存在各自库存中；Mock 默认使用 simulation/data，自定义一级目录下则额外使用 simulation 子目录，设置页展示实际生效路径。不迁移库存、槽位、日志、配置、实机档案或历史采集文件。

进程锁固定在每用户 LabControl 根目录，防止换数据目录后启动第二个真实设备进程。`hardware.lock.owner.json` 只保存当前独占锁的 PID 和启动时间用于冲突提示，正常退出时删除，不能据此判断锁是否可用。SQLite 包含 inventory(id, document)、scans(id, document) 和新增 workspace(id, document)，document 为 UTF-8 JSON。新增表不改变旧库存/槽位格式；会话驻留内存，旧记录不能当成当前已连接。

## 原始数据保存契约

所有型号通过公共 SaveContext、Repository.export 或 Recording 保存统一 MeasurementBatch；型号不得另建不受索引管理的常规采数目录。必须保留记录/设备/适配器标识、完整身份、原精度值及 dtype、实际坐标与单位、通道、解释数值所必需的配置、时间与其来源、质量、缺口和收尾证据。型号专属字段有定义才放入 configuration/metadata，不以 UI 显示精度舍入、不为缩减体积抽样，不凭主机时间推测仪器同步。已有诊断/通信证据不盲删；后续新增大体积调试副本须说明用途，默认不保存。

新单帧使用 `snapshot_format_version=2`：snapshot.json 只保存元数据与 `values_ref`、可空的 `axis_ref`；samples.npz 是唯一原始数值载体，仍带无需 pickle 的 metadata_json，支持档案单独读取。数组保持 dtype 和形状；无实际轴时不保存合成下标轴。缺少 NPZ、未知版本、无效引用或轴/数据长度不一致均报错，不把元数据当作有效数值。旧完整 JSON、旧 NPZ、平铺目录和连续 SQLite 仍可读，不重写历史文件。

单帧新增 summary.json 标记准备、二进制完成、CSV 完成或失败；连续记录继续使用原分段 SQLite 和配置去重。两者都保留自动 CSV；JSON 不再重复展开单帧大数组。未完成记录不能进入指标计算。完整 CSV 是面向人工分析的派生产物，指标计算直接读原始数据，不为了几个数值再生成全量 CSV、SQLite 缓存或 PNG。

直接连续采集以 `acquisition-events.jsonl` 的 `acquisition_started` / `acquisition_finished` 记录开始与收尾；结束项保存 complete、requested_count、requested_stop、error 和 cleanup_errors。缺少结束证据表示未收尾，计数不足、失败、有限任务提前停止和通信缺口均不能当作完整输入。

单帧的 `summary.json` 使用 `archive_sha256` 保存 `samples.npz` 的 SHA-256。连续记录摘要与直接采集结束事件分别列出已采集帧数 `acquired`、计划保存帧数 `planned_saves`、已接收帧数 `received`、已提交帧数 `committed` 和显式保存间隔 `record_interval`。定帧目标按成功采集帧数核对，另行核对按计划保存的各项计数。

计算后的少量命名指标存入采集目录的 `指标结果/<结果ID>.json`，原始记录不可因算法重算改变。每个结果包含输入指纹、算法版本、有效参数、单位及质量等复算/追溯信息；重复请求可直接读取，显式重新计算保留已有结果。该目录随整次采集移动，不能作为可随意删除的绘图缓存。协议与索引说明见[远程指标处理规范](../architecture/remote-metrics.md)。

## 页面工作区

workspace 使用键隔离，真实与模拟分别位于各自根目录：

- `current_mode`：正式界面固定为 `general`；原选择保存在迁移记录中。
- `function_slots/<mode>/<category>`：槽位 ID 到显示名称的映射。未保存时使用该类别默认项，显式空映射表示全部删除，不重新补回默认项。自定义 ID 为 `<category>:custom-<UUID>`；名称独立保存，同类别名称去除首尾空白后忽略大小写去重。新建和删除与绑定共用库存锁；已被当前工作区任何库存设备绑定的槽位不可删除。新建、删除均留审计，写入失败保留原映射；删后同名重建使用新 ID，历史采集上下文中的 ID、名称和旧偏好记录不改写。
- `data_storage/root`：用户选择的数据保存一级目录的绝对路径；缺省或 null 使用本运行目录的 data。保存前进行创建及写入/读回检查，失败保留原设置。
- `monitor_overview/all`：保存所有已连接可监测设备总览卡片的 `{enabled, interval}`。槽位存在时使用 `slot:general:<slot>`，未绑定槽位使用稳定设备 ID；不保存列数、仪器句柄或运行状态。采样间隔同时写入并以 `monitor-timing/general/<device>` 作为设备级 canonical 设置，设备页和总览修改后双向同步；旧的 `monitor_overview/electronic` 与 `monitor_overview/optical` 在启动时一次性兼容迁移。
- `monitor-timing/<mode>/<device>`：保存各类设备的采集 `interval` 和 `cadence`，正式界面使用 `general`。重启后恢复有效偏好，缺失或无效时使用类别默认；总览卡片的旧间隔不能覆盖已有设备级设置。旧 `record_interval` 和 `csv_interval` 字段仍保留兼容，界面固定逐帧记录及每 5 秒转换 CSV。
- `phase-acquisition/<mode>/<device>`：相噪定时采集的 `sample_rate`（samples/s）和 `duration`（秒），正式界面使用 `general`。按设备恢复并校验当前能力和范围，只恢复界面选项，不自动执行设置或开始采集。
- `monitoring_channels/optical_power_meter`：按光功率计功能槽位保存通道勾选列表；未绑定槽位使用稳定设备 ID。
- `draft/<mode>/<device_id>/<channel>/<operation>`：`fields` 保存原输入值及单位倍率，`rows` 保存数组草稿；成功应用后清除该项，失败保留。
- `demo_general_slots_initialized`：仅模拟入口首次初始化通用 A/B，避免再次启动覆盖用户绑定；原 `demo_slots_initialized` 键保留。

总览恢复不自动采样；列数根据当前内容宽度重新计算。只有当前已连接且存在数据源的设备显示卡片。

## 库存与资源候选

库存记录包括 id、displayName、identity、identityKey、adapterId、resources、config（主资源）、slots、candidates、discoveryState、driverStatus、lastSeenAt、lastProbeAt、lastError、probeReason 和 scanRunId。

candidates 以原始资源字符串为键，保留 candidateId、scanRunId、source、rawDescriptor、lastSeenAt、config、lastError、probeReason。同一物理设备的多个地址合并后不删除候选；合并前的空身份占位行可被吸收。存在冲突时保留原身份和 identityConflict，连接被禁用，不用新身份覆盖旧资产。

库存及候选新增 presenceState（present/not_seen/unreachable/unknown）；候选的 evidenceScanRunId 标识存在性证据批次，sources 按来源保留 scanRunId、observedAt、rawDescriptor。旧单来源候选在下次合并时兼容补入 sources，无需重建数据库。configured 的 observedAt 只表示配置被枚举，不刷新 lastSeenAt；真实本地枚举或身份成功才更新后者。仅 `metadata_only` 且没有型号/适配器的串口资源保留为待核对线索，不进入当前设备集合。对已有型号或身份记录，串口/USB 枚举后的身份探测失败保持 unreachable，不因历史身份进入当前设备集合。启动时仅在内存中将旧存在性置为 unknown，并去除旧 evidenceScanRunId，等待当前扫描/会话确认。

稳定 id 是持久化 UUID；可识别身份以厂家/型号/序列号匹配历史记录。序列号缺失时保持候选身份，不能因 COM/IP 相同证明是同一台设备。显示名与槽位保留。连接后才发现历史身份重复时保留 conflict，不在运行 worker 中偷偷更换设备 ID。

型号协议无法读出序列号时，明确选择的适配器和资源仍可并行建立会话；端口、别名和配置中的预期序列号分别承担占用隔离。预期序列号只作为用户资产标签和租约键，不能替代设备实际身份读回。

`slots` 使用通用键，例如 `{"general": "signal_generator:1"}`；旧 `electronic`、`optical` 键保留原样。缺少键代表尚无绑定记录，空字符串代表明确未绑定。身份合并不得用不同的历史选择覆盖显式空绑定；相互矛盾时保留冲突。同型号不同序列号不会继承槽位。无需新增表或重建旧库存。

`bind_slot(device_id, slot, mode, replace_device_id=...)` 的可选参数表示用户已确认替换的当前占用者；省略时占用仍报错，占用者变化时报 `slot_changed`，须重新确认。两台设备的任务状态和库存占用在同一锁定区间核对，仓储 `save_many()` 用一个 SQLite 事务提交双方记录，成功后才替换内存记录。事务失败不发布半完成状态；`slot_changed` 审计包含被替换设备 ID。

批量连接进度仅在内存保存，包含状态、总数、已处理数、`active` 在途设备列表、`queued` 排队数、`parallel_limit` 并发上限（当前为 4）和逐项结果；`current` 保留为在途名称的拼接摘要。逐项结果按原设备顺序排列，完成顺序可以不同；结果状态为 `connected`、`already_connected`、`failed` 或 `skipped`，附设备 ID、显示身份、原因、结束时间，已提交项还带开始时间。返回的进度与最终结果是独立快照；逐项结果及汇总写入运行目录审计日志。它们不改变库存格式、槽位或实机验收结论。

## 会话快照

snapshots 返回 stableDeviceId、sessionId、resource、adapterId、connectionState、activeTask、pending、lastStatus、lastError、identity。lastStatus 包含状态值和 UTC 时间。

0.3.0 增加 monitoring、recording、configurationVersion、controlPending。监测任务存在时会话持续 busy，批次间也不会误允许断开。recording 在在途记录或写盘尚未结束时继续为真，用于参数锁。控制前值来自已读回/已接受缓存，并写入 operation_requested.before；没有历史值时为 null，不虚构。

发现状态：unknown/identified/stale/unreachable/conflict。identified 要求当前存在证据与身份记录同时成立；仅保存历史 identity 不代表本次已发现。candidate 与 duplicate 是设计概念，本版候选通过 candidates 集合保存，重复资源通过合并或 conflict 表达，不增加虚假的连接状态。连接状态：connecting/connected/busy/degraded/error；没有会话即 disconnected。

`RecordingOutcome` 是不可变完成证据，包含路径、received/committed/converted 计数、binary_error、csv_error 和 pause_reason。它不改变旧 SQLite 或 CSV 文件格式；失败记录仍保留已提交文件和准确计数，不能将路径列表存在解释为整批保存成功。应用的记录对象集合仅保留在途任务和最后一批，历史结果以磁盘证据为准。恢复/清理审计写入失败时，AuditSink 在内存保留最近 32 项错误快照；这不是已经持久化的审计日志。

扫描失败、取消或部分 provider 失败不覆盖连接快照。只有完整成功覆盖的发现来源才能把未出现的资源标记 stale。configured 地址表示配置存在，不代表网络设备在线。

## 扫描记录

ScanRun 保存 id、startedAt、finishedAt、duration、state、providers 和 items。每个 provider 有数量、成功/错误及错误原因；每项有 device_id、resource、reason、error。开始、结束、provider、探测/缓存/跳过均写审计。

## 测量与质量

`MeasurementBatch.timing` 为可选对象；缺失代表历史记录未保存这些信息。版本 1 包含 `host_read_started_at`、`host_read_completed_at`（带时区的 UTC ISO8601）、`read_duration_seconds`（单调时钟耗时）与 `clock_source`；记录器添加 `recording_elapsed_seconds`，以本次记录创建时的单调时钟为起点。`timestamp` 对公共会话采集表示读取及校验完成时间，`time_basis` 明确这个含义。它不是物理触发时间，也不是写盘时间。系统时钟回拨可导致绝对 UTC 倒退，但不影响实际耗时和记录相对时间。

通道 metadata 的 `received_at` 在波形回包收齐时捕获，`received_time_source` 为 `host_utc_at_waveform_reply`。原生 `trigger_time_local` 单独保存；LeCroy 标记 `instrument_local_timezone_unknown`，不能直接转换 UTC；DHO924 未提供绝对触发时间，`trigger_time_source=unavailable`。波形 axis 保留仪器实际返回的相对坐标及单位，不使用主机帧间隔生成。

JSON 与版本 1 SQLite 的文档字段保留完整 timing，无须变更表结构；旧记录缺失字段不推算。NPZ 保留原数组键，增加无需 pickle 的 Unicode 标量 `metadata_json`，保存帧与通道元数据。旧布局的详细 CSV 版本 2 在原列之后增加 `csv_format_version`、读取开始/完成/耗时、记录相对时间、通道接收时间、触发时间及各自来源和 `time_basis`；没有版本的旧检查点继续原列布局，不混写。新版布局只自动生成下述分析 CSV，不再重复生成详细 CSV。历史缺失时间为空，保存已显示帧不重新打时间戳。

Measurement 保存 quantity、unit、values、channel、axis、axis_unit、quality 和 metadata。MeasurementBatch 保存 identity、measurements、configuration、timestamp、time_basis、adapter_version 及可选 timing。

ParameterReading 保存 operation、channel、value、source、timestamp、quality、error。MonitorFrame 保存 sequence、configuration_version、request、batch；后台每个数据源保留最近一批，显示层标量趋势限制为 1200 点/600 秒。配置快照新增 `_session_configuration_version`；显式监测记录另含 `monitor_record_session` 和 `monitor_request`。界面抽稀不改变导出数组。

- 标量可以有一个或多个读数；波形和频谱包含对应坐标轴。
- 复数 S 参数在 NPZ 保留 complex dtype；JSON 分 real/imag，CSV 分实部/虚部列。
- snapshot.json 保留身份、设置缓存、传输/前导信息和质量。配置缓存只记录本会话已接受设置及主动读到的元数据，不宣称是设备全量状态快照。
- UTC 时间为主机读回时间；时轴来自仪器前导数据或明确标注的 SDK/TSERVE 周期，不代表跨设备硬件同步。
- quality 为 good/simulated/timeout/disconnected/parse_error/overload/sensor_missing/stale。故障批次使用空数组与错误元数据，不使用零值补齐。非有限 JSON 数字转 null。
- 流式任务先前有效批次保留；中断时审计错误及已提交路径，不生成冒充有效帧的空数据文件。

NPZ 使用 NumPy 数据数组，不保存 pickle 对象。CSV 使用 UTF-8 BOM 便于中文 Excel 打开。Touchstone 要求 S11 或完整同一频率轴 S11/S21/S12/S22，顺序按规范，参考阻抗显式传入；不虚构缺失 S 参数。

### 连续记录格式 v1

新写入的帧在元数据中额外保存 `measurement_count`。读取时检查测量项序号连续且数量一致。旧帧仍能读取，但缺少数量字段时只能发现首项或中间项缺失，无法仅凭序号识别最后一项丢失。

每次准备保存目录时，`_raw/recording.json` 中的 `acquisition_build` 保存采集程序版本、Python 版本和运行源码摘要。源码运行时首次计算，目录版从构建清单读取。旧记录或无法取得的摘要留空。后续处理使用自身版本信息，不能覆盖采集时的信息。

同批多台设备共用根目录的 `batch.json`。其中的 `version`、`batch_id` 和 `members` 将各设备目录名关联到各自的 `run_id`。并行准备目录时串行更新清单，使用临时文件原子替换。扫描旧目录时无需写入清单。

新版连续记录的 `_raw` 包含 segment-00001.sqlite3 等分段文件、转换检查点和状态，以及停止时的 summary.json。SQLite 的 configs 保存配置和原始设置时间，按 SHA-256 内容版本去重。frames 保存递增序号、配置版本引用、时间、身份、质量验证级别和性能。samples 保存各通道元数据、dtype、shape 及 values/axis BLOB，保留复数、字节序和精度，不使用 pickle。

新分段的 `user_version=2`。frames.sha256 校验帧号、配置引用与帧文档。samples.sha256 校验所属帧的摘要、测量项序号、描述、数值和横轴。所有通道、配置引用和校验值在同一事务中提交。转换进程只读取已提交帧。版本 1 仍可读取，处理和补导时会提示缺少写入时校验值。这些校验用于发现内容变动，不能证明文件来源真实。

旧布局连续 CSV 含 sequence、config_id 列，仍以 UTF-8 和原检查点恢复；旧单帧 CSV 使用 BOM。可离线执行 `python -m lab_control.storage.recording --csv <记录目录>` 恢复转换，按布局版本选择分析或旧详细 CSV，不连接仪器。read_frames 继续接受分段文件路径；历史 JSON/CSV/NPZ 文件不迁移、不改写。

录制摘要及会话状态区分 received、pending、committed、converted、paused、error、csv_error；已收到不等于已落盘，CSV 转换失败不修改二进制提交数。start_acquisition 仍返回路径列表，路径单位改为分段文件，实际帧数见摘要。MonitorFrame 增加单调时钟 received_at 用于显示延迟，不用它替代 UTC 数据时间。

### 面向 Excel／Origin 的分析 CSV

`recording_status` 表示文件保存和收尾状态，运行中可为 `recording`、`draining`、`converting`，结束时可为 `complete`、`empty`、`partial` 或 `failed`。单独的 `analysis_state` 只反映 CSV 进度。设备原因导致记录暂停时，`stop_code` 和 `stop_reason` 保留原因，有已提交帧时标为部分完成，否则标为失败。正常停止但没有有效帧时标为 `empty`。缓冲区满而暂停时，已提交帧即便全部导出仍保留暂停原因和部分完成状态。重建 CSV 可以解除旧的转换错误，不能消除原始采集中断。

判断连续采集完整性还需读取 `complete`。即使所有已提交帧都完成转换，存在通信缺口、设备报告缺口、过载缺值或请求变更舍弃帧时，该值仍为假。`gap_count` 和 `last_gap` 记录通信缺口次数与最近一次起止证据，事件与恢复帧按同一个缺口标识去重。`overload_counts` 按通道统计过载次数，`discarded_frames` 记录因请求变更舍弃的在途帧数，`last_valid_at` 为最近提交帧的时间。历史记录缺少摘要时，处理和另存导出保留无法核实总数的提示。独立导出在新目录的 `_raw/source-integrity.json` 中保存核对结果。

每个原始分段建表完成后才发布，读取时按原始配置文本校验 SHA256。实时转换检查点的 `last_segment` 标记最后提交的分段，下一轮从该段继续读取。旧检查点缺少该字段时从首段校对，最终收尾核对分段编号、提交帧数、转换序号和 CSV 文件长度。

转换监督线程每 10 秒尝试读取一次磁盘剩余空间。低于 1 GiB 或按已接纳帧的平均字节速率估计不足 10 分钟时，界面提示检查空间。估算未计入 CSV、数据库开销、其他进程和速率变化，不作为停止采集的依据。转换子进程连续 300 秒没有更新检查点时结束该子进程，保留原始记录和故障原因。确认空间充足后可从检查点恢复，或另选新目录重新导出。

所有分析 CSV 使用 UTF-8 BOM、中文首行表头和带单位列名；不按界面精度舍入数值。`数据_00001.csv` 等文件跨原始数据库分段追加，每文件最多 100 万数据行或 100 MiB（含 BOM 与表头），优先在帧间轮转；超大帧跨文件时保留帧号和连续点序号。通道、物理量、单位及列结构变化开启新文件，点数和横轴数值变化不改变列结构。

| 数据 | 列组织 |
| --- | --- |
| 标量、电源、光功率、参数状态 | 一次读回一行；本地时间、距记录开始秒数、各测量列、可用来源及状态 |
| 波形、频谱、相噪、稳定度 | 帧号、点序号、各通道自己的真实 X/Y；频率、时间、偏移频率、平均时间分别标注 |
| 复数 | 横轴、实部、虚部、线性幅值、相位；零幅值相位留空，不猜测 S 参数名称 |
| 无逐点时间的多读数批次 | 帧号、点序号、读数；不按软件间隔补出采样时间 |

多通道按点序号并排，点数不同的位置留空，不插值、不补零，也不表示同步。数组按原顺序展平，原形状留在原始记录。未知物理量保留其原名称；状态文本按文本输出，防止电子表格当作公式执行。

连续数组的 `帧索引.csv` 按帧及跨文件片段记录数据文件、起止逻辑行（含表头）、起止点、本地读回时间、相对秒数、读取耗时、质量、配置版本、可用的通道接收及仪器触发时间、来源。点序号从 1 开始。索引本身达到 100 万行／100 MiB 时续写 `帧索引_00002.csv` 等文件。标量不重复生成索引。单帧的原帧时间和本次保存时间写入记录说明，完整时间仍保留在原始 JSON／NPZ。

本地时间显示为 `2026-09-28 14:30:06.456789`，表头注明从清单 started_local 固定的 UTC 偏移；历史未提供偏移使用 UTC，无法解析的时间留空。相对时间只使用原始 timing 中的单调时钟值，不从帧号或间隔推算。主机、仪器触发时间和曲线横轴不是同一个时间基准。

分析导出通过磁盘暂存逐帧分块写出，不将整段 CSV 放入内存；所有数据文件和帧索引 fsync 后共同提交 `_raw/analysis-checkpoint.json`。意图清单只跟踪本导出器创建的文件，中断恢复截断未提交尾部、清理未提交新文件，不覆盖用户同名文件。每个目录仅允许一个转换器写入。分析错误与原始写盘错误分别报告，停止后的参数锁不等待 CSV。

`export_analysis(source, destination)` 将旧／新原始记录离线导出到独立新目录，输出目录不得存在或与来源嵌套。导出只读取来源；输出说明注明原始数据所在位置，不复制原始曲线。CLI：`lab-control-cli export-analysis <来源目录> --output <新的分析目录>`。默认新记录自动生成分析 CSV，无需手动调用此接口。

<a id="离线处理缓存-v1"></a>
<a id="离线处理缓存-v2"></a>
## 离线处理缓存 v3

五类设备的历史工作台在整次采集下创建 `.processing-cache/<槽位或型号>_<记录标识摘要>/result-<代际>`，单设备和批量均按设备分开存储。内部缓存目录在 Windows 下设为隐藏，`current.json` 原子指向最新完整代际；临时 `.processing-*` 不进入历史列表。可见的 `数据处理/<槽位或型号>_<记录标识摘要>` 只展示 PNG 及必要的通道、帧序列子目录。原始录制与原来的独立 `export_analysis` 保持兼容。

`result.json` 包含 `version/state/created_at/software_version`、完整记录元数据、帧数/数值数、实际 `scalar/frames` 形态，以及输入文件的相对路径、大小、mtime_ns、SHA256。`state` 表示处理状态，`complete`、`warning` 和 `capture_integrity` 单独说明采集完整性。`outputs` 保存结果数据库、数据 CSV 和帧索引的字节数与 SHA256，复用前逐项核对。`source` 相对于该设备结果容器（`current.json` 所在目录），输入清单相对于原始设备记录目录。文件夹整体移动不会使来源引用失效。已收尾的 WAL 计入指纹，在临时副本中合并读取，原文件和旁路文件不修改。

`result.json` 的处理版本为 3，SQLite 的 `user_version` 仍为 1。`data.sqlite3` 的 `configs/frames/samples` 保存配置、设置时间、完整帧文档及原 dtype/shape/BLOB 数组；`timeline(seq,stamp,elapsed)` 提供随机帧定位和时间；`series` 保存通道/物理量/单位组合；`scalar` 保存按配置分段的显示索引。分段时排除型号 `ProcessingProfile.volatile_configuration_fields` 声明的逐帧信息，K+K 声明 `device_ms/report_log`；完整配置仍原样保存，真实设置、会话版本与采集缺口仍分段。原精度以 `samples` 为准，显示索引采用 SQLite REAL。不同单位不会强行合并，通道缺失及配置变化保留曲线断点。相对秒数优先来自原始 monotonic 记录，缺失时由带时区的原始时间差生成，不推断仪器同步。旧 v1/v2 结果仍可读，重新处理会升级缓存；读取旧温度结果时只计算统计，不修改原温度值。

`temperature_statistics` 保存版本 3 的温度窗口统计：`window_seconds=1800`、`start_elapsed/end_elapsed` 及逐 series 的 `channel/unit/count/minimum/maximum/peak_to_peak`。终点为全记录 `max(timeline.elapsed)`，起点取记录起点与终点减 1800 s 的较大者，边界包含；由完整 scalar 数据精确聚合，未抽样，无样本为 null，单样本峰峰值为 0。温度原始帧的 `metadata.temperature_conversion` 保留实测 `resistance_ohm`、`curve_id/version`、文档来源与 SHA256；历史直接温度没有这些字段，不反推电阻。

处理 CSV 使用已有统一测量表结构，不按 UI 精度舍入；每文件最多 100 万数据行，列结构变化开启新文件。这里的文件分片独立于原有分析导出的 100 MiB 上限。`帧索引.csv` 对标量/数组均保存帧号、带时区的原始时间、相对秒数、数据文件、起止逻辑行和配置引用；配置与每通道时间来源保留在 SQLite 帧文档。长记录绘图只读取有界极值包络，整帧按需读 BLOB，不重复扫描 CSV。空记录须由摘要确认为零帧，其他缺失/损坏情况报错。

自动 PNG 缓存在当前代际的 `图片/自动生成-标识`，结果根目录的 `png.json` 记录图片集版本（当前为 3）、相对目录、来源 `data.sqlite3`、帧号、时间、通道、物理量/单位、尺寸、文件大小及 SHA256。同物理量、单位和横轴的通道默认合图，标量绘制完整曲线，数组逐帧输出；仅型号声明 `ProcessingProfile.separate_channel_pngs=True` 的 DHO924、RTM3004 逐通道输出，且多通道时使用 `CH<通道号>` 子目录。多帧数组再增加 `帧序列` 子目录。图片文件名按物理量和单位生成，帧序号使用六位补零。孤立有效点绘制圆点，不跨缺口连线。

Windows 的深层处理缓存与 PNG 目录使用扩展文件路径访问，处理缓存的 SQLite 查看保持只读。对外目录及相对来源路径保留普通格式；不改变缓存版本或原始记录。

临时图片集完成后才发布清单；可见目录使用已校验的缓存图片暂存，完整复制后以目录重命名替换。重复处理校验大小和哈希，完整图片直接复用，可见图片缺失时补齐，缓存图片损坏时重建。复制期间失败或取消不改变旧目录；替换失败尝试恢复，旧目录保存在设备缓存的 `previous-images-*` 中，不删除用户附加文件。旧版位于 `数据处理` 中的数值缓存仍可读取，重新处理后进入新布局；原目录及历史手动导出文件随备份保留。PNG 固定 183 mm、600 dpi，超大图形只做显示用极值包络，完整数据留在 CSV/SQLite。操作详情见[使用指南](../guides/data-processing.md)。

## 审计和报告

审计记录连接参数、目标身份、操作请求/结果、步骤数、失败与清理事件；流任务记录开始/停止和错误。报告含测试范围、目标、时间、请求/读回、数据路径及 hardware_accepted=false。报告成功只代表执行了该次检查，不自动提升设备验证等级。

HDF5、高频无限流写盘、完整实验/阈值索引、遥测和科学数据解析仍为后续设计。附件载荷帧格式为空，本轮没有猜测数据包定义。

## 通用工作区迁移

运行时取得进程锁后、加载内存库存前，在同一个 SQLite 事务中执行 `workspace_migration/general-v1`。只补充缺失的通用设置，保留全部旧键、原始批次和历史数据文件；事务失败则全部回滚，下次启动可重试。迁移完成标记使后续启动不覆盖用户的新设置。

光谱仪／光功率计优先使用旧 optical 设置，频谱仪优先 electronic，其他设备优先原 current_mode（缺失时 electronic）；只有键不存在才尝试另一模式，显式 null、空列表和空绑定均保留。复制参数草稿、采样间隔、软件标记、示波器微调、总览偏好和光功率计通道选择。各类别恢复迁移后的有效采集间隔和节奏，不在每次启动时重置。

无歧义旧槽位复制到 general。同一设备旧绑定不一致、槽位类别不匹配或多设备争用同一槽位时，general 保持未绑定，库存 slotMigrationConflict 保存提示，重新绑定／解除绑定会清除此提示；原冲突依据保存在迁移记录中。既有 general 绑定和设置优先，不被旧值覆盖。未绑定设备的总览偏好使用稳定设备 ID，避免冲突槽位混用。

监测、采集、记录、保存上下文和 CLI 统一接受 general/electronic/optical；默认使用 general，显式旧标签仅影响元数据，未知标签仍拒绝。保存目录及分段版本不变，旧记录读取和离线转换无需改写。

## 旧版 Windows 目录升级

新安装的默认工作区为 `%LOCALAPPDATA%\LabControl`。已有 `%LOCALAPPDATA%\TF-LabControl` 实体目录的工作站继续在原位置使用库存、数据和硬件锁。已经完成更名且旧路径联接到新目录的工作站使用 `LabControl`。如果两个目录独立存在，启动时提示核对库存。显式数据根目录仍由 `LAB_CONTROL_HOME` 指定。
