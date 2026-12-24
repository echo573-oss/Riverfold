"""群聊复审真实浏览器走查用的隔离服务（手动执行，不产生模型费用）。

- 数据目录强制指向临时目录并断言；不跑 lifespan（不启动备份、摘要、QQ 等后台循环），只手动建库。
- 居民回复由本地替身逐段流式输出，按消息里的关键词模拟长回复、[PASS]、线路失败；页面、接口、
  SSE、WebSocket 与匿名掩码走的都是真实代码。
用法（仓库根目录）：
    .venv\\Scripts\\python.exe reviews\\2026-12-24-group-chat-review-evidence\\browser-server.py [端口]
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORK = Path(tempfile.mkdtemp(prefix="gcr-browser-", dir=r"D:\Temp" if Path(r"D:\Temp").is_dir() else None))
os.environ["AIONSHOME_DATA_DIR"] = str(WORK / "data")
sys.path.insert(0, str(ROOT / "aion-chat"))
os.chdir(ROOT / "aion-chat")
(WORK / "data").mkdir()
RESIDENTS = [
    {"id": "1b6f0c2e-4a1d-4c3b-9e5f-7a8b9c0d1e2f", "name": "青柚", "route": "MiniMax M4",
     "persona": "说话简短、爱户外。"},
    {"id": "2c7a1d3f-5b2e-4d4c-8f6a-8b9c0d1e2f3a", "name": "墨竹", "route": "MiniMax M4",
     "persona": "安静、爱读书。"},
    {"id": "3d8b2e4a-6c3f-4e5d-9a7b-9c0d1e2f3a4b", "name": "小满", "route": "MiniMax M4",
     "persona": "爱折纸和观察生活。"},
]
(WORK / "data" / "residents.json").write_text(json.dumps({"residents": RESIDENTS}, ensure_ascii=False),
                                               encoding="utf-8")

import config  # noqa: E402
assert Path(config.DATA_DIR).resolve().is_relative_to(WORK), config.DATA_DIR
assert not Path(config.DATA_DIR).resolve().is_relative_to(config.LIVE_DATA_DIR.resolve())
import database  # noqa: E402
assert Path(database.DB_PATH).resolve().is_relative_to(WORK)
import main  # noqa: E402
import window_toc  # noqa: E402
from routes import chatroom as cr  # noqa: E402

NAMES = {r["id"]: r["name"] for r in RESIDENTS}
LONG = "这是一段很长的回复，用来看长内容在气泡里怎么换行和滚动。" * 12


async def fake_stream(messages, model, meta=None, *args, **kwargs):
    actor = ((meta or {}).get("_room_log") or {}).get("actor") or ""
    prompt = "\n".join(str(m.get("content") or "") for m in messages)
    last = prompt[-220:]  # 最新一条主人发言（后面只跟时间标记）
    name = NAMES.get(actor, actor)
    if "失败" in last and actor == RESIDENTS[0]["id"]:
        raise RuntimeError("替身线路模拟失败")
    if "略过" in last and actor == RESIDENTS[2]["id"]:
        text = "[PASS]"
    elif "长内容" in last:
        text = LONG
    else:
        text = "（替身回复）这是我对刚才那句话的回应。"
    for i in range(0, len(text), 6):
        await asyncio.sleep(0.08)
        yield text[i:i + 6]


cr.stream_ai = fake_stream
window_toc.schedule_check = lambda *a, **k: None
cr.cam.reset_patrol_timer = lambda *a: None


async def _serve(port: int):
    await database.init_db()
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port, lifespan="off", log_level="warning"))
    print(f"READY http://127.0.0.1:{port}/chatroom  data={WORK}", flush=True)
    await server.serve()


if __name__ == "__main__":
    asyncio.run(_serve(int(sys.argv[1]) if len(sys.argv) > 1 else 18089))
