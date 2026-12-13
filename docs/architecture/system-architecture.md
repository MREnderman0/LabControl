# 系统架构与工程边界（0.3.0）

当前交付为 Python 模块化单体：真实通信、设备总览、分类控制、实时监测和历史数据处理已接通；正式入口与内部 Mock 预览共用页面并注入隔离服务。外部 Agent 可按本机实验授权通过 MCP 协作；内置完整实验编排和阈值告警仍在后续范围。

## 目录职责

| 路径（src/lab_control 下） | 职责 |
| --- | --- |
| domain/instruments.py | Qt 无关的身份、能力、参数、命令、结果和测量 |
| domain/connections.py、frames.py、recording.py | 连接值对象、不可变帧/容量校验及记录结果；不依赖应用/UI/存储 |
| domain/models.py | 原演示界面的展示模型 |
| transport/ | VISA/串口/TCP/VICP 分帧及 SDK 加载 |
| instruments/ | 基础适配器、独立型号 Profile、SDK 类和数据解析 |
| discovery/ | provider 枚举、有限探测、库存合并、取消与扫描记录 |
| discovery/types.py、providers.py、inventory.py | 发现类型、枚举与库存职责；service.py 保留扫描协调和旧导入兼容 |
| application/ | Runtime 生命周期、每设备 worker、租约、安全校验和事件 |
| application/agents/、agent/、storage/agent_ledger.py | Qt 无关的实验授权/任务门面、官方 MCP 传输与 stdio 连接器、持久去重和产物索引 |
| storage/ | SQLite 库存/扫描、JSONL 日志、CSV/NPZ/Touchstone/报告 |
| file_lease.py | 存储、维护和设备会话共用的进程间文件锁，原 application/leases.py 继续导出相同的类 |
| rendering/ | 论文插图和表格导出，调用时加载 Qt，无需加载应用窗口或仪器页面 |
| application/agents/task_tracking.py、artifacts.py | 跟踪任务、持久化结束状态、登记产物和检查访问范围，service.py 保留公共入口 |
| storage/recording_source.py、batch_manifest.py、provenance.py | 历史帧只读校验、批次成员管理和采集程序版本证据 |
| cli/ | 环境诊断、扫描、只读测试、设置和采集 |
| ui/real_window.py、ui/controller.py | 共用应用窗口、总览、Qt 快照/Future 桥接 |
| ui/pages/device_control/ | 能力表单、单位、草稿、数组表格/预览、确认与结果 |
| ui/pages/monitoring/ | 类型页、PyQtGraph、响应式卡片总览 |
| application/monitoring.py、controls.py | Qt 无关的调度/记录、中文标签/页面分组/数据源元数据 |
| application/session_operations.py、recorded_acquisition.py | 原会话 worker 内的单次操作、连续采集循环与二进制收尾 |
| application/monitor_scheduler.py、frame_exports.py、monitoring_state.py | 原监测线程的调度、帧导出和状态类型；monitoring.py 保留公共入口 |
| storage/recording_workers.py、audit.py | 二进制消费与 CSV 子进程监督；有界审计失败证据 |
| ui/workspace/ | 导航、总览、动作、对话框、关闭协作模块；RealWindow 保留入口、控件与组装 |
| demo/workspace.py、demo/instrument.py | 24 台 A/B Mock 和参数相关模拟数据 |

配置模板在 config/examples；用户使用示例在 examples；生成器和检查入口在 scripts；公共测试在 tests，型号测试及夹具在各型号包。根 conftest.py 覆盖两棵测试树，历史 tests/hardware 入口无条件跳过。厂商 DLL、临时下载和现场数据均在源码外。

## 运行入口

run.bat、Python 模块入口、lab-control 与安装版 EXE 统一调用 launcher.main；先分发 Agent 连接器、CSV worker、部署自检及 CLI，GUI 分支才进入 app.main 创建真实 ApplicationRuntime 和 RealWindow。内部测试和预览注入隔离 Mock ApplicationRuntime 并显示同一窗口；lab-control-cli 调用同一会话服务。配置文件只描述资源/适配器/驱动，不允许混入厂家命令。

真实进程使用每用户固定位置的独占进程锁（即使更换 LAB_CONTROL_HOME 仍互斥），固定为 `%LOCALAPPDATA%/LabControl/hardware.lock`，并解析该锁目录的物理路径；库存路径重定向不改变锁根目录，阻止本软件 GUI/CLI/Python 实测进程同时占用仪器。兼容旧运行根目录时，Python 与 PowerShell 维护入口均按物理文件身份去重；同一锁的路径别名只加锁一次，不同文件继续分别加锁，失败时释放本次已取得的锁。锁被占用时启动边界报告持有进程的 PID 和启动时间；这些信息写入临时的 `hardware.lock.owner.json`，正常退出时清理，操作系统锁本身仍是唯一的占用依据。不关闭其他厂商软件，其他程序占用会产生可解释错误。模拟 CLI 和单元测试不获取硬件进程锁，存储隔离在 simulation。

## 数据流

[MCP 接入](../guides/agent-collaboration.md)从系统设置启用，使用独立 asyncio 网络循环调用同一 Runtime 的 Qt 无关门面。按实验范围授权、设备 worker 内重新校验配置版本，GUI 与多个 Agent 共用原会话。桌面为已核验的设备签发自动全授权；连接器不创建硬件 Runtime。任务/请求键持久保存，重启标记未知结果且不恢复执行权限。

    UI / CLI / Python
      -> ApplicationRuntime
         -> DiscoveryService -> provider 元数据 -> Inventory
         -> SessionManager -> 每台设备 worker -> InstrumentAdapter
                                                -> byte Transport 或 SDK
         -> Repository <- 身份、配置、状态、扫描、测量和审计
      <- Qt 信号 / Future / 事件快照

    控制页 / 监测页 / 卡片
      -> WorkspaceController -> MonitoringService（合并数据源、轮询、配置版本、记录）
                              -> SessionManager.submit -> 原设备 worker
      <- 每数据源最近批次 MonitorFrame -> LivePlot（显示抽稀）
      -> 显式记录 / 保存 -> 后台 writer -> Repository.export（原始批次）

扫描 worker 与设备 worker 独立。provider 并行枚举，身份探测使用有界线程池；原子租约按端点、主机、USB 实例和已知资产身份隔离独立设备，并让安全探测共享兼容闸门。公共准入根据明确配置或已核验绑定放行无冲突候选，未知别名延后；活动资源只提供缓存，已有会话保持原句柄。错误会话只有在句柄和租约都确认释放后才不再阻挡探测。连接入口检查全部在途探测门闩，扫描只关闭自己创建的临时对象。

## 线程和生命周期

每台仪器一个 ThreadPoolExecutor(max_workers=1)，完整操作串行。SessionOperations 和 RecordedAcquisitionRunner 在原 worker 内工作，不新建仪器线程。后台不操作 Qt 控件；ServiceBridge/WorkspaceController 传递 Future 结果。控制器每轮约 100 ms 统一读取快照，窗口 300 ms 更新只渲染缓存；显式刷新仍可请求新快照。MonitorScheduler 复用原监测线程和锁，只提交请求，不接触传输句柄；当前批读取完成后才执行排队参数，成功增加配置版本并继续。

连续记录使用公共有界缓冲和独立二进制消费线程，满时明确暂停并排空。CsvConversionSupervisor 管理独立 CSV 子进程，全局最多两个；CSV 转换不占仪器 worker。记录目录在有界后台准备队列创建，不持有公共监测锁。应用保留在途记录和最近 32 批结果摘要，并审计每批完成状态；上一批 CSV 延迟失败仍单独通知，避免退出时重新遍历全部已完成历史；RecordingOutcome 区分已接收、已提交、已转换和错误，记录失败不能返回假成功。边界和格式见[监测规则](live-acquisition.md)。

退出先停止监测调度并等在途读取/记录完成，再关闭发现服务、等待设备 worker 完成并释放、关闭应用 VISA 管理器、SQLite 和进程锁。单台清理失败也继续其他清理；若设备或探测句柄释放未确认，保留其引用、租约、共享 VISA 管理器和硬件进程锁至进程退出，不能因清除错误会话而重新开放设备。Pico 保留 buffer 到 SDK 停止并解除注册，Stop 失败仍尝试 CloseUnit。退出不发送输出关闭或恢复预设。

底层驱动/DLL 阻塞调用不能被 Python 线程强制中断；配置 I/O 超时并在实测中验证厂商驱动的最坏退出时间。当前不采用子进程强杀 SDK。

## 存储和依赖

根目录默认 %LOCALAPPDATA%/LabControl，可用 LAB_CONTROL_HOME 指定。当前使用通用工作区；实验数据按设备、日期、采集开始时间分层，旧 electronic/optical 数据保持原样。单帧导出保留 NPZ/CSV，连续记录保存版本化 SQLite/BLOB 并异步转换 CSV；实际格式见[数据模型](../data/data-model.md)。HDF5、完整实验索引和高级分析算法尚未接入。

离线工作台由 RecordingCatalog、ProcessingService 和 ResultReader 分别负责目录发现、串行处理/文件操作与随机读取。运行时延迟创建服务，处理入口不构建设备适配器；型号包在目录注册中声明 ProcessingProfile。Qt 页面只提交任务和读取快照，后台通过单个处理 worker 与有界读取请求工作。处理结果按完整代际发布；跨盘文件操作记录可恢复日志，重启只恢复索引，不重放删除。App 中使用 pyqtgraph 交互图表，导出通过 Qt 独立绘制白底论文图，不修改唯一主题或新增依赖。

Repository.audit 保留严格错误语义；恢复和清理路径使用 AuditSink.try_record 保存有界失败证据，避免审计磁盘错误遮盖原故障或阻断资源释放。不把审计失败解释为设备操作成功。

pyproject.toml/uv.lock 管理 PySide6、PyQtGraph、PyVISA、PySerial、NumPy、MCP 与 cryptography；Ruff、mypy、pytest 为开发依赖。厂商 SDK/运行库独立安装、延迟加载，缺少某个厂商 SDK 不影响其他设备或无驱动 UI 启动。

## 可测试边界

协议测试校验有来源的命令、单位、分帧和缩放；集成测试校验扫描/连接竞争、多台模拟设备、存储、Qt 及 CLI。统一[软件检查](../development/software-validation.md)不启用硬件；真实测试使用型号留档入口。能力矩阵由实际注册表生成，软件和实机状态分离。构建检查验证完整适用依赖闭包、wheel 中 QSS/py.typed、源码外入口及冻结 worker；正式发布仍须目标电脑和逐设备验收。
