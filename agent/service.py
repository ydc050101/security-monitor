"""MCP server and LangGraph worker, running separately from the monitor."""

import asyncio
import fcntl
import logging
import os
from pathlib import Path
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from backend.event_store import EventStore, event_db_path
from backend.maintenance import maintenance_lock

from .interfaces import build_mcp
from .workflow import build_graph, worker
from .llm import status as llm_status
from .llm import self_test as llm_self_test
from .vision import status as vision_status

log = logging.getLogger(__name__)

store = EventStore(event_db_path())
mcp = build_mcp(store)
mcp_app = mcp.streamable_http_app()


@asynccontextmanager
async def _worker_lifespan(app):
    await asyncio.to_thread(store.initialize)
    with store.path.with_suffix(".worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("此事件库已有 Agent worker") from exc
        checkpoint_path = store.path.with_suffix(".graph.sqlite3")
        async with (mcp.session_manager.run(),
                    AsyncSqliteSaver.from_conn_string(str(checkpoint_path)) as saver):
            evidence_dir = Path(__file__).resolve().parents[1] / 'data' / 'alerts'
            running = asyncio.create_task(worker(store, build_graph(saver, store), evidence_dir))
            app.state.worker = running
            probe = None
            if os.environ.get("MONITOR_LLM_SELF_TEST") == "1" and llm_status()["configured"]:
                async def check_model():
                    result = await llm_self_test()
                    log.info("LLM 启动自检完成：%s（不创建告警）", result["status"])
                probe = asyncio.create_task(check_model())
            try:
                yield
            finally:
                running.cancel()
                with suppress(asyncio.CancelledError):
                    await running
                if probe:
                    probe.cancel()
                    with suppress(asyncio.CancelledError):
                        await probe


@asynccontextmanager
async def lifespan(app):
    with maintenance_lock(Path(__file__).resolve().parents[1]):
        async with _worker_lifespan(app):
            yield


app = FastAPI(title="Security Monitor Agent", lifespan=lifespan)


@app.get("/health")
async def health():
    return {"worker": "running" if not app.state.worker.done() else "stopped", "llm": llm_status(),
            "vision": vision_status()}


app.mount("/", mcp_app)
