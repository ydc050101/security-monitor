"""从检测事件收集证据，等待值班员复核并恢复执行。"""

import asyncio
import logging
from typing import TypedDict

import httpx
from a2a.client.errors import A2AClientError
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .interfaces import collect_evidence, diagnose_device, request_child, call_monitor_tool
from .llm import assess_event
from .vision import perceive, status as vision_status
from .actions import execute_plan

log = logging.getLogger(__name__)


class State(TypedDict, total=False):
    event_id: str
    event: dict
    camera: dict | None
    device: dict | None
    detection: dict | None
    analysis: dict
    review: dict
    handoffs: dict
    vision: dict
    tool_results: list


async def collect(state: State):
    event, camera = await collect_evidence(state["event_id"])
    return {"event": event, "camera": camera}


async def inspect_detection(state: State):
    try:
        details = await request_child("detection", "inspect_detection", {"event_id": state["event_id"]})
    except (A2AClientError, httpx.HTTPError, TimeoutError, ValueError):
        details = None
    return {"detection": details}


def needs_device_check(state: State):
    event = state["event"]
    camera = (state.get("camera") or {}).get("camera") or {}
    source = event.get("source_at_event") or {}
    if (not event["snapshot"] or event["video_status"] != "ready"
            or source.get("state") != "online" or source.get("mode") != "rtsp"
            or camera.get("detection_state") != "online" or not camera.get("detection_ready")):
        return "device"
    return "perceive"


async def inspect_visual(state: State):
    if not vision_status()['configured']:
        return {"vision": {"status": "not_configured", "observations": [], "sample_count": 0}}
    try:
        evidence = await call_monitor_tool('get_event_frames', {'event_id': state['event_id']})
        return {"vision": await perceive(evidence)}
    except Exception:
        return {"vision": {"status": "unavailable", "observations": [], "sample_count": 0,
                           "error": "evidence_unavailable"}}


async def device(state: State):
    try:
        finding = await diagnose_device(state["event"]["camera_id"])
    except (A2AClientError, httpx.HTTPError, TimeoutError, ValueError):
        log.warning("设备 Agent 暂不可用，事件 %s 将进入人工复核", state["event_id"])
        finding = None
    return {"device": finding or {"finding": "unavailable", "scope": "current"}}


async def analyze(state: State):
    event = state["event"]
    camera = (state.get("camera") or {}).get("camera") or {}
    source = event.get("source_at_event") or {}
    issues = []
    if not event["snapshot"]:
        issues.append("无告警截图")
    if event["video_status"] != "ready":
        issues.append("暂缺可用告警录像")
    if source.get("state") != "online":
        issues.append("告警时检测源在线状态未确认")
    if source.get("mode") == "snapshot":
        issues.append("告警时使用抓拍，画面非连续")
    if event.get("duration_seconds") is None:
        issues.append("缺少检测持续时间")
    detection = state.get("detection") or {}
    threshold = detection.get("threshold_seconds", event.get("threshold_seconds"))
    if threshold is not None and event.get("duration_seconds") is not None:
        if event["duration_seconds"] < threshold:
            issues.append("记录的持续时间低于触发阈值")
    if not camera:
        issues.append("当前摄像头状态不可用")
    visual = state.get('vision') or {'status': 'not_configured', 'observations': []}
    if visual['status'] != 'success':
        issues.append('视觉模型未完整读取事件画面')
    kind = "离岗" if event["kind"] == "leave" else "睡岗"
    duration = event.get("duration_seconds")
    workstation = event.get("workstation_id")
    summary = f"检测规则产生{kind}候选"
    if workstation is not None:
        summary += f"，岗位 {workstation}"
    if duration is not None:
        summary += f"，累计 {duration:g} 秒"
    summary += "。"
    llm = await assess_event({
        "kind": kind, "workstation_id": workstation, "duration_seconds": duration,
        "threshold_seconds": threshold, "snapshot_available": bool(event["snapshot"]),
        "video_status": event["video_status"], "event_source": source,
        "device_finding": (state.get("device") or {}).get("finding"),
        "missing_evidence": issues,
        "visual_evidence": visual, "tool_results": state.get('tool_results', []),
        "yolo_evidence": event.get('perception_at_event'),
    })
    return {"analysis": {
        "summary": summary, "missing_evidence": issues,
        "detection": state.get("detection"),
        "advice": llm.get("advice") or "请结合告警截图、录像和实际岗位安排复核。",
        "advice_source": "model" if llm["status"] == "success" else "rules",
        "llm": llm,
        "device": state.get("device"),
        "vision": visual, "tool_results": state.get('tool_results', []),
        "decision": {"status": "waiting_review", "actions": llm.get('actions', []),
                     "policy": "最多三个不同工具；参数绑定当前事件；所有结论等待人工复核"},
    }}


def wait_for_review(state: State):
    decision = interrupt({"event_id": state["event_id"], "analysis": state["analysis"]})
    return {"review": decision}


async def handoff(state, path, skill, store=None, phase="initial"):
    async def emit(stage, status, message, suffix):
        if store:
            await asyncio.to_thread(store.append_flow, state["event_id"], stage, status,
                                    message, f"{phase}:{path}:{suffix}")
    await emit("communication", "running", f"A2A：委托 {path} Agent（{skill}）", "start")
    try:
        result = await request_child(path, skill, {"event_id": state["event_id"]})
    except Exception:
        log.warning("子 Agent %s 暂不可用，事件 %s", path, state["event_id"])
        result = None
    stage = {"alerts": "alarm", "feedback": "feedback", "training": "retraining"}[path]
    if not result:
        await emit(stage, "unavailable", f"{path} Agent 未返回可用结果，保留事件供复核", "done")
        return {"status": "unavailable"}
    if path == "alerts":
        text, status = "告警 Agent 已核对已记录的候选告警", "completed"
    elif path == "feedback":
        stored = (result.get("receipt") or {}).get("stored")
        text = "【Agent回流】证据引用与复核状态已保存" if stored else "回流未确认保存"
        status = "completed" if stored else "unavailable"
    elif result.get("eligible") and result.get("request_id"):
        text, status = f"重训请求 {result['request_id']} 已保存，待标注和独立验证", "pending"
    else:
        text, status = "未生成重训请求：" + result.get("reason", "当前事件不满足样本条件"), "skipped"
    await emit(stage, status, text, "done")
    return result


async def close_event(state: State, store=None):
    results = {}
    for path, skill in (("alerts", "inspect_alert"), ("feedback", "get_feedback"),
                        ("training", "prepare_retraining")):
        results[path] = await handoff(state, path, skill, store, "review")
    return {"handoffs": results}


def build_graph(checkpointer, store=None):
    async def emit(state, stage, status, message, key):
        if store:
            await asyncio.to_thread(store.append_flow, state["event_id"], stage, status, message, key)

    async def collect_node(state):
        await emit(state, "perception", "running", "MCP：读取事件证据及摄像头状态", "collect:start")
        result = await collect(state)
        await emit(state, "perception", "completed", "MCP：事件证据与设备状态读取完成", "collect:done")
        return result

    async def detection_node(state):
        await emit(state, "communication", "running", "A2A：委托检测 Agent 核对持续时间与触发阈值", "detection:start")
        result = await inspect_detection(state)
        await emit(state, "analysis", "completed" if result["detection"] else "unavailable",
                   "检测 Agent 已返回阈值核对结果" if result["detection"] else "检测 Agent 不可用，继续规则分析与人工复核", "detection:done")
        return result

    async def device_node(state):
        await emit(state, "communication", "running", "A2A：委托视频流 Agent 诊断当前检测源", "device:start")
        result = await device(state)
        await emit(state, "perception", "completed" if result["device"]["finding"] != "unavailable" else "unavailable",
                   f"视频流诊断：{result['device']['finding']}（当前状态）", "device:done")
        return result

    async def analyze_node(state):
        await emit(state, "analysis", "running", "研判：核对检测规则与证据，调用已配置的 LLM", "analysis:start")
        result = await analyze(state)
        analysis = result["analysis"]
        message = analysis["summary"] + ("证据缺项：" + "、".join(analysis["missing_evidence"]) if analysis["missing_evidence"] else "证据已收集，等待人工确认。")
        await emit(state, "analysis", "completed", message, "analysis:done")
        llm = analysis["llm"]
        await emit(state, "analysis", "completed" if llm["status"] == "success" else "skipped",
                   "LLM：" + (llm["summary"] if llm["status"] == "success" else "未返回模型结论，使用规则复核提示"), "llm:done")
        return result

    async def perceive_node(state):
        await emit(state, 'perception', 'running', '视觉感知：通过 MCP 读取真实截图与录像关键帧', 'vision:start')
        result = await inspect_visual(state)
        visual = result['vision']
        successful = visual.get('successful_samples', 0)
        message = (f"视觉模型已读取 {successful}/{visual.get('sample_count', 0)} 张事件画面"
                   if successful else '历史事件影像已过期或缺失，不能进行历史画面分析' if visual.get('reason') in ('evidence_expired','event_media_missing','no_event_frames') else '视觉画面未取得可用分析，保留规则和人工复核')
        await emit(state, 'perception', 'completed' if successful else 'skipped'
                   if visual['status'] == 'not_configured' else 'unavailable', message, 'vision:done')
        return result

    async def tools_node(state):
        llm = state['analysis']['llm']
        actions = llm.get('actions', []) if llm['status'] == 'success' else []
        async def tool_emit(stage, status, message, key):
            await emit(state, stage, status, message, key)
        results = await execute_plan(state['event'], actions, tool_emit)
        if not results:
            return {}
        await emit(state, 'analysis', 'running', '决策复查：结合工具实际返回结果生成最终建议', 'tools:reassess')
        final = await analyze({**state, 'tool_results': results})
        # One plan only. Even if the model asks again, do not execute more tools.
        final['analysis']['decision']['executed_actions'] = results
        final['analysis']['decision']['actions'] = []
        final['analysis']['initial_llm'] = llm
        await emit(state, 'analysis', 'completed', '工具执行已结束，保留最终建议并等待人工复核', 'tools:done')
        return {**final, 'tool_results': results}

    async def notify_node(state):
        await handoff(state, "alerts", "inspect_alert", store)
        return {}

    async def feedback_node(state):
        await handoff(state, "feedback", "get_feedback", store)
        await emit(state, "analysis", "waiting", "等待人工复核；提交结论后继续回流与重训筛选", "review:waiting")
        return {}

    async def close_node(state):
        return await close_event(state, store)

    graph = StateGraph(State)
    graph.add_node("collect", collect_node)
    graph.add_node("inspect_detection", detection_node)
    graph.add_node("device", device_node)
    graph.add_node("analyze", analyze_node)
    graph.add_node("perceive", perceive_node)
    graph.add_node("tools", tools_node)
    graph.add_node("notify", notify_node)
    graph.add_node("feedback", feedback_node)
    graph.add_node("wait_for_review", wait_for_review)
    graph.add_node("close_event", close_node)
    graph.add_edge(START, "collect")
    graph.add_edge("collect", "inspect_detection")
    graph.add_conditional_edges("inspect_detection", needs_device_check)
    graph.add_edge("device", "perceive")
    graph.add_edge("perceive", "analyze")
    graph.add_edge("analyze", "tools")
    graph.add_edge("tools", "notify")
    graph.add_edge("notify", "feedback")
    graph.add_edge("feedback", "wait_for_review")
    graph.add_edge("wait_for_review", "close_event")
    graph.add_edge("close_event", END)
    return graph.compile(checkpointer=checkpointer)


async def process_job(store, graph, event_id, workflow):
    config = {"configurable": {"thread_id": event_id}}
    checkpoint = await graph.aget_state(config)
    if workflow == "queued":
        if not checkpoint.interrupts:
            initial = None if checkpoint.next else {"event_id": event_id}
            await graph.ainvoke(initial, config)
            checkpoint = await graph.aget_state(config)
        if not checkpoint.interrupts:
            raise RuntimeError("Missing review interrupt")
        await asyncio.to_thread(store.publish_analysis, event_id, checkpoint.values["analysis"])
    else:
        event = await asyncio.to_thread(store.get, event_id)
        if checkpoint.interrupts:
            await graph.ainvoke(Command(resume=event["review"]), config)
        elif checkpoint.next:
            await graph.ainvoke(None, config)
        checkpoint = await graph.aget_state(config)
        if checkpoint.next or checkpoint.values.get("review") != event["review"]:
            raise RuntimeError("Review checkpoint did not complete")
        await asyncio.to_thread(store.publish_review, event_id, checkpoint.values.get("handoffs", {}))


async def worker(store, graph, evidence_dir=None):
    while True:
        try:
            job = await asyncio.to_thread(store.next_job, evidence_dir)
            if not job:
                await asyncio.sleep(1)
                continue
            event_id, workflow = job['id'], job['workflow']
            try:
                await process_job(store, graph, event_id, workflow)
            except Exception:
                log.exception("事件处理失败 %s (%s)", event_id, workflow)
                await asyncio.to_thread(store.append_flow, event_id, "analysis", "unavailable",
                                        "流程执行失败，已安排重试；详细原因见 Agent 服务日志")
                await asyncio.to_thread(store.retry, event_id, workflow)
        except Exception:
            log.exception("读取或更新事件队列失败")
            await asyncio.sleep(5)
