"""Lumi 的《记忆星云》：书卷页（默认）、星空页与书稿接口。

- 书卷：     GET /memory-nebula            （static/nebula.html，复用《河》的书页脚本）
- 星空：     GET /memory-nebula/sky        （memory-sky 构建产物，在 memory_nebula/static/）
- 星图数据： GET /api/memory-nebula/sky.json  由书稿实时换算，不另存一份
- 书稿接口： /api/memory-nebula/*           与《河》同一套实现，数据各自独立
重新构建星空前端：见 memory-sky/README.md「装进小家」。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from config import BASE_DIR
from narrative import sky
from narrative.routes import build_router
from narrative.works import NEBULA

router = APIRouter()
STATIC = Path(__file__).with_name("static")
BOOK_PAGE = BASE_DIR / "static" / "nebula.html"
NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}


async def _sync_digest():
    from chatroom import digest_chatroom

    return await digest_chatroom(force_nebula=True)


book_router = build_router(NEBULA, sync_digest=_sync_digest)


@router.get("/memory-nebula")
async def memory_nebula_book():
    return FileResponse(BOOK_PAGE, headers=NO_CACHE)


@router.get("/memory-nebula/sky")
async def memory_nebula_sky_page():
    index = STATIC / "sky.html"
    if not index.is_file():
        return PlainTextResponse("记忆星云的星空页还没有构建（memory_nebula/static 为空）。", status_code=503, headers=NO_CACHE)
    return FileResponse(index, headers=NO_CACHE)


@router.get("/api/memory-nebula/sky.json")
async def memory_nebula_sky():
    from fastapi.responses import JSONResponse

    return JSONResponse(await sky.sky_data(NEBULA), headers=NO_CACHE)


class _Assets(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if Path(path).suffix in {".js", ".css"}:
            response.headers["Cache-Control"] = "no-cache"
        return response


def install(app):
    app.include_router(router)
    app.include_router(book_router)
    app.mount("/memory-nebula-assets", _Assets(directory=str(STATIC), check_dir=False), name="memory-nebula-assets")
