"""从共享事件库读取可断线续传的 Agent 执行流。"""

import asyncio
import json
import sqlite3
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse


def build_agent_feed(get_store, evidence_dir=None):
    router = APIRouter(prefix="/api/agent")

    @router.get("/flow")
    async def flow(after: int | None = Query(default=None, ge=0),
                   event_id: str | None = None, limit: int = Query(default=100, ge=1, le=200)):
        store = get_store()
        entries = await asyncio.to_thread(store.flow, after, limit, event_id) if store else []
        return {"enabled": store is not None, "entries": entries}

    @router.get("/flow/stream")
    async def stream(request: Request, last_event_id: str = Header(default=""),
                     after: int | None = Query(default=None, ge=0)):
        store = get_store()
        cursor = after
        if last_event_id:
            try:
                cursor = max(0, int(last_event_id))
            except ValueError:
                raise HTTPException(400, "无效的事件游标")

        async def messages():
            nonlocal cursor
            yield "event: ready\ndata: " + json.dumps({"enabled": store is not None}) + "\n\n"
            if store is None:
                return
            heartbeat = 0
            while not await request.is_disconnected():
                entries = await asyncio.to_thread(store.flow, cursor, 100)
                for entry in entries:
                    cursor = entry["seq"]
                    yield f"id: {cursor}\nevent: decision\ndata: {json.dumps(entry, ensure_ascii=False)}\n\n"
                heartbeat += 1
                if heartbeat >= 15:
                    yield ": heartbeat\n\n"
                    heartbeat = 0
                if len(entries) < 100:
                    await asyncio.sleep(1)

        return StreamingResponse(messages(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @router.get("/retraining-requests")
    async def requests(limit: int = Query(default=50, ge=1, le=200)):
        store = get_store()
        return {"requests": await asyncio.to_thread(store.list_retraining_requests, limit, evidence_dir) if store else []}

    @router.get("/events/{event_id}")
    async def event(event_id: str):
        store = get_store()
        record = await asyncio.to_thread(store.get, event_id) if store else None
        if not record:
            raise HTTPException(404, "告警不存在")
        if record.get("review"):
            record["review"] = {"decision": record["review"]["decision"]}
        return {"alert": record}

    @router.get('/review-queue')
    async def review_queue(limit:int=Query(default=30,ge=1,le=100),
                           cursor:str|None=Query(default=None,max_length=256),
                           kind:Literal['leave','sleep']|None=None,
                           search:str=Query(default='',max_length=100),
                           media:Literal['all','available','missing']='all'):
        store=get_store()
        if store is None:raise HTTPException(503,'事件库未启用')
        try:page=await asyncio.to_thread(store.review_page,limit,cursor,kind,search.strip(),media,evidence_dir)
        except ValueError as exc:raise HTTPException(400,str(exc))
        except sqlite3.Error:raise HTTPException(503,'待复核列表暂不可读取')
        for record in page['alerts']:
            if record.get('review'):record['review']={'decision':record['review']['decision']}
        return page

    return router
