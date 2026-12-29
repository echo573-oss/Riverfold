import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

# 必须在业务模块导入前把运行数据指向隔离临时目录。
_ROOT = Path(tempfile.mkdtemp(prefix="aionshome-search-msg-")).resolve()
os.environ.setdefault("AIONSHOME_DATA_DIR", str(_ROOT))
_SAFE_ROOT = Path(os.environ["AIONSHOME_DATA_DIR"]).resolve()
assert _SAFE_ROOT.is_relative_to(Path(tempfile.gettempdir()).resolve())

import config
import database
from routes import search

assert Path(config.DATA_DIR).resolve() == _SAFE_ROOT
assert Path(config.DB_PATH).resolve().is_relative_to(_SAFE_ROOT)
assert Path(database.DB_PATH).resolve().is_relative_to(_SAFE_ROOT)


class SearchMessagesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db_path = _ROOT / f"{self._testMethodName}.db"
        self.db_patch = patch.object(database, "DB_PATH", self.db_path)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.assertTrue(Path(database.DB_PATH).resolve().is_relative_to(_ROOT))
        await database.init_db()

        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations(id, title, model, include_group_messages, created_at, updated_at) "
                "VALUES ('conv_lan', '和岚的日常', 'gemini-3-flash', 1, 100, 100)"
            )
            await db.execute(
                "INSERT INTO messages(id, conv_id, role, content, attachments, created_at) "
                "VALUES ('m_lan', 'conv_lan', 'assistant', '一起吃草莓蛋糕', '[]', 100)"
            )
            await db.execute(
                "INSERT INTO chatroom_rooms(id, title, type, created_at, updated_at) "
                "VALUES ('room_lumi', 'Lumi 私聊', 'connor_1v1', 200, 200)"
            )
            await db.execute(
                "INSERT INTO chatroom_rooms(id, title, type, created_at, updated_at) "
                "VALUES ('room_group', '小家群聊', 'group', 300, 300)"
            )
            await db.execute(
                "INSERT INTO chatroom_messages(id, room_id, sender, content, attachments, created_at) "
                "VALUES ('m_lumi', 'room_lumi', 'connor', 'Lumi 买了草莓蛋糕', '[]', 200)"
            )
            await db.execute(
                "INSERT INTO chatroom_messages(id, room_id, sender, content, attachments, created_at) "
                "VALUES ('m_group', 'room_group', 'user', '群里分享草莓蛋糕', '[]', 300)"
            )
            await db.commit()

        self.names_patch = patch.object(
            search,
            "get_chatroom_names",
            return_value=("用户", "岚", "Lumi"),
        )
        self.names_patch.start()
        self.addCleanup(self.names_patch.stop)

    async def test_filter_by_source_and_reject_invalid(self):
        res_default = await search.search_messages(q="草莓蛋糕", limit=60, source=None)
        self.assertEqual(res_default["source"], "all")
        self.assertEqual(
            {item["source"] for item in res_default["items"]},
            {"aion_private", "connor_private", "group"},
        )

        res_all = await search.search_messages(q="草莓蛋糕", limit=60, source="all")
        self.assertEqual(res_all["source"], "all")
        self.assertEqual(len(res_all["items"]), 3)

        res_lan = await search.search_messages(q="草莓蛋糕", limit=60, source="aion_private")
        self.assertEqual(res_lan["source"], "aion_private")
        self.assertEqual([item["id"] for item in res_lan["items"]], ["m_lan"])
        self.assertEqual([item["source"] for item in res_lan["items"]], ["aion_private"])

        res_lumi = await search.search_messages(q="草莓蛋糕", limit=60, source="connor_private")
        self.assertEqual(res_lumi["source"], "connor_private")
        self.assertEqual([item["id"] for item in res_lumi["items"]], ["m_lumi"])
        self.assertEqual([item["source"] for item in res_lumi["items"]], ["connor_private"])

        res_group = await search.search_messages(q="草莓蛋糕", limit=60, source="group")
        self.assertEqual(res_group["source"], "group")
        self.assertEqual([item["id"] for item in res_group["items"]], ["m_group"])
        self.assertEqual([item["source"] for item in res_group["items"]], ["group"])

        with self.assertRaises(HTTPException) as ctx:
            await search.search_messages(q="草莓蛋糕", limit=60, source="bad")
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_limit_does_not_drop_filtered_source(self):
        res_lan = await search.search_messages(q="草莓蛋糕", limit=1, source="aion_private")
        self.assertEqual([item["id"] for item in res_lan["items"]], ["m_lan"])

        res_lumi = await search.search_messages(q="草莓蛋糕", limit=1, source="connor_private")
        self.assertEqual([item["id"] for item in res_lumi["items"]], ["m_lumi"])

    async def test_target_id_and_direct_source_filters(self):
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO conversations(id, title, model, include_group_messages, created_at, updated_at) "
                "VALUES ('conv_lan_2', '另一个私聊', 'gemini-3-flash', 1, 150, 150)"
            )
            await db.execute(
                "INSERT INTO messages(id, conv_id, role, content, attachments, created_at) "
                "VALUES ('m_lan_2', 'conv_lan_2', 'user', '草莓蛋糕很好吃', '[]', 150)"
            )
            await db.execute(
                "INSERT INTO chatroom_rooms(id, title, type, created_at, updated_at) "
                "VALUES ('room_group_2', '第二个群聊', 'group', 350, 350)"
            )
            await db.execute(
                "INSERT INTO chatroom_messages(id, room_id, sender, content, attachments, created_at) "
                "VALUES ('m_group_2', 'room_group_2', 'aion', '二号群里的草莓蛋糕', '[]', 350)"
            )
            await db.execute(
                "INSERT INTO chatroom_rooms(id, title, type, created_at, updated_at) "
                "VALUES ('room_res', '小满单聊', 'connor_1v1', 250, 250)"
            )
            await db.execute("DELETE FROM chatroom_members WHERE room_id='room_res'")
            await db.execute(
                "INSERT INTO chatroom_members(room_id, member_id, position, joined_seq, left_seq, created_at, updated_at) "
                "VALUES ('room_res', 'user', 0, 0, NULL, 250, 250), ('room_res', 'xiaoman', 1, 0, NULL, 250, 250)"
            )
            await db.execute(
                "INSERT INTO chatroom_messages(id, room_id, sender, content, attachments, created_at) "
                "VALUES ('m_res', 'room_res', 'xiaoman', '小满也带了草莓蛋糕', '[]', 250)"
            )
            await db.commit()

        res_scoped_lan = await search.search_messages(
            q="草莓蛋糕", limit=60, source="aion_private", target_id="conv_lan_2"
        )
        self.assertEqual([item["id"] for item in res_scoped_lan["items"]], ["m_lan_2"])

        res_scoped_group = await search.search_messages(
            q="草莓蛋糕", limit=60, source="group", target_id="room_group"
        )
        self.assertEqual([item["id"] for item in res_scoped_group["items"]], ["m_group"])

        res_direct = await search.search_messages(q="草莓蛋糕", limit=60, source="direct")
        self.assertEqual([item["id"] for item in res_direct["items"]], ["m_res", "m_lumi"])

        res_direct_scoped = await search.search_messages(
            q="草莓蛋糕", limit=60, source="direct", target_id="room_res"
        )
        self.assertEqual([item["id"] for item in res_direct_scoped["items"]], ["m_res"])

        with self.assertRaises(HTTPException) as ctx:
            await search.search_messages(q="草莓蛋糕", limit=60, source="all", target_id="conv_lan")
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_anonymous_group_room_masks_sender_in_search(self):
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO chatroom_messages(id, room_id, sender, content, attachments, created_at, seq) "
                "VALUES ('m_anon', 'room_group', 'aion', '匿名讨论草莓蛋糕', '[]', 400, 12)"
            )
            await db.commit()

        anon_opt = {
            "anonymous": {
                "active": True,
                "started_seq": 10,
                "aliases": {"aion": "雾灯", "connor": "青苔"},
            },
        }
        with patch.object(search.group_room_options, "get_room_options", return_value=anon_opt):
            res = await search.search_messages(q="匿名讨论草莓蛋糕", limit=20, source="group", target_id="room_group")
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["speaker_key"], "anon:雾灯")
        self.assertEqual(res["items"][0]["speaker_name"], "雾灯")


if __name__ == "__main__":
    unittest.main()
