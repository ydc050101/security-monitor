"""ReID 匿名轨迹的只读接口；不公开特征向量。"""
import asyncio
import re
import time
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response


def build_reid_api(service, camera_names):
    router = APIRouter(prefix='/api/reid')

    def number(identity_id):
        if not re.fullmatch(r'P-\d{6,12}', identity_id):
            raise HTTPException(404, '轨迹不存在')
        return int(identity_id[2:])

    @router.get('/status')
    async def status():
        return {**service.status(), 'cameras': camera_names}

    @router.get('/identities')
    async def identities(camera_id: str | None = None, limit: int = Query(50, ge=1, le=100)):
        rows = await asyncio.to_thread(service.gallery.list, limit, camera_id)
        return {'identities': rows, 'observed_at': time.time(), 'cameras': camera_names}

    @router.get('/identities/{identity_id}')
    async def identity(identity_id: str):
        rows = await asyncio.to_thread(service.gallery.list, 1, None, number(identity_id))
        if not rows:
            raise HTTPException(404, '轨迹不存在')
        return {'identity': rows[0], 'cameras': camera_names}

    @router.get('/identities/{identity_id}/thumbnail')
    async def thumbnail(identity_id: str):
        data = await asyncio.to_thread(service.gallery.thumbnail, number(identity_id))
        if not data:
            raise HTTPException(404, '暂无外观截图')
        return Response(data, media_type='image/jpeg', headers={'Cache-Control': 'no-store'})

    return router
