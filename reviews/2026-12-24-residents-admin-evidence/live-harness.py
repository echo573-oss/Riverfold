"""隔离数据的居民管理页面核验台：只装设置、主题、居民管理、聊天室路由和一个本机假模型端点。

不启动 main.py（避开哨兵、自主、QQ 等后台任务），数据目录在系统临时目录下（RA_DATA 可改），每次启动清空重建；
假模型端点只在本机回环。用法：先运行本脚本，再 node live-walkthrough.js（需要 Playwright）。
"""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

PORT = int(os.environ.get("RA_PORT", "18931"))
DATA = Path(os.environ.get("RA_DATA") or Path(tempfile.gettempdir()) / "ra-live-data")
TREE = Path(__file__).resolve().parents[2] / "aion-chat"
if DATA.exists():
    # 只清空核验台自己建的目录；别的目录（尤其真实数据目录）一律拒绝。
    if not (DATA / ".ra-harness").is_file():
        raise SystemExit(f"拒绝清空不是核验台建的目录：{DATA}")
    shutil.rmtree(DATA)
DATA.mkdir(parents=True)
(DATA / ".ra-harness").write_text("residents admin harness", encoding="utf-8")
(DATA / "settings.json").write_text(json.dumps({"custom_model_routes": [
    {"id": "home_fake", "name": "本机假线路", "base_url": f"http://127.0.0.1:{PORT}/fake-llm/v1",
     "api_key": "sk-harness-secret-0123456789", "models": [{"key": "本机假线路·小模型", "model": "fake-small"}]},
    {"id": "down", "name": "断开的线路", "base_url": "http://127.0.0.1:9/v1",
     "api_key": "sk-harness-down-abcdef0123", "models": [{"key": "断开的线路·测试", "model": "down"}]},
]}, ensure_ascii=False), encoding="utf-8")
(DATA / "worldbook.json").write_text(json.dumps({"user_name": "小林", "ai_name": "岚"}, ensure_ascii=False), encoding="utf-8")
(DATA / "chatroom_config.json").write_text(json.dumps({"connor_name": "Lumi", "aion_model": "本机假线路·小模型",
                                                       "connor_model": "本机假线路·小模型"}, ensure_ascii=False), encoding="utf-8")
os.environ.update({
    "AIONSHOME_DATA_DIR": str(DATA),
    "AIONSHOME_LIFE_DIARY_ROOT": str(DATA / "diary"),
    "AIONSHOME_RESIDENT_ADMISSION": os.environ.get("RA_ADMISSION", "1"),
    "AIONSHOME_PORT": str(PORT),
})
sys.path.insert(0, str(TREE))
os.chdir(TREE)

import config  # noqa: E402

assert Path(config.DATA_DIR).resolve() == DATA.resolve(), config.DATA_DIR
assert Path(config.DB_PATH).resolve().is_relative_to(DATA.resolve())

import asyncio  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import FileResponse, StreamingResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

import database  # noqa: E402
assert Path(database.DB_PATH).resolve().is_relative_to(DATA.resolve())
import chatroom as chatroom_core  # noqa: E402
import resident_memory  # noqa: E402
from routes import chatroom as room_routes, resident_admin, settings, themes as theme_routes  # noqa: E402

app = FastAPI()
for router in (settings.router, resident_admin.router, theme_routes.router, room_routes.router):
    app.include_router(router)
app.mount("/static", StaticFiles(directory=str(TREE / "static")), name="static")
app.mount("/public", StaticFiles(directory=str(config.PUBLIC_DIR)), name="public")


async def _no_vector(*_a, **_k):
    return None

# 向量与群聊即时摘要不连外网。
for target in (chatroom_core, resident_memory, room_routes):
    if hasattr(target, "get_embedding"):
        target.get_embedding = _no_vector


async def _no_digest(*_a, **_k):
    return None

room_routes.instant_digest = _no_digest


@app.get("/settings")
async def settings_page():
    return FileResponse(TREE / "static" / "settings.html")


@app.get("/chatroom")
async def chatroom_page():
    return FileResponse(TREE / "static" / "chatroom.html")


@app.post("/fake-llm/v1/chat/completions")
async def fake_llm(request: Request):
    body = await request.json()
    prompt = "\n".join(str(m.get("content")) for m in body.get("messages", []))
    last = next((str(m.get("content")) for m in reversed(body.get("messages", [])) if m.get("role") == "user"), "")
    # 按各自人格原文里的标记认人（群聊说明里会列出所有在场名字，不能按名字认）。
    who = "晚晴" if "在阳台种花" in prompt else ("青禾" if "楼下的棋友" in prompt else "我")

    text = "好" if "连通测试" in last else f"（{who}）收到啦，我在。"

    async def stream():
        for piece in (text[: len(text) // 2], text[len(text) // 2:]):
            chunk = {"id": "x", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": piece}}]}
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            await asyncio.sleep(0.05)
        yield "data: [DONE]\n\n"
    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/harness/join")
async def harness_join(request: Request):
    """仅核验台：把居民放进群聊（产品里还没有入房入口，见交付说明）。"""
    body = await request.json()
    import resident_scenes as scenes
    async with database.get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        await scenes.join(db, body["room_id"], body["member"])
        await db.commit()
    return {"ok": True}


@app.on_event("startup")
async def _startup():
    await database.init_db()
    import post_sentinel
    await post_sentinel.ensure_schema()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
