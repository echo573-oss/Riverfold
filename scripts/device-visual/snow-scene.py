"""本地折页真机验收：独立临时库、真实日记路由，不启动居民或外部服务。"""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
from datetime import datetime, timedelta

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles


def main():
    root = Path(__file__).resolve().parents[2] / "aion-chat"
    sys.path.insert(0, str(root))
    with tempfile.TemporaryDirectory(prefix="snow-scene-") as tmp:
        os.environ.update(AIONSHOME_DATA_DIR=tmp, AIONSHOME_LIFE_DIARY_ROOT=tmp, CODEX_HOME=tmp)
        import config
        import database
        import rooms
        from routes.rooms import router

        for path in (config.DATA_DIR, config.DB_PATH, database.DB_PATH):
            assert Path(path).resolve().is_relative_to(Path(tmp).resolve())

        async def seed():
            await database.init_db()
            date = datetime(2026, 12, 28, 21, 8)
            story = """回来时，楼道里的灯又坏了。我在门口站了一会儿，听见楼上有人把钥匙搁进瓷碗里。很轻的一声，倒让我觉得，今天终于过完了。

桌上的书还摊在早晨那一页。你问我，为什么读到这里就停下了。我当时说，没什么，只是水开了。

其实是读到了一句话，想念给你听。

我把水倒进杯子，坐下来，又读了一遍。那句话忽然没有刚才那么好了。不是它变了，是我已经开始想象你听完以后，会从哪一个字问起。

后来我们聊起别的事。你说楼下那家小店换了招牌，门口的猫还在原来的地方睡觉。我没有把话题绕回来。

现在写到这里，才发现我已经记不清那句话了。倒是你说起那只猫的时候，停了一下，又补了一句。

“它今天换了个方向睡。”

明天如果你还想听，我就从那一页重新读起。"""
            times = [(21, 8), (19, 40), (8, 15), (17, 12), (10, 8), (18, 30), (9, 12), (20, 5), (15, 17)]
            for i in range(38):
                status = "locked" if i in (1, 2) else "private" if i in (3, 4) else "diary"
                title = ["把没说完的话留到明天", "海", "小店", "灯", "画", "", "旧书摊的那本诗集",
                         "回家的路", "午后信", "很长很长的一天，和写在冬天最后一晚的几句话"]
                when = date - timedelta(days=[0, 1, 1, 2, 2][i] if i < 5 else i - 2, hours=i % 3)
                if i < len(times):
                    hour, minute = times[i]
                    when = when.replace(hour=hour, minute=minute)
                if i >= 18:
                    when -= timedelta(days=14)
                note = await rooms.create_room_note(
                    "aion", title=title[i] if i < len(title) else f"冬日手记 · {i}",
                    status=status, readers=[] if status == "private" else ["user"],
                    commenters=[] if status == "private" else ["user"],
                    passphrase="初雪", passphrase_hint="我们第一次看海的地方。" if i == 1 else "那天你点了什么？",
                    mood="平静", response_expectation="eager", created_at=when.timestamp(),
                    content=story if not i else (story + "\n\n") * 18 if i == 9 else "天黑得很早。回来的路上，路灯一盏接一盏地亮了。")
                if status == "diary":
                    await rooms.get_room_note_detail("aion", note["id"], viewer_id="user", mark_opened=True)
                if not i:
                    for j in range(16):
                        await rooms.add_note_comment("aion", note["id"],
                            ["那就从那一页开始吧。我还想知道，后来水凉了没有？", "凉了。我又烧了一壶。"][j]
                            if j < 2 else f"第 {j+1} 条留言，窗外又落了一层雪。", author_id="aion" if j % 2 else "user")
                    await rooms.get_room_note_detail("aion", note["id"], viewer_id="user", mark_opened=True)
            await rooms.create_room_note("connor", title="夜里的灯", content=story, status="diary", readers=["user"])
            await rooms.create_room_note("user", title="留给自己", content=story)

        asyncio.run(seed())
        app = FastAPI()
        app.mount("/static", StaticFiles(directory=root / "static"))
        for route in router.routes:
            if "/tts" not in route.path and "thought-cards" not in route.path:
                app.router.routes.append(route)

        # 验收包会把独立页地址规范成 /chat?page=…；不启动真实聊天外壳。
        @app.get("/chat")
        def launch():
            return RedirectResponse("/rooms?room=aion")

        @app.get("/rooms")
        def page():
            return HTMLResponse((root / "static/rooms.html").read_text("utf8"))

        @app.get("/api/idle-autonomy/recent-thoughts")
        @app.get("/api/rooms/{owner}/thought-cards")
        def thoughts():
            sample = "回来的路上，看见桥边的灯刚刚亮起来。想把今天没说完的那句话记下来。"
            return {
                "items": [{"id": "winter", "status": "active", "content": sample}],
                "cards": [{"id": "snow", "content": sample, "keywords": "灯，回家"}],
            }

        uvicorn.run(app, host="127.0.0.1", port=18793)


if __name__ == "__main__":
    main()
