"""Versioned MCP tool inputs for the shared internal endpoint."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import Future
from typing import Annotated, Any, Literal

import mcp.types as types
from mcp.server.lowlevel import Server
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from lab_control.application.agents.policy import INTERNAL_CLIENT
from lab_control.domain.instruments import DeviceError, jsonable
from lab_control.domain.metrics import ExperimentRecordingIds


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Grant(Empty):
    grant_id: str = Field(min_length=1, max_length=128)


class Device(Grant):
    device_id: str = Field(min_length=1, max_length=128)


class Slots(Grant):
    category: str | None = Field(default=None, min_length=1, max_length=128)
    workspace: Literal["general", "electronic", "optical"] = "general"


class Slot(Grant):
    slot_id: str = Field(min_length=1, max_length=128)
    workspace: Literal["general", "electronic", "optical"] = "general"


class Request(Device):
    request_id: str = Field(min_length=1, max_length=128)


class Connect(Request):
    configure_acquisition: bool = False


class Read(Device):
    operations: list[str] = Field(min_length=1, max_length=32)
    channel: int = Field(default=1, ge=1)


class Preview(Device):
    partial: bool = False
    operation: str = Field(min_length=1, max_length=128)
    parameters: dict[str, Any]
    channel: int = Field(default=1, ge=1)


class Apply(Request):
    preview_id: str


class Acquisition(Empty):
    kind: str = Field(
        default="scalar",
        max_length=128,
        description="Use a kind advertised by this model's data sources, e.g. waveform or scalar",
    )
    channels: list[Annotated[int, Field(ge=1)]] = Field(
        default_factory=lambda: [1], min_length=1, max_length=1024
    )
    points: int = Field(default=1000, ge=1, le=4_000_000)
    quantity: str = Field(default="", max_length=128)
    initiate: bool = False
    waveform_extent: Literal["default", "screen", "memory"] = "default"
    duration: float | None = Field(default=None, gt=0)
    sample_rate: float | None = Field(default=None, gt=0)


class Capture(Request):
    request: Acquisition


class SaveFrame(Request):
    source: str = Field(min_length=1, max_length=128)
    channel: int = Field(ge=1)
    mode: Literal["png", "csv", "both"]
    destination: Literal["labcontrol", "client"]
    stem: str = Field(min_length=1, max_length=180)
    directory: str = Field(default="", max_length=32767)


class Monitor(Capture):
    interval: float = Field(default=0.5, ge=0.05, le=60)


class Task(Grant):
    task_id: str


class Tasks(Grant):
    history_limit: int = Field(default=200, ge=0, le=200)
    history_offset: int = Field(default=0, ge=0)


class Stop(Task):
    request_id: str = Field(min_length=1, max_length=128)


class Latest(Device):
    kind: str = "scalar"
    quantity: str = ""
    channel: int = Field(default=1, ge=1)


class Artifacts(Grant):
    task_id: str = ""


class Artifact(Grant):
    artifact_id: str


class Recordings(Grant):
    device_id: str = ""
    recording_id: str = Field(default="", max_length=128)
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class Process(Request):
    recording_id: str = Field(min_length=1, max_length=128)
    profile_id: str = Field(min_length=1, max_length=64)
    parameters: dict[str, Any] = Field(default_factory=dict)
    allow_partial: bool = False
    force: bool = False


class Experiment(Grant):
    device_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=128)
    profile_id: str = Field(min_length=1, max_length=64)
    capture_parameters: dict[str, Any] = Field(default_factory=dict)
    parameters: dict[str, Any] = Field(default_factory=dict)
    recording_ids: ExperimentRecordingIds | None = None


class ProcessingResults(Grant):
    device_id: str = ""
    recording_id: str = ""
    profile_id: str = ""


class ProcessingCapabilities(Grant):
    device_id: str = Field(min_length=1, max_length=128)


class ProcessingResult(Grant):
    result_id: str = Field(min_length=1, max_length=128)


# name, input, description, cached/read-only. Device reads are conservatively
# marked as operations; annotations describe behavior, never enforce authority.
TOOLS = (
    ("get_server_info", Empty, "查看服务信息与本机签发的共享实验授权；先调用此工具。", True),
    ("list_devices", Grant, "列出实验授权内的设备和缓存状态；不扫描仪器。", True),
    ("list_slots", Slots, "列出已授权设备绑定的功能槽位及缓存状态；不连接或访问仪器。", True),
    ("resolve_slot", Slot, "解析槽位当前绑定及指纹；结果是快照，不锁定设备或扩大授权。", True),
    ("get_capabilities", Device, "读取连接会话的能力、单位、通道、范围与副作用说明。", True),
    ("get_device_state", Device, "读取缓存的会话、监测和记录状态；输出未知不能解释为关闭。", True),
    ("get_live_state", Grant, "一次读取授权内的缓存设备状态和活动任务，不取历史，不访问设备。", True),
    (
        "connect_device",
        Connect,
        "连接或复用会话，默认跳过采集初始化。先查看结果 record_on_connect 的本机策略、活动状态与可见任务 ID，再决定是否启动记录。",
        False,
    ),
    ("disconnect_device", Request, "断开空闲设备；活动任务必须先明确停止并完成收尾。", False),
    ("read_parameters", Read, "通过设备原 worker 读取参数；需设备读取权限，记录期间可能拒绝。", False),
    (
        "preview_change",
        Preview,
        "完整参数只校验。partial=true 且 read_merge 缺少字段时，需 read_parameters 权限并等待设备读回。"
        "预览不执行写入，五分钟内有效，绑定会话及配置版本。",
        False,
    ),
    ("apply_change", Apply, "执行已预览且获授权的修改；request_id 防重，冲突需重新规划。", False),
    (
        "save_frame",
        SaveFrame,
        "采集指定数据源一次，保存 PNG、CSV 或两者。client 目标返回可下载的任务文件；目录由客户端解释。",
        False,
    ),
    (
        "acquire_once",
        Capture,
        "采集一帧并保存。将返回的 data.id 用作 task_id，按 complete 核对通道完整性。",
        False,
    ),
    ("start_monitoring", Monitor, "启动监测并返回任务；软件负责采集节奏，断线不停止。", False),
    ("start_recording", Monitor, "启动逐帧记录并返回任务；参数锁保留至二进制收尾完成。", False),
    ("list_tasks", Tasks, "查看授权内活动任务和分页历史。history_limit=0 仅返回活动任务。", True),
    (
        "get_task_status",
        Task,
        "记录结果中 complete 表示采样完整性，recording_status 表示保存状态。中断或未知结果不得重发写入。",
        True,
    ),
    (
        "get_latest_measurement",
        Latest,
        "仅读取指定通道的缓存。不可用时 code 区分未采到、过载和数据过期。",
        True,
    ),
    ("stop_task", Stop, "请求停止指定任务并排空记录；已接受命令不能撤回，输出不自动改变。", False),
    ("list_artifacts", Artifacts, "列出授权范围内的实验文件引用；无任意目录浏览能力。", True),
    ("get_artifact", Artifact, "获取产物元数据与下载路径；下载时再次检查实验授权。", True),
    ("get_processing_capabilities", ProcessingCapabilities, "查看已授权型号支持的指标处理能力。", True),
    (
        "list_recordings",
        Recordings,
        "按设备或 recording_id 分页列举记录。verification 区分已核验、缓存、未核验和变更。"
        "verification_required 时按 recording_id 单独查询。处理前仍会完整校验。",
        True,
    ),
    ("start_processing", Process, "提交离线指标任务；同输入默认复用结果，force 显式重新计算。", False),
    ("start_experiment", Experiment, "从 recording_ids 指定的记录计算，或按型号声明有限采数后计算。", False),
    ("list_processing_results", ProcessingResults, "列出已保存的指标结果引用；不重新计算。", True),
    ("get_processing_result", ProcessingResult, "读取持久指标结果、单位、质量及来源；不连接或计算。", True),
)


def create_mcp_server(service) -> Server:
    schemas = {name: model for name, model, _description, _read in TOOLS}

    async def list_tools(_context, _params):
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=name,
                    description=description,
                    input_schema=model.model_json_schema(),
                    annotations=types.ToolAnnotations(
                        read_only_hint=read,
                        destructive_hint=not read,
                        idempotent_hint=read,
                        open_world_hint=False,
                    ),
                )
                for name, model, description, read in TOOLS
            ]
        )

    async def call_tool(_context, params):
        client = INTERNAL_CLIENT
        try:
            model = schemas.get(params.name)
            if model is None:
                raise DeviceError("工具不存在", "unsupported")
            supplied = params.arguments or {}
            if params.name == "start_experiment" and (
                "command" in supplied or supplied.get("profile_id") == "local.command"
            ):
                raise DeviceError("临时命令处理已移除，请使用型号提供的指标。", "processing_unsupported")
            arguments = model.model_validate(supplied).model_dump(exclude_unset=True)
            result = await asyncio.to_thread(getattr(service, params.name), client, **arguments)
            if isinstance(result, Future):
                result = await asyncio.shield(asyncio.wrap_future(result))
            payload = {"ok": True, "data": jsonable(result)}
            service.repository.audit_sink.try_record(
                "agent_tool_completed", client_id=client, tool=params.name, arguments=arguments
            )
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text", text=json.dumps(payload, ensure_ascii=False, allow_nan=False)
                    )
                ],
                structured_content=payload,
            )
        except (DeviceError, ValidationError, ValueError, KeyError, TypeError, OSError) as exc:
            service.repository.audit_sink.try_record(
                "agent_tool_rejected",
                client_id=client,
                tool=params.name,
                code=getattr(exc, "code", "invalid_parameter"),
            )
            payload = {
                "ok": False,
                "code": getattr(exc, "code", "invalid_parameter"),
                "message": "文件读写失败" if isinstance(exc, OSError) else str(exc),
            }
            return types.CallToolResult(
                is_error=True,
                content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
                structured_content=payload,
            )

    return Server(
        "LabControl",
        version="1.0",
        instructions=(
            "先查看授权与设备能力。仅操作明确选定的资产。写入先预览，使用唯一 request_id。任务返回的 data.id 用作 task_id。"
            "超时或不确定结果先查询任务，禁止换 ID 重发。采集由软件调度，不用循环调用工具模拟采样。"
            "测量错误、模拟结果和未实测状态必须如实说明。"
        ),
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        get_tool_input_schema=lambda name: schemas[name].model_json_schema() if name in schemas else None,
    )
