# 桌面部署与环境修复

## 交付要求和当前状态

目标为 Windows 10/11 x64。默认联网版包含程序所需的 Python 和 Qt。首次运行可以只检查所选组件，也可以稍后准备。工作台在空闲时自动快速检查，完整诊断由用户发起。环境检查不会下载或安装组件。用户选择“准备所选材料”后才按需下载，选择“打开安装向导”后由厂商安装器请求所需权限。可另行构建含所选组件及其依赖的离线包。设备兼容和物理输出仍按[实机留档规范](../testing/records.md)逐项验收。

已实现组件登记、下载/缓存校验、首次准备页、目录式 EXE、CSV worker、设置内环境检查/修复方案/报告导出。石墨版提供当前用户安装器和软件内更新。自动修复执行器、网络配置应用和跨电脑验收仍待完成。首次准备不配置网络、不切换驱动、不启动设备配置/固件工具、不自动重启。

## 石墨版安装与软件更新

软件版本采用三段数字，例如 `0.3.1`。旧石墨版编号继续用于识别历史安装。侧栏品牌名旁的版本胶囊显示当前版本，有新版本时变为绿色并带升级图标；折叠侧栏时由图标右上角绿点提示。点击胶囊或图标打开“软件更新”窗口，可查看新旧版本与版本说明、手动检查、下载更新。真实设备版在启动约 90 秒后检查一次，之后每 6 小时检查一次，打开窗口时 30 分钟内的结果直接复用；演示版和测试不自动联网，设置环境变量 `LABCONTROL_UPDATE_CHECK=0` 可关闭自动检查。下载在后台进行，可关闭窗口继续工作。完成采集、写盘、导出并断开设备后，点击“立即安装”即可安装并重新启动。使用 `v0.3.0-graphite.1` 的用户首次直接运行新版安装包，安装位置沿用已有登记。[腾讯 CNB 石墨版](https://cnb.cool/mrenderman-sciagent/LabControl/-/releases)

支持续传的客户端先请求一段数据，确认更新源支持分段后，以最多 4 个请求并行读取，每段最多 2 MiB。网络中断、提前断流或服务暂时不可用时，从连续写入的最后位置重试。同一区段按 1、2、4、8 秒退避，每次下载合计最多重试 12 次。若更新源只提供完整响应，下载器从头接收，避免重复拼接。

取消下载、退出程序或重试耗尽都会保留已写入的连续部分。下次检查到同一安装包时，点击“继续下载并安装”。断点文件在运行目录的 `maintenance/software-updates`，按版本、字节数和签名清单中的 SHA-256 隔离。更新说明单独修订不影响已下载进度。只有完整长度和 SHA-256 都正确时才生成安装包，校验失败的断点会丢弃。取消后不会自动安装，采集、写盘或设备会话仍活跃时会等待用户再次确认。

续传能力取决于当前运行的客户端。已发布的 0.3.4 及更早安装包仍使用旧下载器。若提示“安装包长度与更新清单不一致”，请从 CNB 版本页获取完整安装包，核对 SHA-256，保存数据并退出程序后沿用原路径安装，无需先卸载。

安装器根据文件清单更新程序。默认运行目录、`LAB_CONTROL_HOME` 指定的配置、另外选择的数据目录以及安装目录内的用户文件均保留。安装失败可从 `%LOCALAPPDATA%\LabControl-Installer\last-software-install.log` 查看原因。发生中断时，重新运行同一安装包会恢复未完成的文件替换，再尝试安装。

本地测试用 `python scripts/build_installer.py <目录包> <新输出目录>` 生成 `*.test.exe` 和 SHA256SUMS.txt。测试包无法生成正式更新签名清单。编译器为 NSIS 3.13，可用 `--compiler` 指定。发布时在 `pyproject.toml` 更新 `project.version`，同步锁文件和开发环境中的 LabControl 包。桌面、安装包和更新清单共用该版本号。发布机使用 `scripts/sign_software_update.py --init-key` 初始化或读取当前用户的发布公钥，新建渠道时将公钥固定在应用中。签名密钥由 Windows DPAPI 保护，随发布账户备份保管。

正式发布在同一份源码与已锁定的构建环境中依次执行以下命令。任一步失败即停止，组件尚有待核实项时禁止生成正式发布包。示例中的输出目录须为本次构建专用，最后一步请填入实际安装包名称。

```powershell
.venv-dev\Scripts\python.exe scripts/build_desktop.py --release --distribution online --output dist/release
.venv-dev\Scripts\python.exe scripts/check_desktop.py --bundle dist/release/LabControl --check-agent-default --report dist/release/smoke.json
.venv-dev\Scripts\python.exe scripts/build_installer.py dist/release/LabControl dist/release/setup --release --smoke-report dist/release/smoke.json
.venv-dev\Scripts\python.exe scripts/sign_software_update.py --bundle dist/release/LabControl --smoke-report dist/release/smoke.json --installer <安装包> --notes <UTF-8说明文件> --output windows-x64.json
```

构建清单保存运行源码摘要 `source_sha256` 与部署检查结果。冻结自检对独立副本中的全部文件和相对路径计算摘要。生成正式安装包及签名前都重新核验源码、清单、锁文件、严格组件检查和该副本的自检结果。离线包只从本次目录包读取组件材料。签名还要求安装包同目录的 `*.release.json` 与安装包、冻结清单、自检报告及完整目录包的 SHA256 一致。将这些文件保存在受控的发布目录中，避免不同批次混用。这些本地校验记录不提供独立的数字签名，也无法代替干净系统和实机验收。

石墨版联网预发布仅提供应用升级，禁止携带外部驱动、安装材料或用户配置。使用 `scripts/check_project.py --desktop --prerelease` 构建和自检，或在上述第一步使用 `--prerelease` 代替 `--release`。安装包构建也使用 `--prerelease` 代替 `--release`，签名时另加 `--prerelease`，说明首行须含“预发布”。预发布保留完整的严格检查结果和待核实项，`release_ready` 固定为假。登记错误、维护脚本不一致、额外安装材料、来源或自检不符均阻止签名。`*.prerelease.json` 只适用于这个渠道。正式发行仍需通过全部严格检查。

在腾讯 CNB 发布同版本标签的安装包与校验文件，匿名回下载核对大小及 SHA-256 后，把清单放入发布仓库 main 分支的 `updates/graphite/windows-x64.json`。联网预发布在 CNB 标为预发布。现有石墨版用户都能看到该更新，发布前需确认说明、升级操作和配置兼容性。本机验收、石墨版预发布、正式设备组件验收分别记录。

## 组件维护与缓存

[外部组件清单](../../deployment/components.json)维护用途、型号/接口、版本、架构、系统、来源、大小、SHA256、签名策略、分发依据、检测、安装参数、权限/重启、恢复边界和验证证据。[uv.lock](../../uv.lock)锁定 Python 依赖；型号通过 `deployment_components` 引用组件。未知项保持 `pending`，USB 串口/GPIB 仍须落实准确硬件 ID，不能猜测通用驱动。

`download_sources` 是有序来源，兼容旧 `url`；`archive_members` 保存成员名、目标路径、大小和哈希，`installer_entry` 仅指向已验证安装器，`dependencies` 定义依赖闭包。清单更新后执行 `scripts/generate_download_docs.py`，生成[下载地址与验证状态](../generated/download-resources.md)。

开发、构建、运行、设备接入及维护过程中，凡新增、升级或替换任何依赖或安装材料，包括 Python 包、SDK、DLL、驱动、运行库、服务、工具和归档，必须在同一变更中同步更新下载资源清单、适用的锁文件及下载资源页面；未同步清单的变更不算完成。登记必须包含用途、版本、国内镜像或官方来源、大小、哈希、适用签名、许可和验证状态，未知项标为 `pending`，不得伪报可用。

下载资源页面只由 `scripts/generate_download_docs.py` 根据组件清单、开发材料清单和 `uv.lock` 生成，禁止手工维护重复数据。新增、升级或替换材料后，须运行生成器检查并执行文档链接、锚点和导航检查。

运行代码直接导入的第三方模块须在 `pyproject.toml` 和组件清单的 `python_roots` 中同时声明。构建环境另需 `packaging`、`pefile` 等构建组依赖。锁文件更新后，先在已准备好的构建环境运行 `scripts/generate_python_materials.py`，它会离线导出全部依赖组的 `requirements.txt`、更新摘要并核对安装版本和 wheel 清单。随后运行 `scripts/generate_download_docs.py` 刷新下载页。两条命令均支持 `--check` 只核对差异。

所有新组件下载默认存入 `%LOCALAPPDATA%\LabControl\maintenance\packages`。仍兼容项目 `deployment/packages`、旧 `.tools/installers`、发行目录 `maintenance/packages`、`%ProgramData%\LabControl\maintenance\packages`。旧材料仅在校验后复用；Git 不再跟踪安装包、wheels、工具 EXE、解压 DLL/wrapper。许可、清单、恢复说明保留在 [packages](../../deployment/packages/README.md)。

下载进程禁用代理且只接受 HTTPS；不修改系统代理。厂商优先官方国内站，否则官方直连；先写临时文件，再校验大小、固定 SHA256 和适用的 Authenticode 发布者。网络错误有限重试，4xx 明确失败，校验失败不自动升级或改清单。取消/失败清理临时文件，可再次准备；同一缓存组件使用进程文件锁，结果保存在缓存 `reports`。固定链接被厂商更新时可能不能恢复旧版本，应由维护者核实更新元数据。

K+K 的 Python 封装和两个 DLL 必须位于同一运行目录。准备封装时，只要其中一项需要补齐，就会一起准备依赖库和封装，并按官方 ZIP 中的登记映射核验文件。正常准备还会核对加载器实际优先使用的位置。如果更靠前的目录中有损坏版本，按复核结果核对该目录。当前进程已载入的文件发生变化时，退出并重新启动 LabControl 后复查，避免继续使用内存中的旧模块。指定 `--cache` 导出材料时只核验目标缓存。

未签名归档使用 `official-sha256`，明确显示 NotSigned。配置工具仅准备材料，GUI 不启动它。显式维护入口及静态 IP 流程见[实验网络部署](../guides/lab-network-deployment.md)。

## 开发、准备与构建

唯一开发启动脚本为根目录 `run.bat`。准备脚本复用已有 Python 3.12 x64；缺失时准备已锁定 Python 安装器，显示厂商向导路径，安装后重新运行。完整 wheelhouse 可离线使用；不完整、损坏或 LFS 指针触发按锁文件从清华镜像准备，阿里云只作显式备用，绝不自动回退国外 PyPI。正常安装不重新生成锁文件。开发组默认安装，构建组显式追加。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/setup-dev.ps1 -Build
# 完整开发缓存，严格离线
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/setup-dev.ps1 -Build -Offline -Cache D:\LabCache
# 开发材料单独导出，不混入运行包
.venv-dev\Scripts\python.exe scripts/prepare_dev_cache.py --output D:\LabDevCache
.venv-dev\Scripts\python.exe -m lab_control --cli components list
.venv-dev\Scripts\python.exe -m lab_control --cli components prepare --component rs-visa --cache D:\LabCache --report .tools/preparation.json
.venv-dev\Scripts\python.exe -m lab_control --cli components verify --component rs-visa --cache D:\LabCache
.venv-dev\Scripts\python.exe scripts/check_deployment.py --distribution online
.venv-dev\Scripts\python.exe scripts/build_desktop.py --distribution online
# 离线测试包示例；依赖闭包自动包含 K+K Library
.venv-dev\Scripts\python.exe scripts/build_desktop.py --distribution offline --cache D:\LabCache --component rs-visa --component kplusk-python-wrapper
.venv-dev\Scripts\python.exe scripts/check_deployment.py --release --distribution online --report .tools/deployment-release-check.json
```

公共 CLI 的 `prepare --offline` 只复用缓存，`verify` 不联网；安装向导不通过 CLI 启动。原 `scripts/download-vendors.ps1` 是兼容入口，`-VerifyOnly` 只验证。`--cache` 在组件服务中指定输出/验证根目录，在构建/检查中指定材料根目录（可重复）。自定义缓存必须包含清单约定的子目录；不能把临时文件或 LFS 指针当成材料。

`components prepare` 和 `components verify` 按型号或接口组选择材料时，串口、GPIB 等组中的驱动是备选项。请按实际控制器添加 `--component`。没有选定具体驱动时，命令返回非零退出码，JSON 中的 `state` 为 `needs_selection`，`choose_driver` 列出候选项，本次不会下载。`--common` 明确选择全部公共材料，仅在确实需要整套时使用。

以下示例仅适用于已确认采用 CP210x 转接器的 IT6322，检查已有材料。

```powershell
.venv-dev\Scripts\python.exe -m lab_control --cli components verify --model itech.it6322 --component silabs-cp210x
```

构建默认 `online`，输出 `dist/online/LabControl`；离线输出 `dist/offline/LabControl`。已有目录不覆盖，使用 `--output` 指定新目录。联网版不带厂商安装包、wheelhouse、uv 或 Python 安装器。离线版仅装配所选组件及依赖，构建前核验材料；未指定组件时准备公共清单，型号包通过 `--model` 或 `--component` 显式追加到自选清单，存在缺项就报告失败，不悄悄忽略。开发材料通过独立脚本导出。

构建按当前目标环境解析锁文件 marker，核验运行和构建工具的完整适用依赖闭包；包缺失、版本漂移或锁项歧义都会在打包前失败。使用 PyInstaller 已锁定并登记的 packaging 解析工具，不新增运行依赖。`build/<distribution>/deployment/release-manifest.json` 随 EXE 发布，运行包和构建包版本来自实际核验结果，同时记录清单/锁文件哈希、模式及所选组件。维护脚本放 `maintenance`，目录须整体分发，测试包不等于正式安装包。源码 sdist 排除全部评审截图，Git 中的设计基线与评审证据保持不变。

`maintenance-common.ps1` 随维护脚本一起打包，统一处理包含空格/中文的提权参数和硬件互斥。应用及维护入口使用固定 `%LOCALAPPDATA%\LabControl\hardware.lock`，同时兼容当前运行根目录的旧锁；修改 `LAB_CONTROL_HOME` 或输出目录不能绕过互斥。VC++ 安装和选定 53100A 驱动修复全程持锁，不能仅凭进程名称快照判断空闲。记录默认写入运行目录，无需其他电脑存在开发机的 D 盘路径；`-OutputRoot` 可明确覆盖记录位置。

`--release` 保留原有来源、安装、签名策略、分发、目标环境等门禁；联网模式不要求已携带载荷，离线模式额外验证实际材料及解压签名。已有待验收项保持阻断，不因仓库瘦身通过。安装向导可用不等于严格发布通过。

`deployment/labcontrol.spec` 收集 Qt、主题和动态型号模块；不复制开发机厂商驱动。统一启动分发函数先识别 `--csv-worker` / `--deployment-check` / `--cli` 再进入 GUI，这些入口均不显示首次准备页或隐式下载。扫描、连接也不触发下载。

```powershell
.venv-dev\Scripts\python.exe scripts/check_desktop.py --bundle dist/online/LabControl --report .temp/deployment/online-smoke.json
LabControl.exe --deployment-check .temp/deployment/labcontrol-smoke.json
LabControl.exe --cli environment --report .temp/deployment/environment.json
```

开发自检将产物复制到项目 `.temp` 下独立中文及空格路径，清除源码导入环境并使用隔离数据和模拟界面，禁止 VISA ResourceManager，运行真实 CSV 子进程及连接器。冻结报告明确标记 isolated_bundle，不声称已在源码目录外验收。自检临时数据放在报告所在目录，开发时将报告指向 `.temp`。它不证明驱动、网络或设备验收。普通用户数据继续位于 `%LOCALAPPDATA%\LabControl` 或 `LAB_CONTROL_HOME`，升级/卸载保留数据。

## 首次部署的环境完整性门禁

部署人员须在新电脑连接仪器前完成软件环境检查，不能仅凭安装退出码、版本列表或 GUI 曾经打开过判定依赖完整。下面区分当前可执行检查和后续安装器应自动完成的门禁；尚未接入的自动操作仍为待实现。

| 部署对象 | 初次准备与检查 | 失败后的处理 |
| --- | --- | --- |
| 源码运行环境 | 用 `setup-dev.ps1` 安装完整锁定依赖闭包；完成[依赖检查与同版本修复](environment.md#首次部署的依赖检查)中的运行模块导入、NumPy FFT/线性求解及默认开发工具检查 | 区分整包缺失与包内文件损坏；从已校验的锁定 wheel 恢复并重复检查，不靠升级版本消除报错 |
| 构建电脑 | 准备时加 `-Build`，检查 PyInstaller 入口；执行组件登记检查、源码/冻结 worker 回归及实际目录式打包验证 | 缺少构建依赖时停止产出；不能把现存旧 EXE 当成本轮构建通过 |
| 新电脑上的目录式 EXE | 完整复制发行目录，保留 `_internal`、维护材料和发布清单；执行 `LabControl.exe --deployment-check <报告路径>`，再普通权限启动 GUI，检查主题及窗口 | 从同一已核验发行包恢复完整目录；不往发行目录混装开发 wheel，不要求最终用户另装 Python、pytest 或 PyInstaller |
| 厂商驱动与实验网络 | 按所选设备检查组件，再验证实验网有效地址、发现和完整身份 | Python 环境修复不自动启动 DHCP，也不修改网卡或仪器；按[实验网部署](../guides/lab-network-deployment.md)单独处理并留档 |

本机排查出现过 NumPy 包元数据仍在但 `numpy.exceptions` 等内容缺失，以及 `colorama`、`iniconfig`、`altgraph` 整包缺失。前者需要实际导入/功能检查才能发现，后者应由完整依赖闭包和依赖一致性检查拦截；不能把直接依赖列表当作全部安装材料。文件缺失的原因尚未确认，不能推断为版本不兼容。

首次部署及后续修复报告应保存所用清单/锁文件哈希、Python 或 EXE 路径、材料校验、各检查退出码和未完成项；真实路径及日志留在运行目录。对未替换版本的修复，复用原登记版本和哈希并验证生成下载页一致性；若更换材料或版本，按上面的组件维护规则同步登记。环境通过不替代干净 Windows 10/11 的交付验证或逐设备验收。

### 启动失败时的基础诊断

桌面入口在导入依赖失败时尝试将错误写入运行目录 `maintenance/startup-error.json`。若报告目录不可写，启动提示会给出保存失败的原因。开发用的 `run.bat` 另有环境准备分支。排查损坏时，可直接调用已有解释器或目录包，避免触发该分支。

```powershell
.venv-dev\Scripts\python.exe -m lab_control --cli environment --report .temp/deployment/environment.json
LabControl.exe --deployment-check .temp/deployment/selftest.json
```

命令行环境检查与部署自检会在加载业务模块前尝试导入 NumPy、PySide6 的 QtWidgets、PyVISA、pyserial 和 pyqtgraph。任一项失败，程序通过标准库写出不完整报告，列出组件名、可读取的版本、导入错误和修复建议。基础预检失败时，环境命令返回 2，部署自检返回 1。检查器仍要求 Python 解释器和程序入口可以启动。

源码环境按[同版本修复流程](environment.md#首次部署的依赖检查)处理，目录包从已核验的同版本安装包恢复完整目录。修复后重新执行对应命令，核对本次报告。

完整环境诊断和部署自检还会核对“LabControl 项目版本”。源码模式以 `pyproject.toml` 为准，目录包以 `release-manifest.json` 为准。程序界面可以从清单读取版本号，部署自检仍要求当前 Python 环境或目录包中存在匹配的 `labcontrol` 安装信息。只有旧包 `tf-labcontrol-shell`、仅有构建遗留的 `labcontrol.egg-info`、同时登记多个冲突版本都会提示核对。快速检查和单项驱动复查不做这一步。

若项目版本登记缺失或不匹配，先核对快捷方式所用的解释器与项目目录。源码版在该项目根目录按上面的同版本修复流程运行 `scripts/setup-dev.ps1`，修复后使用同一个解释器复查。目录包应恢复同版本完整程序目录。项目登记异常无须更换仪器驱动。

```powershell
.venv-dev\Scripts\python.exe -m lab_control --deployment-check .temp/deployment/source-selftest.json
```

## 软件设置：环境与修复

入口是“系统设置 → 软件设置 → 环境与修复”。首次出现“首次运行 · 准备设备组件”时，可选择“稍后准备，进入工作台”。首次提示标记 `maintenance/first-run.json` 仅记录是否展示过。写入失败时会提示下次重试，设备扫描、变化监听和串口自动连接照常启动。日常操作见[环境检查与组件准备](../guides/control-and-monitoring.md#环境检查与组件准备)。

### 检查范围与状态

| 范围 | 启动方式 | 本次核对内容 |
| --- | --- | --- |
| 快速检查 `quick` | 真实设备工作台启动扫描和自动连接后，在空闲时后台执行。更改保存位置后也会安排复查。用户可手动点击“快速检查” | 平台、组件清单、采集保存位置、库存与日志目录、VC++ x64 注册表。其他必需组件和网络标为待完整诊断，不加载厂商 SDK、不枚举设备、不探测网络、不遍历安装缓存 |
| 完整诊断 `full` | 首页更多菜单的“环境诊断”、设置页的“完整诊断”或命令行 `environment` | 检查软件包与资源、两个目录、Windows 组件、所需网络、全部登记组件和安装缓存 SHA256。默认只突出本机需要处理的项目 |
| 局部复查 `selected` | “准备设备组件”中的检查、准备前检查、安装前复查及关闭向导后的复查 | 仅核对所选组件、具体依赖和相关已登记接口组。检查本身不核验全部缓存，准备与安装分别执行材料校验 |

工作台会优先处理设备扫描、连接和维护任务。环境检查不打开仪器或发送命令。目录检查使用可清理的临时写入探针。默认 `data` 尚未创建时先检查上级目录，自定义保存位置缺失时需要恢复原目录或更换位置。

报告中的 `state=complete` 表示本次范围内的检查已结束。缺失、不兼容或待核实仍可能需要处理。清单或必需项检查异常时 `state=error`，取消时 `state=cancelled`，两者均保留已有结果并标记 `inspection_complete=false`。标为 `deferred=true` 的项目本次未做深入核验，不进入待办或修复建议。局部复查只替换相关行，其他行保留原检查时间。旧检查未完成时，单项复查成功不能消除这项提示。

VC++ x64 版本达到最低要求即可复用。R&S VISA 检出较新版本、串口或 GPIB 控制器绑定不明确时先核对证据，不能由此推断驱动缺失。VISA 检查读取产品、版本和系统 DLL，不创建或关闭可能与设备会话共享的 ResourceManager。防火墙和 DHCP 未经实际报文验证时保留待核实状态。

### 组件材料与安装向导

没有登记设备时，默认预选运行库和 VISA。已有配置时按实际接口推荐，串口、GPIB 备选组需要确认所用控制器。材料校验、系统安装状态与实机验收分别记录。重新检查不会清除已校验的材料路径。

仅在本机检查明确显示缺失、材料已经校验且组件提供安装入口时，才可打开向导。活动扫描、设备会话或采集期间拒绝启动。点击后再次核实本机状态和安装文件，确认缺失且校验通过才交给厂商安装器。安装期间连接和扫描暂停。完成或关闭向导后点击“已关闭向导，复查此项”，按复查结果判断下一步。安装和重启均由用户决定。

### 命令行检查范围

命令行与设置页共用 `inspect_environment`、`plan_repair` 和 `export_report`。默认读取运行目录中的 `config/devices.toml` 或显式指定的 `--config` 文件，合并只读库存中的设备配置，并检查工作区选定的采集保存位置。`--home` 和 `--config` 放在 `environment` 前。`--config-only` 只排除库存设备，仍沿用本机的保存位置。`--data-root` 仅指定本次检查的记录目录，不写回设置。

```powershell
# 使用当前工作区和库存，保存包含修复方案的完整检查报告
.venv-dev\Scripts\lab-control-cli.exe environment --report .temp/deployment/environment.json
# 仅按串口示例配置检查，请把记录目录替换为本次要检查的实际目录
.venv-dev\Scripts\lab-control-cli.exe --config config/examples/serial.toml environment --config-only --data-root .temp/recordings --repair-plan
```

`--repair-plan` 只改变标准输出，`--report` 始终保存完整报告。报告版本为 1，`sources` 列出配置文件、库存新增数量和记录目录来源。检查未完成或报告导出失败返回 2。退出码 0 仍需结合检查范围和各项状态解读。报告可能包含本机路径和网络信息，仅存运行资料，不提交源码。

### 发行与升级

运行 `python scripts/check_deployment.py --config <设备配置文件> --release --distribution online` 可按工作站核查发行条件。若存在未确定的接口组，需用 `--component` 指明实际驱动。完整发行仍需不带配置限制验证所有组件。分发授权、安装验收或载荷缺失仍须补齐，开发构建不能替代正式发布。

升级时保留已选运行根、库存库、工作区及 `config` 整个目录。维护缓存跟随现有默认运行根，安装失败日志独立写入 `LabControl-Installer`。两个真实库存并存时仍阻止自动合并。已有 `record-on-connect.json` 的设备可另配 `recording-policies.json`，其 `version` 为 1，`devices` 以同一资产编号为键。专用自动记录策略仅对已明确启用、身份与登记一致的资产生效。Pt100 的 `pt100-routing-v1` 授权测量时准备和恢复线路，要求通道已核验且空闲。光功率计的 `bound-power-v1` 要求同时登记完整的 `usb_instance_id`，从原有工作区读取通道选择。迁移时逐项核对策略、资产、启动选项与通道，验证后再停用原临时启动钩子。不要将资产编号或转接器标识写入项目版本库。

### 后续自动修复要求

当前明确显示“自动修复待安装维护组件接入”。下列要求适用于后续与安装器共用的执行器。

1. 首次选择实验网口，后续重新核验本机方案；已有 DHCP 复用，独立实验网自动选择不冲突的地址/通用池并限定服务接口，只启用 DHCP 功能。
2. 检查采集/会话占用，破坏性修复在空闲后执行，期间阻止新连接和任务；不通过关闭输出或重置仪器进行环境修复。
3. 校验受信清单及离线材料，检测已有兼容组件；保存前态、逐项应用、读回验证并记录结果。共享驱动不自动降级，正常组件不强制重装。
4. 独立维护进程正常提权，GUI 普通权限运行。失败撤销本应用拥有且未被外部修改的设置；恢复失败和待重启明确报告，不声称已经恢复。
5. 保留维护缓存，支持原离线安装包补齐；应用无法启动时从安装器维护入口修复。支持离线修复、重启后续装、升级前数据备份与版本迁移；系统重启由用户安排。

网络方案含本机指纹、接口、网段、路由/DNS/网络类型恢复快照和执行顺序，检查换网卡、跨电脑旧方案、默认网关和其他接口/VPN 网段冲突。服务、防火墙的精确前态还必须由未来执行器在写入前采集，旧快照不能直接授权写入。见[实验网络部署](../guides/lab-network-deployment.md)。

首次安装须完成[网络初始化门禁](../guides/lab-network-deployment.md#首次安装的网络初始化门禁)：核对物理运行目录和实验网口、保留已有地址/路由、避开固定设备地址、配置 DHCP-only 服务及限定网口的 UDP 67 防火墙，并验证真实设备租约和身份。多 IPv4 网卡须分别核对 DHCP 接收绑定与分配子网，服务运行和 UDP 监听不能替代 OFFER/ACK 验证。这些步骤由部署人员执行，正式维护执行器尚待接入；不能直接复制开发机 INI、租约或修复脚本作为新电脑配置。

## 换电脑安装检查清单

以下是安装器与“环境与修复”共用执行器的实现要求；当前未接入的自动操作仍为待实现。新用户仅需选择实验网口、处理系统提权提示，并在需要时让设备重新申请地址；不应手工下载依赖、编辑 INI、运行 CMD 或填写防火墙规则。

| 首次安装或迁移必须检查的条件 | 安装器自动处理与通过依据 |
| --- | --- |
| 仓库大文件仍是 Git LFS 指针、缓存缺失或损坏 | 按离线清单核对文件大小和 SHA256；开发准备或联网首次准备阶段恢复实际材料；离线包必须携带所选组件及依赖闭包；缺项明确列出，不把指针当安装程序 |
| 新电脑没有 Python、uv 或构建环境 | 正式安装包运行冻结程序，不要求用户安装开发环境；源码安装先检测解释器版本/位数，再使用缓存安装；依赖与锁文件一致 |
| 下载受代理、国外源或临时链接影响 | 优先完整离线缓存；开发补齐按国内镜像/官方直连策略执行并保存来源、版本、签名和哈希；不修改系统代理 |
| TimeLab 安装成功但 USB 设备仍缺驱动 | 应用安装、驱动暂存和实际绑定分开检测；按准确硬件 ID 核对驱动、设备错误码和重启需求，必要时从外部 PowerShell 启动 `scripts/repair_53100a_driver.ps1`；详见 [53100A 部署维护源](../../src/lab_control/instruments/devices/microchip_53100a/deployment.md)；退出码 0 不能替代设备检查 |
| 厂商安装和 PnPUtil 都返回 0，但设备报错 39 | 保存设备 ProblemStatus、SetupAPI 日志和对应 CodeIntegrity 事件的策略 GUID/名称；区分普通文件签名有效、驱动暂存成功和内核加载通过。命中 Windows Driver Policy 时寻找 WHCP 签名版本；同哈希新版安装包内驱动不重复安装，维护器不自动关闭安全策略 |
| 已装 VISA/SDK 版本、位数或路径与开发机不同 | 检测现有兼容运行库并复用，逐项核对 x64、版本、DLL 及必要导出；不复制开发机绝对路径、不降级共享驱动、不自动切换 USB 驱动 |
| VC++ 运行库已安装但安装器反复覆盖旧版本 | 读取 x64 运行库注册表版本；版本不低于清单要求时跳过安装，较高版本也不降级。需要补齐时由 `scripts/ensure_vc_runtime.ps1` 外部 PowerShell 提权执行并做安装后读回 |
| 构建电脑 PATH 混入其他软件的 DLL | 使用受控构建环境，目录产物在源码外和中文/空格路径验证；安装成功与冻结 worker 可运行分别留证 |
| 网络服务已运行但仪器仍不可见 | 执行[网络初始化门禁](../guides/lab-network-deployment.md#首次安装的网络初始化门禁)，核对多地址网卡的收包绑定与池子网，分别报告服务、租约、发现、身份核验；用户取消提权、设备离线及未续租均保留准确状态 |
| DHCP 重新分配后旧地址失效 | 对已登记且允许跟随地址的 VISA LAN 资产，验证[本机 DHCP 租约发现](../architecture/lan-discovery.md#本机-dhcp-租约发现)读取当前 IP、重新查询完整身份并保留资产配置；不把首次分配地址或旧租约复制为新电脑的固定地址 |
| 二次安装、升级、失败或卸载影响已有资料 | 检测并复用正常组件，维护前保存快照，重复修复不重复建规则；只回滚本应用拥有且未被外部修改的设置，保留库存、历史、离线缓存与待重启状态 |

上述结果须写入本机维护报告，并在干净 Windows 10/11 x64、离线、普通用户、拒绝提权、已有共享驱动及重复修复场景验收。尚未完成的检测、自动配置和目标电脑测试继续阻断正式发布，不用本机成功代替跨电脑通过。

## 验收与发布

目录包的唯一程序入口为 `LabControl.exe`。双击打开桌面，客户端使用 `--agent-connector` 启动标准流连接器。升级后重新导出 Codex 配置。见[MCP 接入指南](../guides/agent-collaboration.md)。

原部署阶段证据见[历史部署验收记录](../reviews/desktop-deployment-review.md)；此次瘦身证据见[仓库瘦身验收](../reviews/repository-slimming-review.md)。

开发回归覆盖缺失/损坏材料、架构、未登记依赖、源码及冻结 worker、中文路径、转换失败保留数据、设置页异步/取消/失败/导出、网络方案冲突和旧快照。文档执行生成一致性及链接导航检查。

正式发布须在干净 Windows 10/11 x64 上验证离线安装、普通权限启动、已装不同 VISA 的电脑、无驱动/损坏缓存、重复修复、拒绝提权、需重启、升级/卸载、低磁盘空间，以及各实际接口和型号。按设备分别留档；发布签名、许可材料、安装器恢复、目标电脑和实机验收缺一项都保留待完成状态。

设计依据：[PyInstaller 运行模式](https://pyinstaller.org/en/stable/operating-mode.html)、[冻结进程与子进程](https://pyinstaller.org/en/stable/common-issues-and-pitfalls.html)、[Qt Windows 支持](https://doc.qt.io/qt-6/supported-platforms.html)。版本升级须重新确认 Windows 10 及厂商驱动兼容性。
