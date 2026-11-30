<!-- Generated from an independent device package; edit its README.md. -->

维护源：[包内 README](../../../src/lab_control/instruments/devices/liquid_moku_pro/README.md)。修改维护源后重新生成。

# Liquid Instruments Moku:Pro

## 能力与协议

测量面板分别选择 IN1～IN4，信号源选择 OUT1～OUT4。三个面板共用一个设备会话。首次操作按需复用或启用对应功能。

| 功能 | 范围 |
|---|---|
| 监视列表 | ch1～ch4 各可勾选示波器波形的「平均值」和「峰峰值」（V）。示波器面板每次监测一路，收到该物理通道的完整电压波形时更新。已接通的输入也可在仪器空闲时点击「采一次」。 |
| 采集与保存 | 两个测量面板独立选择 IN1～IN4；同一物理输入共用前端；在一个设备工作线程交替读完整帧，并非硬件触发同步。|
| 离线回放与导出 | 示波器（s、V）/频谱仪（Hz、dBm）；逐帧保留角色、物理通道、坐标和前端快照。|
| MCP 能力与参数 | 通道、保守范围及确认门控由能力表提供；不把写回执当作物理测量。|
| MCP 远程采集 / 指标 | 每次选择一路。001340 已通过桌面 MCP 验证输入路由、波形监测、频谱采集及关闭状态的输出路由读回。|

## 连接与驱动

MokuOS 4.4 使用多仪器模式。LabControl 在确认实际操作后取得非强制会话，读回四个位置上的功能。已有功能可位于任意位置；有空位时使用匹配设备版本的官方功能包，并核对加载结果。

通过 `_moku._tcp.local.` 找到候选，以 REST 读取完整型号、序列号和 MokuOS 4.4。广播端口不是 REST 端口。网络要求：同一实验网的 mDNS（UDP 5353）和设备 HTTP（TCP 80）。动态地址由发现取得；链路本地 IPv6 保留网卡作用域。应用不改网、不走代理、不跟随重定向。Windows 官方上位机材料登记为 `liquid-moku-desktop`；Python 版本材料见下载资源页。新功能使用设备中已有的包或本机 Moku 官方安装目录中的对应构建，无需联网下载。

## 单位与限制

示波器和频谱仪各选择一路物理输入，两者可观察同一路。选择输出只切换操作对象，开启输出仍需确认 0 dB 增益、50 Ω 终端和实际负载。应用只会移动经核实已关闭的自有输出路由。实际独立波形数取决于已部署信号源。记录期间沿用参数锁，允许另一面板加入已接好的输入。

## 可调采集参数

石墨示波器面板使用“水平、垂直、触发、采集”四个页签。时基按每格秒数输入，与水平偏移、触发相对时窗联动。十格时轴与八格电压网格沿用项目的示波器图表，显示当前通道的每格电压、峰峰值、有效值和估算频率。手动显示档位与垂直中心调整本地视图，输入衰减、带宽和触发设置写入设备。

石墨频谱面板把频率、幅度、带宽和软件 Marker 直接列在参数卡上。两组频率输入联动。显示参考电平控制本地 dBm 纵轴的上边界，手动范围宽度为 100 dB；输入衰减控制物理前端。固定 Marker 显示指定频点的读数，跟踪 Marker 在选定搜索范围内逐帧寻峰。Marker 按设备和物理通道保存。两个面板都支持刷新设备参数、保留未提交的草稿和按一次“应用修改”依次写入已改项目。

两个面板均可设置物理输入的阻抗、耦合、衰减和 300 / 600 MHz 模拟带宽，默认保留已有带宽。应用后立即读回，随后两个面板的采集帧也携带相同物理输入的前端快照。[四槽模式模拟前端](https://apis.liquidinstruments.com/api/reference/mim/set_frontend.html)

示波器面板可设触发点两侧的时窗和帧点数上限（128 至 16384 的二次幂）、普通或精密采集、Linear / SinX / Gaussian 插值。边沿触发支持当前物理输入对应的显示通道或外部触发源、Auto / Normal、上升沿 / 下降沿 / 双沿和 −20 至 +20 V 电平。面板独立读回时窗、采样率、采集模式与插值方式，实际点数取自返回帧。触发设置显示写入回执。[厂商时基](https://apis.liquidinstruments.com/api/reference/oscilloscope/set_timebase.html) · [边沿触发](https://apis.liquidinstruments.com/api/reference/oscilloscope/set_trigger.html) · [示波器读回](https://apis.liquidinstruments.com/api/reference/oscilloscope/getters.html)

频谱仪支持按起止频率或中心频率与跨度设置频段。厂商的频段函数页列出 Pro 的常规范围 0 至 300 MHz；4.1.1 版本说明及 API 总览说明了 600 MHz 扩展模式。面板在发送超过 300 MHz 的请求前，先读回所选物理输入的带宽；只有确认前端为 600 MHz 时才发送，随后核对仪器槽的实际频段。[频段函数](https://apis.liquidinstruments.com/api/reference/specan/set_span.html) · [频谱扩展说明](https://apis.liquidinstruments.com/api/reference/) · [4.1.1 变更记录](https://apis.liquidinstruments.com/api/changelog/changelog.html)

RBW 可选自动、手动或最小，面板显示设备取整后的实际带宽。可选九种窗函数，也可按秒设置帧平均的目标时长。频段、RBW 和窗函数有独立读回，平均时长显示写入回执。时基、频段等设置作用于所在仪器槽的全部通道。[RBW](https://apis.liquidinstruments.com/api/reference/specan/set_rbw.html) · [窗函数](https://apis.liquidinstruments.com/api/reference/specan/set_window.html) · [帧平均](https://apis.liquidinstruments.com/api/reference/specan/set_averaging.html)

## 文件与公共依赖

[协议](../../../src/lab_control/instruments/devices/liquid_moku_pro/protocol.py)、[适配器](../../../src/lab_control/instruments/devices/liquid_moku_pro/adapter.py)、[DNS-SD](../../../src/lab_control/instruments/devices/liquid_moku_pro/discovery.py)、[工作页](../../../src/lab_control/instruments/devices/liquid_moku_pro/workspace.py)、[实机计划](../../../src/lab_control/instruments/devices/liquid_moku_pro/hardware/README.md)。锁、调度、记录、回放与文件布局复用公共层。

## 界面接入

按[前端设计规范](../../architecture/frontend-design-system.md#1-先选界面路线)属于路线 C（型号专属页）。公共类别页按“一台设备对应一个类别”组织，无法表达同一资产的三个角色共用物理输入、按角色分配端口和参数锁，所以注册 `role_page_factory` 与 `role_categories`，在信号源、示波器、频谱仪三个类别下各打开一个 `RolePage`。

页面只做布局和信号连接：页头为 `DeviceSelector` 加运行与记录按钮，测量面板沿用公共图表卡和参数卡骨架（`Card`、`ReadoutStrip`、`Section`、`Segmented`、`ParameterEditor`、`frame.page_layout`/`show_state`）。绘图类继承示波器和频谱仪的公共绘图类。包内没有样式表、颜色或字体常量。

三个角色可以同时运行。每页的[角色条](../../../src/lab_control/instruments/devices/liquid_moku_pro/role_bar.py)列出信号源、示波器和频谱仪的状态，点击角色即可切换到同一设备的对应面板。示波器和频谱仪测量同一输入时，角色条会标出物理通道。修改该通道的阻抗、耦合、衰减或带宽会同时影响两种测量。

信号源卡片和角色条共用当前设备会话的输出命令回执。每个通道分别显示“输出中”“已关闭”或“状态待核实”。设备可能已执行写入但回执异常时，该通道立即转为待核实。新会话从“无输出回执”开始。切换面板只读取会话快照。前面板或厂商上位机另行修改的输出状态需要单独核实。

示波器和频谱仪共用一个记录文件。逐帧记录时，相应面板的图表卡显示红色描边。停止最后一个记录角色后，描边和“收尾中”提示保留到二进制写盘完成，同时监测的其他角色仍显示采集状态。相关回归见[工作区测试](../../../src/lab_control/instruments/devices/liquid_moku_pro/tests/test_workspace.py)和[模拟 CH1 回接测试](../../../src/lab_control/instruments/devices/liquid_moku_pro/tests/test_graphite_loopback.py)。

## 测试入口与实机状态

石墨工作区从信号源、示波器和频谱仪三个分类打开同一台 Moku:Pro。运行
`python -m pytest src/lab_control/instruments/devices/liquid_moku_pro/tests/test_graphite_loopback.py`
可复现 CH1 模拟回接。用例通过面板设置 100 mVpp 的 10 kHz 和 20 kHz 正弦波，验证时窗、下降沿触发点、频段、手动 RBW 读回、独立停止记录与关闭输出后的对照，在 pytest 临时目录保存面板截图和模拟读数。

| 功能 / 通道 | 证据 | 分项结果 |
|---|---|---|
| 型号 / 序列号 | 正式网口 REST 只读预检；原始回包仅在运行目录 | 已核对 |
| 001340 物理输入 | 原有 run.bat 启动桌面，示波器 IN1 与频谱仪 IN4 同时采集，再将频谱仪切到 IN1 | 两个面板均返回完整帧，切换期间示波器序号继续增长 |
| 001340 物理输出 | 在关闭状态依次切换 OUT1、OUT2、OUT3、OUT4、OUT1 | 每次读回均确认所选源只连接一个物理输出。此次未做带载波形测量 |
| 三分类面板 | 经典工作区分类卡片、实机会话重连和三个角色的槽号读回 | 四槽会话和面板入口通过 |
| 自动分配、双路采集与记录 | 脚本化设备配合正式面板按钮、记录与导出回归 | 软件通过，不代表实机测量通过 |
| 信号源 ch1 → 示波器 ch1 / 频谱仪 ch1 | 两个频率各采三组真实帧，另采关输出对照 | 两面板采集通过。本次物理输入未检出设定信号，面板外接线路径待核验 |
| 机内数字路由对照 | 独立的 FPGA 通路同时送入示波器和频谱仪 | 两面板均检出 10 kHz 和 20 kHz 参考信号 |
| ch2、ch3、ch4 物理输出测量 | 不在本次授权范围 | 未测 |

## 已知限制与待测

共享前端参数作用于同一物理输入。读取完整帧前后核对配置，配置变化或来源不明时拒收该帧。

## 扩展与移除

修改本包并重新生成型号文档。移除唯一注册项后保留用户资产与历史记录。

## 注册能力（自动生成）

范围、单位及命令来自当前注册定义；资产级实测结果见运行目录。

| 操作 | 参数 / 单位 / 范围 | 作用域 | 方向 | 额外确认 | 状态 |
| --- | --- | --- | --- | --- | --- |
| `connect_generator_channel` | 无 | 通道 | /写 | 需要 | 软件已实现；实测按资产查证 |
| `shared_frontend` | impedance: enum  50OHM/1MOHM; coupling: enum  DC/AC; attenuation: enum  0DB/20DB/40DB; bandwidth: enum  300MHZ/600MHZ | 通道 | 读/写 | 需要 | 软件已实现；实测按资产查证 |
| `attach_workspace` | 无 | 整机 | /写 | 需要 | 软件已实现；实测按资产查证 |
| `scope_samplerate` | 无 | 整机 | 读 | 无需 | 软件已实现；实测按资产查证 |
| `scope_timebase` | t1: number s [None, None]; t2: number s [None, None]; max_length: integer  128/256/512/1024/2048/4096/8192/16384 | 整机 | 读/写 | 需要 | 软件已实现；实测按资产查证 |
| `scope_trigger` | source: enum  CURRENT/EXTERNAL; mode: enum  AUTO/NORMAL; edge: enum  RISING/FALLING/BOTH; level: number V [-20, 20] | 通道 | /写 | 需要 | 软件已实现；实测按资产查证 |
| `scope_acquisition` | mode: enum  NORMAL/PRECISION | 整机 | 读/写 | 需要 | 软件已实现；实测按资产查证 |
| `scope_interpolation` | interpolation: enum  LINEAR/SINX/GAUSSIAN | 整机 | 读/写 | 需要 | 软件已实现；实测按资产查证 |
| `spectrum_span` | frequency1: number Hz [0, 600000000.0]; frequency2: number Hz [0, 600000000.0] | 整机 | 读/写 | 需要 | 软件已实现；实测按资产查证 |
| `spectrum_rbw` | mode: enum  AUTO/MANUAL/MINIMUM; rbw_value: number Hz [0, None] | 整机 | 读/写 | 需要 | 软件已实现；实测按资产查证 |
| `spectrum_window` | window: enum  RECTANGULAR/BARTLETT/HAMMING/HANN/BLACKMANHARRIS/FLATTOP/NUTTALL/GAUSSIAN/KAISER | 整机 | 读/写 | 需要 | 软件已实现；实测按资产查证 |
| `spectrum_averaging` | target_duration: number s [0, None] | 整机 | /写 | 需要 | 软件已实现；实测按资产查证 |
| `standard_waveform` | frequency: number Hz [1, 1000000.0]; amplitude: number Vpp [0.004, 0.1] | 通道 | /写 | 需要 | 软件已实现；实测按资产查证 |
| `waveform_stop` | 无 | 通道 | /写 | 需要 | 软件已实现；实测按资产查证 |
| `select_measurement_input` | role: enum  WAVEFORM/SPECTRUM | 通道 | /写 | 需要 | 软件已实现；实测按资产查证 |
