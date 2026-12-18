"""通过 MCP 查询监控能力，通过 A2A 委托独立设备 Agent。"""

import asyncio
import logging
import os
import re
from typing import Any
from uuid import uuid4

import httpx
from a2a.client import A2ACardResolver, ClientConfig, ClientFactory
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.apps import A2AStarletteApplication
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentSkill, DataPart, Message, Part, Role, TaskState
from a2a.utils import new_agent_text_message, new_task
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.routing import Mount

from backend.event_store import EventStore

log = logging.getLogger(__name__)


def monitor_url():
    return os.environ.get("MONITOR_API_URL", "http://127.0.0.1:8000").rstrip("/")


def mcp_url():
    return os.environ.get("MONITOR_MCP_URL", "http://127.0.0.1:8001/mcp")


def device_url():
    return os.environ.get("MONITOR_A2A_URL", "http://127.0.0.1:8002").rstrip("/")


async def camera_readings():
    async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
        response = await client.get(f"{monitor_url()}/api/agent/cameras")
        response.raise_for_status()
        return response.json()


async def camera_reading(camera_id):
    readings = await camera_readings()
    camera = next((cam for cam in readings["cameras"] if cam["id"] == camera_id), None)
    return {"camera": camera, "observed_at": readings["observed_at"]}


def public_alert(alert):
    if alert and alert.get("review"):
        return {**alert, "review": {"decision": alert["review"]["decision"]}}
    return alert


def build_mcp(store: EventStore):
    mcp = FastMCP("Security Monitor", stateless_http=True, json_response=True)

    @mcp.tool(structured_output=True)
    async def list_cameras() -> dict[str, Any]:
        """列出摄像头和当前预览、检测源状态。"""
        readings = await camera_readings()
        return {**readings, "cameras": [
            {key: cam[key] for key in ("id", "name", "preview_state", "detection_state",
                                       "detection_mode", "detection_ready")}
            for cam in readings["cameras"]
        ]}

    @mcp.tool(structured_output=True)
    async def get_camera_status(camera_id: str) -> dict[str, Any]:
        """查询摄像头当前状态、检测阈值和岗位。observed_at 为观测时刻。"""
        return await camera_reading(camera_id)

    @mcp.tool(structured_output=True)
    async def list_alerts(camera_id: str | None = None, kind: str | None = None,
                          since: float | None = None, until: float | None = None,
                          limit: int = 50) -> dict[str, Any]:
        """按摄像头、sleep/leave、Unix 秒区间查询告警。"""
        events = await asyncio.to_thread(store.list, min(max(limit, 1), 200),
                                         camera_id, kind, since, until)
        return {"alerts": [public_alert(event) for event in events]}

    @mcp.tool(structured_output=True)
    async def get_alert_detail(event_id: str) -> dict[str, Any]:
        """读取告警、岗位、持续时间和证据路径或录像状态。路径相对于监控站点。"""
        return {"alert": public_alert(await asyncio.to_thread(store.get, event_id))}

    @mcp.tool(structured_output=True)
    async def get_event_frames(event_id: str) -> dict[str, Any]:
        """获取告警截图和最多两张录像关键帧，返回受限大小的 JPEG 图像。"""
        if not re.fullmatch(r"[0-9a-f]{12}", event_id):
            raise ValueError("无效事件编号")
        async with httpx.AsyncClient(timeout=6, trust_env=False) as client:
            response = await client.get(f"{monitor_url()}/api/agent/evidence/{event_id}/frames")
            response.raise_for_status()
            return response.json()

    @mcp.tool(structured_output=True)
    async def get_camera_frame(camera_id: str) -> dict[str, Any]:
        """读取检测源最近十秒内的当前帧；不新建摄像头连接，当前画面不能替代历史证据。"""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", camera_id):
            raise ValueError("无效摄像头编号")
        async with httpx.AsyncClient(timeout=6, trust_env=False) as client:
            response = await client.get(f"{monitor_url()}/api/agent/cameras/{camera_id}/frame")
            response.raise_for_status()
            return response.json()

    @mcp.tool(structured_output=True)
    async def get_alert_report(since: float, until: float,
                               camera_id: str | None = None) -> dict[str, Any]:
        """按事件类型及人工复核结果分组统计。传入 Unix 秒，结束时间不包含在区间内。"""
        if not since < until:
            raise ValueError("since 必须小于 until")
        rows = await asyncio.to_thread(store.counts, since, until, camera_id)
        return {"since": since, "until": until, "camera_id": camera_id, "groups": rows,
                "total": sum(row["count"] for row in rows)}

    @mcp.tool(structured_output=True)
    async def list_training_candidates(camera_id: str | None = None,
                                       limit: int = 50) -> dict[str, Any]:
        """列出已确认或驳回且仍有证据的事件，供人工标注。"""
        items = await asyncio.to_thread(store.training_candidates, min(max(limit, 1), 200), camera_id)
        return {"candidates": items}

    @mcp.tool(structured_output=True)
    async def save_feedback(event_id: str) -> dict[str, Any]:
        """持久化告警证据引用和当前人工复核结论，重复调用更新同一记录。"""
        return await asyncio.to_thread(store.save_feedback, event_id)

    @mcp.tool(structured_output=True)
    async def create_retraining_request(event_id: str) -> dict[str, Any]:
        """已回流且复核通过筛选的事件生成待标注重训请求，不执行训练。"""
        return await asyncio.to_thread(store.create_retraining_request, event_id)

    @mcp.tool(structured_output=True)
    async def list_retraining_requests(limit: int = 50) -> dict[str, Any]:
        """查询已持久化的重训请求及证据引用。"""
        return {"requests": await asyncio.to_thread(store.list_retraining_requests, min(max(limit, 1), 200))}

    @mcp.tool(structured_output=True)
    async def get_agent_flow(event_id: str | None = None, limit: int = 100) -> dict[str, Any]:
        """查询真实 Agent 执行记录，按发生顺序返回。"""
        return {"entries": await asyncio.to_thread(store.flow, None, min(max(limit, 1), 200), event_id)}

    @mcp.tool(structured_output=True)
    async def list_reid_tracks(camera_id: str | None = None, limit: int = 30) -> dict[str, Any]:
        """查询匿名 ReID 外观候选及各镜头出现记录；相似度不代表身份确认。"""
        params = {"limit": min(max(limit, 1), 100)}
        if camera_id:
            params["camera_id"] = camera_id
        async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
            response = await client.get(f"{monitor_url()}/api/reid/identities", params=params)
            response.raise_for_status()
            return response.json()

    @mcp.tool(structured_output=True)
    async def get_reid_track(identity_id: str) -> dict[str, Any]:
        """读取一个匿名轨迹的最近跨镜出现记录，不读取或返回特征向量。"""
        if not re.fullmatch(r"P-\d{6,12}", identity_id):
            raise ValueError("请提供有效的匿名轨迹编号")
        async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
            response = await client.get(f"{monitor_url()}/api/reid/identities/{identity_id}")
            response.raise_for_status()
            return response.json()

    return mcp


async def call_monitor_tool(tool, arguments):
    async with asyncio.timeout(8):
        async with httpx.AsyncClient(timeout=6, trust_env=False) as client:
            async with streamable_http_client(mcp_url(), http_client=client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool, arguments)
                    if result.isError or result.structuredContent is None:
                        raise RuntimeError(f"MCP tool failed: {tool}")
                    return result.structuredContent


async def collect_evidence(event_id):
    async with asyncio.timeout(12):
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            async with streamable_http_client(mcp_url(), http_client=client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool("get_alert_detail", {"event_id": event_id})
                    if result.isError or not result.structuredContent:
                        raise RuntimeError("MCP failed to read alert")
                    event = result.structuredContent["alert"]
                    if not event:
                        raise RuntimeError("Event is missing from MCP")
                    camera = await session.call_tool("get_camera_status", {"camera_id": event["camera_id"]})
                    return event, (None if camera.isError else camera.structuredContent)


class DeviceExecutor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        message = context.message
        arguments = next((part.root.data for part in message.parts
                          if isinstance(part.root, DataPart)), {}) if message else {}
        camera_id = arguments.get("camera_id")
        if (not isinstance(camera_id, str) or not 1 <= len(camera_id) <= 128
                or arguments.get("skill") != "diagnose_camera"):
            await event_queue.enqueue_event(new_agent_text_message("请提供 diagnose_camera 和 camera_id"))
            return
        task = context.current_task or new_task(message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        try:
            result = await camera_reading(camera_id)
        except (httpx.HTTPError, ValueError):
            await updater.failed(new_agent_text_message("监控后端当前不可访问",
                                                       task.context_id, task.id))
            return
        camera = result["camera"]
        if not camera:
            finding = "unknown_camera"
        elif not camera["detection_enabled"]:
            finding = "disabled"
        elif camera["detection_state"] != "online" or not camera["detection_ready"]:
            finding = "degraded"
        elif camera["detection_mode"] == "snapshot":
            finding = "snapshot"
        else:
            finding = "online"
        evidence = {
            "camera_id": camera_id, "observed_at": result["observed_at"], "finding": finding,
            "scope": "current",
            "detection_state": camera["detection_state"] if camera else None,
            "detection_mode": camera["detection_mode"] if camera else None,
        }
        await updater.add_artifact([Part(root=DataPart(data=evidence))], name="camera_diagnosis")
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.current_task:
            task = context.current_task
            await TaskUpdater(event_queue, task.id, task.context_id).cancel()


def child_agent_url(path):
    return f"{device_url()}/{path}" if path else device_url()


class EventExecutor(DeviceExecutor):
    def __init__(self, skill, handler):
        self.skill = skill
        self.handler = handler

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        message = context.message
        arguments = next((part.root.data for part in message.parts
                          if isinstance(part.root, DataPart)), {}) if message else {}
        if arguments.get("skill") != self.skill:
            await event_queue.enqueue_event(new_agent_text_message(f"请指定技能 {self.skill}"))
            return
        task = context.current_task or new_task(message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        await updater.start_work()
        try:
            evidence = await self.handler(arguments)
        except ValueError as exc:
            await updater.failed(new_agent_text_message(str(exc), task.context_id, task.id))
            return
        except Exception:
            log.exception("子 Agent %s 未能读取监控数据", self.skill)
            await updater.failed(new_agent_text_message("监控工具当前不可用", task.context_id, task.id))
            return
        await updater.add_artifact([Part(root=DataPart(data=evidence))], name=self.skill)
        await updater.complete()


async def read_event(arguments):
    event_id = arguments.get("event_id")
    if not isinstance(event_id, str) or not re.fullmatch(r"[a-f0-9]{12}", event_id):
        raise ValueError("请提供有效的 event_id")
    alert = (await call_monitor_tool("get_alert_detail", {"event_id": event_id}))["alert"]
    if not alert:
        raise ValueError("告警不存在")
    return alert


async def detection_details(arguments):
    event = await read_event(arguments)
    seconds, threshold = event.get("duration_seconds"), event.get("threshold_seconds")
    return {"event_id": event["id"], "candidate_type": event["kind"],
            "workstation_id": event.get("workstation_id"), "duration_seconds": seconds,
            "threshold_seconds": threshold,
            "meets_duration": seconds >= threshold if seconds is not None and threshold is not None else None,
            "source_at_event": event.get("source_at_event")}


async def alert_details(arguments):
    event = await read_event(arguments)
    return {"event_id": event["id"], "camera_id": event["camera_id"], "kind": event["kind"],
            "message": event["message"], "workflow": event["workflow"], "analysis": event["analysis"]}


async def playback_and_feedback(arguments):
    event = await read_event(arguments)
    receipt = await call_monitor_tool("save_feedback", {"event_id": event["id"]})
    return {"event_id": event["id"], "snapshot": event["snapshot"], "video": event["video"],
            "video_status": event["video_status"], "workflow": event["workflow"], "review": event["review"],
            "receipt": receipt}


async def training_candidates(arguments):
    if arguments.get("event_id") is not None:
        event = await read_event(arguments)
        decision = (event.get("review") or {}).get("decision")
        eligible = (event["workflow"] in ("review_queued", "reviewed")
                    and decision in ("confirmed", "dismissed")
                    and bool(event["snapshot"] or event["video"]))
        candidate = {
            "event_id": event["id"], "camera_id": event["camera_id"], "candidate_type": event["kind"],
            "review_decision": decision, "snapshot": event["snapshot"], "video": event["video"],
            "needs_annotation": True,
        }
        request = await call_monitor_tool("create_retraining_request", {"event_id": event["id"]})
        return {"candidates": [candidate] if eligible else [], **request}
    camera_id, limit = arguments.get("camera_id"), arguments.get("limit", 50)
    if (camera_id is not None and (not isinstance(camera_id, str) or len(camera_id) > 128)
            or type(limit) is not int or not 1 <= limit <= 200):
        raise ValueError("请提供有效的 camera_id 或 1 至 200 之间的 limit")
    return await call_monitor_tool("list_training_candidates", {"camera_id": camera_id, "limit": limit})


def build_a2a_role(executor, path, name, skill, description):
    card = AgentCard(
        name=name, description=description, url=child_agent_url(path) + "/",
        version="0.1.0", protocol_version="0.3.0", capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["application/json"], default_output_modes=["application/json"],
        skills=[AgentSkill(id=skill, name=name, description=description, tags=[skill])],
    )
    handler = DefaultRequestHandler(executor, InMemoryTaskStore())
    return A2AStarletteApplication(card, handler).build()


def build_device_app():
    video = build_a2a_role(DeviceExecutor(), "", "视频流 Agent", "diagnose_camera",
                           "查询摄像头当前检测源状态并返回结构化诊断。")
    roles = (
        ("detection", "检测 Agent", "inspect_detection", "查询事件检测结果与触发阈值。", detection_details),
        ("alerts", "告警 Agent", "inspect_alert", "查询告警状态和分析结果。", alert_details),
        ("feedback", "回放与复核回流 Agent", "get_feedback", "查询录像、截图和人工复核结果。", playback_and_feedback),
        ("training", "训练样本 Agent", "prepare_retraining", "生成待标注的重训候选清单。", training_candidates),
    )
    routes = [Mount(f"/{path}", app=build_a2a_role(EventExecutor(skill, fn), path, name, skill, desc))
              for path, name, skill, desc, fn in roles]
    return Starlette(routes=[*routes, *video.routes])


async def request_child(path, skill, arguments):
    async with asyncio.timeout(10):
        async with httpx.AsyncClient(timeout=6, trust_env=False) as http:
            card = await A2ACardResolver(http, child_agent_url(path)).get_agent_card()
            client = ClientFactory(ClientConfig(streaming=False, httpx_client=http)).create(card)
            message = Message(
                role=Role.user, message_id=uuid4().hex,
                parts=[Part(root=DataPart(data={"skill": skill, **arguments}))],
            )
            async for event in client.send_message(message):
                if isinstance(event, tuple):
                    task, _ = event
                    if task.status.state == TaskState.completed:
                        for artifact in task.artifacts or []:
                            for part in artifact.parts:
                                if isinstance(part.root, DataPart):
                                    return {**part.root.data, "task_id": task.id}
    return None


async def diagnose_device(camera_id):
    return await request_child("", "diagnose_camera", {"camera_id": camera_id})
