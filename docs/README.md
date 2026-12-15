# 项目文档

从要做的事情进入。型号协议、范围、专属测试和说明以型号包为维护源；具体资产的实测证据只保存在运行目录。

## 使用软件

- [安装与启动](../README.md)
- [环境检查与组件准备](guides/control-and-monitoring.md#环境检查与组件准备)、[启动失败时的基础诊断](development/desktop-deployment.md#启动失败时的基础诊断)
- [控制与监测](guides/control-and-monitoring.md)、[输入范围规则](guides/input-ranges.md)
- [自定义监视列表](guides/control-and-monitoring.md#自定义监视列表)：预设、独立窗口、阈值和共享采集
- [历史采集与数据处理](guides/data-processing.md)：单设备/批量历史、完整曲线、逐帧时间线及论文插图
- [MCP 接入](guides/agent-collaboration.md)：本机端口、自动授权、槽位查询、Codex 配置和结果下载
- [相噪定时采集与 ADEV/MDEV](requirements/realtime-monitoring.md#相噪仪定时采集)：仪器测控中固定一分钟采集、原始相位与统计结果、自动保存及实测边界
- [光功率计全通道实时监测](guides/control-and-monitoring.md#光功率计全通道监测)：通道筛选、W 显示与自动连续记录
- [连接与实机操作](testing/hardware-testing.md)、[实验网发现](architecture/lan-discovery.md)
- [实验网络部署与换电脑](guides/lab-network-deployment.md)：首次初始化门禁、通用 DHCP 地址池、多地址网卡绑定及设备接入验收
- [配置示例](../config/examples/README.md)、[Python 示例](../examples/README.md)

## 接入新设备

- [新设备接入流程](testing/onboarding.md)、[模板](testing/templates/README.md)
- [前端设计规范与组件库](architecture/frontend-design-system.md)：界面路线（公共页 / 扩展公共页 / 型号专属页）、组件目录、仪器页骨架、禁止事项与界面验收
- [型号导航](devices/README.md)、[原始设备清单对应](device-research-index.md)
- [能力矩阵](generated/capability-matrix.md)及 [JSON](generated/capability-matrix.json)
- [设备模块维护规范](architecture/device-modules.md)

## 查看测试记录

- [实机记录与离线台账](testing/records.md)：逐台、逐接口、逐项目及待核对项
- [软件验证](development/software-validation.md)、[界面验收记录](reviews/README.md)
- [频谱界面原批次评审](reviews/spectrum-review.md)、[电源四宫格原批次评审](reviews/power-supply-review.md)：历史证据，现行行为见使用指南
- [历史档案](archive/README.md)：历史数字和设想不代表当前状态

## 开发维护

- [开发环境](development/environment.md)、[首次部署依赖检查与修复](development/environment.md#首次部署的依赖检查)、[依赖与资料](development/references.md)
- [桌面部署与环境修复](development/desktop-deployment.md)：组件台账、联网/离线构建和设置内准备
- [依赖下载资源](generated/download-resources.md)：按清单生成的国内镜像/官方直连地址与验证状态
- [文档维护约定及兼容入口](development/documentation.md)
- [系统架构](architecture/system-architecture.md)、[技术栈](architecture/technology-stack.md)、[前端架构](architecture/frontend-framework.md)、[前端设计规范](architecture/frontend-design-system.md)
- [兼容接口](protocols/device-compatibility.md)、[传输协议](protocols/visa-scpi.md)、[数据模型](data/data-model.md)
- [需求与实现边界](requirements/overview.md)
- [协作要求](../AGENTS.md)、[确认的设计基线](../direction-approved.md)
