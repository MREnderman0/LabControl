# 设备兼容模块维护规范

新增型号按“一个型号一个完整目录”维护，已迁移型号继续在包内扩展。当前注册模块以 `devices/catalog.py` 为准；对应说明和能力见自动生成的[型号导航](../devices/README.md)与[能力矩阵](../generated/capability-matrix.md)。

## 目录、职责和唯一来源

模块位于 `src/lab_control/instruments/devices/<厂家_型号>/`。每个模块必须包含：

- `adapter.py`：精确身份、能力/范围、型号协议、编码/解析及关联校验；较大模块可在包内拆分文件。
- `__init__.py`：导出纯元数据 `DEFINITION`，绑定 `Profile`、适配器类型、文档元数据与包目录；导入不得加载驱动或连接设备。
- `README.md`：能力、协议依据、接口/驱动、单位/限制、依赖、测试命令、已验证和未测项目、已知问题。
- `tests/` 与 `tests/fixtures/`：型号专属测试和脱敏样本；`capabilities-before.json` 是本次迁移基线，不能为掩盖回归随意更新。后续有依据的功能变更可新增 `capabilities-current.json` 作为当前契约，并在包内说明差异和证据；必须保留迁移前基线。
- `hardware/`：仅显式运行的实机入口及其说明；真实地址、序列号和原始通信仍保存到运行目录。

通用 UI/CLI、会话、身份与占用锁、传输分帧、存储留在公共层。真正通用的协议辅助函数可放 `instruments/common/`；公共层不反向导入型号包，型号包不交叉导入，不导入旧的混合型号集合。范围和型号差异不能塞回公共类。

采集错误分类、暂态上限及刷新/保存调度遵循[监测一致性规则](live-acquisition.md)。型号包验证回包并提供配置差异；公共层统一决定无效帧丢弃、自动重连、任务暂停和连接状态，不复制各型号的任务恢复循环。有限硬件流通过型号 `recorded_run_state`、`resume_acquisition` 声明安全续接，按需提供保留自有服务的 `reopen_acquisition` 与一次停止核验的 `cancel_acquisition_recovery`；公共层不猜测型号 start/stop 命令。控制或采集初始化应答不确定必须使用不可自动重试的错误分类，不能误标为普通读超时。

内部 `DeviceDefinition` 将能力、适配器构造和文档关联起来。唯一注册入口是 `devices/catalog.py` 的 `DEVICE_MODULES`；重复适配标识立即报错。`registry.PROFILES`、`match`、`describe`、`create_adapter` 对现有调用方保持兼容。协议测试通过 `build_scpi_adapter(config, transport)` 注入 MockTransport，使用同一型号工厂，不用通用类代替型号实现。

非 SCPI 型号可声明可选 `factory`、`capability_schema` 和只读 `discovery_factory`。公共运行时只调用已注册元数据，不写入型号命令或启动型号服务；发现入口只返回候选、观察来源和驱动错误。服务生命周期与身份边界留在型号包，工厂仅在显式连接且公共资源锁取得后运行。连接配置的可选 `usb_instance_id` 也参与资产占用锁；旧配置缺少新增字段时保留原路线。

型号界面遵循[前端设计规范](frontend-design-system.md)。参数、数据源和通道优先通过能力与元数据交给公共类别页显示，新操作的中文名补在 `application/controls.py` 的展示表。专属界面使用 `ui/kit/` 组件、共享控件和仪器页骨架，型号包不放 QSS、颜色、字体或尺寸常量。按实际差异选择接入方式。

| 需要表达的差异 | 型号包维护的内容 | 公共层职责 |
| --- | --- | --- |
| 有限采集的默认值 | 53100A 在 `timed_phase` 中引用本包已验证的点数、采样率和时长 | 数据源说明与相噪页共用同一组默认值 |
| 公共页中的专属操作 | FSPN26 的 `phase_round_panel_factory`、Pico 6404E 的 `draft_scope_controls_factory` 在调用时导入本包 `workspace.py` | 类别页负责共享布局和生命周期，通过注册项创建控件 |
| 仪器特有的显示规则 | SDK 型号可用纯函数 `scope_display` 解释帧内的通道量程与偏置，用 `acquisition_initiate_note` 声明操作提示 | 优先使用帧中已有的标准显示坐标，缺失时按已注册型号解释，按当前设备展示提示 |
| 整页需要绑定设备 | 注册 `role_page_factory`，多角色设备另声明 `role_categories`。E70 复用电源页，Moku:Pro 提供本包角色页 | 导航按设备与类别缓存页面，切换设备时重新核对页面、选择器和设备标识 |
| 驱动或运行库的准备入口 | 在 `deployment_components` 声明组件 ID | 环境准备页按注册的组件清单显示入口 |

型号工厂只在使用时导入界面。注册表加载不得导入工作区、创建控件、打开设备或加载厂商运行库。已绑定的专属页不能就地改绑另一台设备，单角色设备也走同一导航。确认对话框关闭后再次核对当前目标，目标已变化时取消该次提交。

跨型号联测放在顶层 `tests/integration/`，兼容导入测试放在顶层 `tests/unit/`。历史 `instruments/` 下按类别聚合的模块和 `ui/pages/monitoring/phase_noise.py` 保留旧调用入口。新增代码从注册表、共享契约或本型号包导入。包内测试也要遵守型号隔离规则。

型号可通过 `management_surface=True, monitoring_surface=False` 声明仅在设备管理提供有限采集页面；也可通过 `monitoring_only=True` 声明只提供监测/记录界面，公共导航及管理设备选择据此过滤，不影响显式兼容层参数 API。扫描列表能力以 `acquisition_channel_selection="scan_list"` 和缓存的 `acquisition_channels` 声明；公共扫描监测页据此显示完整通道，不包含型号命令或输入配置写入。

`discovery_connection_only_transports` 声明哪些传输在发现阶段只保留候选、必须显式连接后才核验身份；公共发现不会为这些候选构造适配器、加载连接 SDK 或发送设置。它与 `identity_requires_adapter` 分开：后者只选择允许探测时的身份协议，不表示禁止探测。Pico 的 `pico`、PM100D 的 `tlpmx/pm100d`、53100A 的 `tserve` 分别在包内声明；未列出的传输沿用原发现策略，不因此新增支持承诺。CoreMorrow 串口仍在公共租约内执行型号只读身份查询。枚举回调自身的驱动要求仍按型号声明，与连接和身份探测分开。

型号可注册 `readonly_check(config, folder, *, duration, root, input_condition)`，由显式 CLI `verify-readonly` 分发，源码与冻结程序使用同一入口。公共 CLI 要求唯一资源及型号，不扫描或猜测目标；型号入口负责调用正式会话、留档和返回阶段结果，不能直接绕过公共占用锁。未注册入口的型号明确拒绝。实机入口保持延迟导入，加载注册表不得连接设备。

需要先认证的已验证 LAN 主地址，可声明只读 `discovery_identity(transport, config)`。公共发现取得资源锁并打开传输后，只有库存主地址仍归属该身份、未撤销且无冲突时才选择此回调；回调只执行型号握手和读取本次真实身份，不初始化采集、不写测量设置。传入的是新发现配置，不携带旧型号、序列号、选件或限值；返回的身份重新通过公共型号匹配和地址归属核验，地址复用不能继承旧资产设置。未登记的型号没有回调，公共层不猜认证命令。

型号可注册纯函数 `discovery_lan_config(config, address)`，将已验证资源的协议/端口重建到当前 DHCP 地址。公共层只传入资源、适配器、传输及超时，不携带旧序列号、限值、选件或别名；回调不得打开设备或写设置。实际探测仍经公共进程/主机锁及型号身份入口完成，完整身份吻合后才能更新资产和 MAC 绑定。

型号通过可选 `offline_processing=ProcessingProfile(kind, power_units=False)` 声明已验证的离线查看能力，仍经唯一设备目录注册。`kind` 描述通常的数据形态，公共处理以实际数组/横轴为准；`power_units` 允许显示时切换 W/dBm。公共层只解释统一测量格式，不解析型号原始协议、不连接仪器。首版范围和缓存契约见[数据处理需求](../requirements/data-processing.md)及[数据模型](../data/data-model.md#离线处理缓存-v1)；型号特有的历史转换器仍归各自包维护。

## 新增与扩展

MCP 控制端根据通道能力、参数定义及实验授权呈现可写设置。`Capability.partial_update` 默认 `none`。仅当型号能原生保留未填字段才声明 `native`；可读写且能可靠读回完整参数对象的操作可声明 `read_merge`。局部修改向 `preview_change` 提交 `partial=true` 和已填字段。读合并需要读取权限，应用前复核会话、配置版本和基准；无法保留字段时拒绝本次写入。普通完整操作沿用原调用方式。

型号通过 `metric_profiles` 显式声明远程指标能力。通用指标按归一化数据的物理量、单位和形态定义，多个型号可引用同一处理项。型号包负责能力绑定、专属数据解释和可选有限采集方案。公共服务管理任务、授权、原始记录和结果持久化。输入契约见[远程指标处理规范](remote-metrics.md)，已注册能力见[生成矩阵](../generated/capability-matrix.md#mcp-指标处理)。

1. 创建独立包、精确的适配标识和型号匹配，提供有来源的能力与保守边界。
2. 在唯一目录注册一条模块路径；完成包内文档、协议样本、越界/错误/通道隔离测试。没有专属能力时不得伪装支持。
3. 按[前端设计规范](frontend-design-system.md#1-先选界面路线)选择界面路线，在 README 的“界面接入”写明，并完成[界面验收](frontend-design-system.md#9-界面验收)。
4. 执行型号测试、全项目回归、Ruff、Mypy、文档生成/检查及构建导入检查。公共接口集成测试留在顶层 tests；专属协议测试留在型号包。
5. 需要实机验证时遵循[实机留档规范](../testing/records.md)，只访问明确配置的资产、遵守真实进程独占锁和设备独占锁。同一运行时内不同设备可以并行；不同真实 GUI/CLI/Python 进程互斥，未知别名探测仍需避让活动会话。每次通过、失败和受阻均创建批次，软件通过不自动修改实机验收标记。

型号 README 和注册元数据是文档维护源。`scripts/generate_device_docs.py` 从它们生成型号卡片、所有类别导航和能力矩阵；不要直接编辑派生卡片。源包内相对链接由生成器换算到派生文档位置。

新增型号从[接入流程与模板](../testing/onboarding.md)开始。包内 `hardware/records.py` 提供离线格式解释，统一摘要的文件与校验由公共存储层处理；型号分支不得放进公共记录工具。记录导入及文档生成不能实例化运行库或连接硬件。各接口、固件和具体项目的实测结论以运行目录为准，不把型号级兼容字段当资产验收状态。

只读复核入口支持 `--asset-name '<已有资产目录名称>'`，用于将带斜杠等字符的完整身份串关联到已有资产目录。该参数只影响留档路径，不改变配置里的完整序列号或身份校验。

## 移除型号

1. 从 `DEVICE_MODULES` 撤销该型号的唯一注册项，再删除其完整包目录。不要删除公共协议工具或其他型号。
2. 运行 `scripts/generate_device_docs.py`，更新导航/矩阵，并根据生成文件清单清理该型号的派生卡片。生成器只清理清单中归其管理且内容未被人工修改的文件；人工修改冲突会明确报错。
3. 运行回归与文档检查，确认其他型号可扫描、连接和显示；已移除型号的旧配置明确提示适配器不可用，在打开资源之前拒绝连接。

用户配置、历史库存、波形备份、硬件记录和系统驱动不随源码模块删除。历史资产仍可显示和查看记录，但已移除适配器不能继续控制；重新添加同一适配标识可再次使用保留配置。不存在运行中热卸载或自动删除用户数据。

## 验证命令

```powershell
.venv-dev\Scripts\python.exe -m pytest -q
.venv-dev\Scripts\python.exe -m ruff check src tests scripts
.venv-dev\Scripts\python.exe -m mypy
.venv-dev\Scripts\python.exe scripts/generate_device_docs.py
.venv-dev\Scripts\python.exe scripts/generate_device_docs.py --check
.venv-dev\Scripts\python.exe scripts/check_docs.py
.venv-dev\Scripts\uv.exe build --offline --python .venv-dev\Scripts\python.exe --no-python-downloads --out-dir dist
$wheel = Get-ChildItem -LiteralPath dist -Filter 'labcontrol-*.whl' | Sort-Object LastWriteTime -Descending | Select-Object -First 1
.venv-dev\Scripts\python.exe scripts/check_device_wheel.py $wheel.FullName
```

pytest 已包含型号包内测试。[结构检查](../../tests/unit/test_device_packages.py)会解析绝对导入和相对导入，拦截型号包之间的依赖以及公共页面对具体型号的引用。构建必须包含兼容实现、README 和脱敏样本，且安装后的注册、能力读取不依赖源码工作目录、SDK 或硬件。

[构建检查](../../scripts/check_device_wheel.py)在临时副本中依次撤销单个型号注册并移开对应目录，每次用新进程导入注册表、CLI、桌面入口和剩余型号的工作区，核对旧配置在打开资源前被拒绝。检查只导入界面类，不启动应用，不删除工作目录或现场数据。
