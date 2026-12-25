"""居民管理（设置页“居民”卡片）的定向保护。

- 登记写口：服务端生成稳定 ID；改名、换人格、换线路、停用与重新启用都不改 ID；同名、未知线路、
  命令行线路、空线路入住、过期版本、坏登记文件一律拒绝且原文件不变；写入原子、并发不丢改动。
- 入住闸：默认开放，显式关闭后只能登记为停用。
- 接口与诊断不带完整密钥；线路测试只走居民能用的接口线路，出错原文里的密钥被遮住。
- 头像沿用皮肤的头像槽，按居民稳定 ID 存，换皮肤包时随主题走。
- 完整生命周期（两位新居民，合成库）：新增 → 配人格与线路 → 入住 → 群聊与私聊可见 → 改名换线路
  → 停用 → 重新入住；身份、聊天记录与记忆归属始终不变，岚、Lumi 与其他居民的登记不受影响。

模型都是替身，不联网、不调用真实线路。
"""
import asyncio
import json
import os
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException

import config
import resident_admin
import resident_scenes as scenes
import residents
import themes
from routes import chatroom as room_routes
from routes import resident_admin as admin_routes
from test_resident_direct import CHE, GONE, MAN, REGISTERED
from test_resident_direct_memory import _MemoryCase

SECRET = "sk-residentadmin-secret-0123456789"
ROUTES = {
    "api-a": {"provider": "deepseek", "model": "a"},
    "api-b": {"provider": "minimax", "model": "b"},
    "relay": {"provider": "custom_openai", "model": "r", "api_key": SECRET, "base_url": "https://relay.example",
              "route_name": "中转一号"},
    "cli-x": {"provider": "codex_cli", "model": "cli"},
    "agy": {"provider": "antigravity_acp", "model": "agy"},
    "kiro": {"provider": "kiro_acp", "model": "kiro"},
    "agy-hidden": {"provider": "antigravity_cli", "model": "hidden"},
    "coding-x": {"provider": "coding_agent", "model": "dev"},
}


class _AdminCase(unittest.TestCase):
    """只有登记文件的临时数据目录；目录与配置在用例结束后还原。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for item in (
            patch.object(config, "DATA_DIR", self.root),
            patch.object(residents, "DIRECTORY", residents.DIRECTORY),
            patch.dict(config.MODELS, ROUTES, clear=True),
            patch.dict(config.SETTINGS, {"custom_model_routes": [{"id": "r1", "api_key": SECRET}]}),
            patch.dict(os.environ, {resident_admin.ADMISSION_ENV: "1"}),
            patch("chatroom.get_chatroom_names", return_value=("读者", "岚", "Lumi")),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.assertTrue(Path(config.DATA_DIR).is_relative_to(self.root))
        self.file = self.root / residents.DIRECTORY_FILE
        residents.reload_directory()

    def saved(self):
        return json.loads(self.file.read_text(encoding="utf-8"))["residents"]

    def entry(self, resident_id):
        return next(e for e in self.saved() if e["id"] == resident_id)


class RegistryWriteTests(_AdminCase):
    def test_create_assigns_a_stable_id_and_edits_never_change_it(self):
        created = resident_admin.create(name="  晚晴 ", persona="爱种花", route="api-a")
        rid = created["id"]
        self.assertEqual(str(uuid.UUID(rid)), rid)
        self.assertEqual(self.saved(), [{"id": rid, "name": "晚晴", "active": False, "persona": "爱种花", "route": "api-a"}])
        for changes in ({"name": "晚晴二号"}, {"route": "api-b"}, {"persona": "爱下棋"}, {"active": True},
                        {"active": False}):
            resident_admin.update(rid, expected=resident_admin.revision(self.entry(rid)), changes=changes)
            self.assertEqual([e["id"] for e in self.saved()], [rid])
        self.assertEqual(self.entry(rid), {"id": rid, "name": "晚晴二号", "active": False, "persona": "爱下棋",
                                           "route": "api-b"})
        # 目录随写入刷新，不用重启。
        self.assertEqual(residents.DIRECTORY.history(rid).name, "晚晴二号")
        self.assertNotIn(rid, [r.id for r in residents.DIRECTORY.active()])
        # 两位新居民各有各的 ID。
        other = resident_admin.create(name="青禾")
        self.assertNotEqual(other["id"], rid)

    def test_invalid_input_is_refused_and_the_file_is_unchanged(self):
        rid = resident_admin.create(name="晚晴", route="api-a")["id"]
        before = self.file.read_bytes()
        rev = resident_admin.revision(self.entry(rid))
        cases = [
            ("同名（忽略空白与大小写）", lambda: resident_admin.create(name=" 晚 晴 ")),
            ("与主人重名", lambda: resident_admin.create(name="读者")),
            ("与岚重名", lambda: resident_admin.create(name="岚")),
            ("空名字", lambda: resident_admin.create(name="  ")),
            ("名字太长", lambda: resident_admin.create(name="长" * (resident_admin.NAME_MAX + 1))),
            ("控制字符", lambda: resident_admin.create(name="晚\n晴")),
            ("人格太长", lambda: resident_admin.create(name="甲", persona="字" * (resident_admin.PERSONA_MAX + 1))),
            ("隐藏旧 CLI 线路", lambda: resident_admin.create(name="甲", route="agy-hidden")),
            ("未审计编码代理线路", lambda: resident_admin.create(name="甲", route="coding-x")),
            ("未登记线路", lambda: resident_admin.create(name="甲", route="没有这条")),
            ("没线路就入住", lambda: resident_admin.create(name="甲", active=True)),
            ("过期版本", lambda: resident_admin.update(rid, expected="stale", changes={"name": "乙"})),
            ("不管理原两人", lambda: resident_admin.update(residents.COMPANION, expected=rev, changes={"name": "乙"})),
            ("找不到", lambda: resident_admin.update(str(uuid.uuid4()), expected=rev, changes={"name": "乙"})),
        ]
        for label, call in cases:
            with self.subTest(label), self.assertRaises(resident_admin.AdminError):
                call()
            self.assertEqual(self.file.read_bytes(), before, label)
        # 在住的居民不能把线路清空。
        resident_admin.update(rid, expected=rev, changes={"active": True})
        before = self.file.read_bytes()
        with self.assertRaises(resident_admin.AdminError):
            resident_admin.update(rid, expected=resident_admin.revision(self.entry(rid)), changes={"route": ""})
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(list(self.root.glob(".residents.json.*")), [])

    def test_admission_override(self):
        with patch.dict(os.environ):
            os.environ.pop(resident_admin.ADMISSION_ENV, None)
            self.assertTrue(resident_admin.admission_open())
            for value in ("", "invalid", "0"):
                os.environ[resident_admin.ADMISSION_ENV] = value
                self.assertFalse(resident_admin.admission_open())
            with self.assertRaises(resident_admin.AdminError) as caught:
                resident_admin.create(name="晚晴", route="api-a", active=True)
            self.assertEqual(caught.exception.status, 409)
            self.assertFalse(self.file.exists())
            rid = resident_admin.create(name="晚晴", route="api-a")["id"]
            with self.assertRaises(resident_admin.AdminError):
                resident_admin.update(rid, expected=resident_admin.revision(self.entry(rid)), changes={"active": True})
            self.assertFalse(self.entry(rid)["active"])
            # 闸关着时照样能改名字、人格与线路，也能保持停用。
            resident_admin.update(rid, expected=resident_admin.revision(self.entry(rid)),
                                  changes={"name": "晚晴二号", "route": "api-b", "active": False})
            self.assertEqual(self.entry(rid)["name"], "晚晴二号")

    def test_a_broken_registry_is_never_overwritten(self):
        for broken in ('{"residents": [{"id": "aion", "name": "冒名"}]}', "{不是 JSON", '{"residents": [{"name": "x", "extra": 1}]}'):
            with self.subTest(broken=broken):
                self.file.write_text(broken, encoding="utf-8")
                with self.assertRaises(resident_admin.AdminError) as caught:
                    resident_admin.create(name="晚晴")
                self.assertEqual(caught.exception.status, 409)
                self.assertEqual(self.file.read_text(encoding="utf-8"), broken)

    def test_a_failed_replace_keeps_the_old_file_and_leaves_no_temp(self):
        rid = resident_admin.create(name="晚晴", route="api-a")["id"]
        before = self.file.read_bytes()
        with patch("resident_admin.os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            resident_admin.update(rid, expected=resident_admin.revision(self.entry(rid)), changes={"name": "乙"})
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(residents.DIRECTORY.history(rid).name, "晚晴")
        self.assertEqual(list(self.root.glob(".residents.json.*")), [])

    def test_existing_fields_and_other_residents_are_kept(self):
        self.file.write_text(json.dumps({"note": "手写备注", "residents": REGISTERED}, ensure_ascii=False), encoding="utf-8")
        residents.reload_directory()
        rid = resident_admin.create(name="晚晴")["id"]
        payload = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual(payload["note"], "手写备注")
        self.assertEqual(payload["residents"][:3], REGISTERED)
        resident_admin.update(MAN, expected=resident_admin.revision(REGISTERED[0]), changes={"name": "小满二号"})
        after = self.saved()
        self.assertEqual(after[1:], [*REGISTERED[1:], {"id": rid, "name": "晚晴", "active": False, "persona": "", "route": ""}])

    def test_concurrent_edits_to_different_residents_both_land(self):
        ids = [resident_admin.create(name=f"居民{n}")["id"] for n in range(6)]
        revs = {rid: resident_admin.revision(self.entry(rid)) for rid in ids}
        barrier, errors = threading.Barrier(len(ids)), []

        def rename(rid):
            barrier.wait()
            try:
                resident_admin.update(rid, expected=revs[rid], changes={"persona": f"{rid} 的人格"})
            except Exception as exc:  # pragma: no cover - 失败时由断言报告
                errors.append(exc)

        threads = [threading.Thread(target=rename, args=(rid,)) for rid in ids]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(errors, [])
        self.assertEqual({e["id"]: e["persona"] for e in self.saved()}, {rid: f"{rid} 的人格" for rid in ids})
        # 同一位居民被两处同时改：后到的那次带着旧版本号，被拒绝而不是覆盖。
        rid = ids[0]
        rev = resident_admin.revision(self.entry(rid))
        resident_admin.update(rid, expected=rev, changes={"name": "先到"})
        with self.assertRaises(resident_admin.AdminError) as caught:
            resident_admin.update(rid, expected=rev, changes={"name": "后到"})
        self.assertEqual((caught.exception.status, self.entry(rid)["name"]), (409, "先到"))


class RouteAndSecretTests(_AdminCase):
    def test_route_choices_are_isolated_companion_routes_only_and_carry_no_secrets(self):
        keys = [row["key"] for row in resident_admin.compatible_routes()]
        self.assertEqual(sorted(keys), ["agy", "api-a", "api-b", "cli-x", "kiro", "relay"])
        for ok_route in ("cli-x", "agy", "kiro"):
            self.assertEqual(resident_admin.route_status(ok_route)["ok"], True, ok_route)
        for bad_route in ("agy-hidden", "coding-x"):
            self.assertEqual(resident_admin.route_status(bad_route)["ok"], False, bad_route)
            self.assertIn("未通过隔离陪伴核验", resident_admin.route_status(bad_route)["message"])
        self.assertIn("不在模型列表", resident_admin.route_status("gone")["message"])
        rid = resident_admin.create(name="晚晴", route="relay")["id"]
        app = FastAPI()
        app.include_router(admin_routes.router)

        async def fetch():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
                return await client.get("/api/residents")

        response = asyncio.run(fetch())
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertNotIn(SECRET, response.text)
        self.assertNotIn("relay.example", response.text)
        self.assertNotIn("api_key", response.text)
        [row] = body["residents"]
        self.assertEqual((row["id"], row["route"], row["route_status"]["ok"], row["active"]), (rid, "relay", True, False))
        self.assertEqual(row["rooms"], {"group": 0, "direct": 0})
        self.assertTrue(body["admission_open"])

    def test_route_test_uses_the_checked_companion_route_and_redacts_errors(self):
        calls = []

        def stub(*chunks, error=None):
            async def stream(messages, key, meta=None, **kwargs):
                calls.append((key, kwargs.get("include_device_context"),
                              bool((meta or {}).get("_isolated_companion")),
                              bool((meta or {}).get("_ephemeral_session"))))
                if error:
                    meta["provider_error"] = error
                for chunk in chunks:
                    yield chunk
            return stream

        for ok_route in ("api-a", "cli-x", "agy", "kiro"):
            with self.subTest(ok_route=ok_route), patch("ai_providers.stream_ai", stub("好")):
                self.assertTrue(asyncio.run(resident_admin.test_route(ok_route))["ok"])
        self.assertEqual(calls, [(k, False, True, True) for k in ("api-a", "cli-x", "agy", "kiro")])
        calls.clear()
        for route in ("agy-hidden", "coding-x", "没有这条", ""):
            with self.subTest(route=route), patch("ai_providers.stream_ai", stub("好")):
                result = asyncio.run(resident_admin.test_route(route))
                self.assertFalse(result["ok"])
        self.assertEqual(calls, [], "不能用的线路一次都不调用")
        leaks = (
            stub(error=f"HTTP 401: invalid key {SECRET}"),
            stub(f"[自定义中转站错误] https://relay.example/v1?key={SECRET}&x=1"),
            stub("[DeepSeek错误] Authorization: Bearer abcdefghijklmnop"),
            stub('[DeepSeek错误] {"error": {"api_key": "quoted-secret-998877"}}'),
        )
        for stream in leaks:
            with patch("ai_providers.stream_ai", stream):
                result = asyncio.run(resident_admin.test_route("relay"))
            self.assertFalse(result["ok"])
            self.assertNotIn(SECRET, result["message"])
            self.assertNotIn("abcdefghijklmnop", result["message"])
            self.assertNotIn("quoted-secret-998877", result["message"])
            self.assertIn("****", result["message"])
        env_secret = "ds-env-only-secret-445566"
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": env_secret}), \
                patch("ai_providers.stream_ai", stub(error=f"rejected token {env_secret}")):
            result = asyncio.run(resident_admin.test_route("api-a"))
        self.assertFalse(result["ok"])
        self.assertNotIn(env_secret, result["message"])
        self.assertIn("****", result["message"])

        async def broken(*_a, **_k):
            raise httpx.ConnectError(f"failed for {SECRET}")
            yield  # pragma: no cover

        with patch("ai_providers.stream_ai", broken):
            result = asyncio.run(resident_admin.test_route("relay"))
        self.assertFalse(result["ok"])
        self.assertNotIn(SECRET, result["message"])

        async def silent(*_a, **_k):
            await asyncio.sleep(3600)
            yield "迟到"  # pragma: no cover

        with patch("ai_providers.stream_ai", silent), patch.object(resident_admin, "_TEST_TIMEOUT", -4.9):
            result = asyncio.run(resident_admin.test_route("api-a"))
        self.assertEqual(result["ok"], False)
        self.assertIn("没有回应", result["message"])


class ResidentAvatarTests(_AdminCase):
    def test_avatar_uses_the_skin_slot_keyed_by_the_stable_id(self):
        rid = resident_admin.create(name="晚晴")["id"]
        theme_id = themes.ensure_default_theme()
        self.assertEqual(themes.resident_avatar_url(rid), "")
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
        themes.set_theme_slot_asset(theme_id, "avatars", rid, "me.png", png)
        url = themes.resident_avatar_url(rid)
        self.assertTrue(url.startswith(f"/api/themes/{theme_id}/assets/avatar_{rid}.png"), url)
        self.assertEqual(themes.get_active_theme_payload()["avatars"][rid], url)
        # 改名不影响头像：头像跟着稳定 ID 走。
        resident_admin.update(rid, expected=resident_admin.revision(self.entry(rid)), changes={"name": "晚晴二号"})
        self.assertEqual(themes.resident_avatar_url(rid), url)
        # 克隆主题时一起带走；没登记的 ID 和原两人的 ID 不能借这个口子开新槽。
        clone = themes.create_theme("副本", mode="clone", source_theme_id=theme_id)
        self.assertIn(rid, themes._load_manifest(clone["id"])["avatars"])
        # 切到没有该居民头像的旧皮肤时自然回落首字，切回来后恢复自定义头像。
        old_skin = themes.create_theme("旧皮肤", mode="blank")
        themes.activate_theme(old_skin["id"])
        self.assertEqual(themes.resident_avatar_url(rid), "")
        self.assertNotIn(rid, themes.get_active_theme_payload()["avatars"])
        themes.activate_theme(theme_id)
        self.assertEqual(themes.resident_avatar_url(rid), url)
        # 导出再导入主题包：已登记居民头像随包带回，未登记的居民 ID 自动忽略且不影响导入。
        _zip_name, zip_bytes = themes.export_theme_zip(theme_id)
        imported = themes.import_theme_zip(zip_bytes, name="导入包")["theme"]
        self.assertIn(rid, themes._load_manifest(imported["id"])["avatars"])
        themes.activate_theme(imported["id"])
        self.assertTrue(themes.resident_avatar_url(rid).startswith(f"/api/themes/{imported['id']}/assets/avatar_{rid}.png"))
        themes.activate_theme(theme_id)
        for key in (str(uuid.uuid4()), "../evil", ""):
            with self.subTest(key=key), self.assertRaises(ValueError):
                themes.set_theme_slot_asset(theme_id, "avatars", key, "x.png", png)
        themes.clear_theme_slot_asset(theme_id, "avatars", rid)
        self.assertEqual(themes.resident_avatar_url(rid), "")
        self.assertNotIn(rid, themes.get_active_theme_payload()["avatars"])


class AdminLifecycleTests(_MemoryCase):
    """两位新居民从新增到重新入住走一遍；原夹具里的小满、阿澈和停用的旧邻居当作“其他居民”。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(resident_admin.ADMISSION_ENV, None)
        app = FastAPI()
        app.include_router(admin_routes.router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    async def admin(self, method, url="", **body):
        response = await self.client.request(method, f"/api/residents{url}", json=body or None)
        self.assertLess(response.status_code, 300, response.text)
        return response.json()

    async def row(self, rid):
        return next(r for r in (await self.admin("GET"))["residents"] if r["id"] == rid)

    async def edit(self, rid, **changes):
        return await self.admin("PATCH", f"/{rid}", revision=(await self.row(rid))["revision"], **changes)

    async def test_two_new_residents_full_lifecycle(self):
        registry = Path(config.DATA_DIR) / residents.DIRECTORY_FILE
        others_before = [e for e in json.loads(registry.read_text(encoding="utf-8"))["residents"]]
        legacy_before = [(r.id, r.name, r.persona, r.route) for r in residents.DIRECTORY.active()
                         if r.id in residents.LEGACY_IDS]
        team = {}
        for name, persona, route in (("晚晴", "晚晴的人格：爱种花", "api-man"), ("青禾", "青禾的人格：爱下棋", "api-che")):
            rid = (await self.admin("POST", name=name))["id"]          # 新增（先登记为停用）
            self.assertFalse((await self.row(rid))["active"])
            await self.edit(rid, persona=persona, route=route)           # 配置人格与线路
            await self.edit(rid, active=True)                            # 入住
            team[name] = rid
        wan, qing = team["晚晴"], team["青禾"]
        for rid in team.values():
            self.assertTrue((await self.row(rid))["route_status"]["ok"])

        # 私聊入口可见：“+ 私聊”列出两位，各开各的单聊。
        listed = {r["id"]: r["name"] for r in await room_routes.list_direct_residents()}
        self.assertEqual((listed[wan], listed[qing]), ("晚晴", "青禾"))
        dm = {rid: (await self.open_dm(rid))["id"] for rid in team.values()}
        # 再开一间用户自定义标题的私聊房，验证改名只更新自动标题、不碰自定义标题。
        custom_dm = (await room_routes.create_room(
            room_routes.RoomCreate(title="东边花园笔记", type=scenes.DIRECT, resident=wan)))["id"]
        self.script[wan] = "嗯，记下了[MEMORY:晚晴的花园在东边]"
        await self.send(dm[wan], "你的花园在哪")
        await self.send(dm[qing], "下一盘吗")
        self.assertEqual((self.call(wan)["key"], self.call(qing)["key"]), ("api-man", "api-che"))
        self.assertIn("晚晴的人格：爱种花", self.call(wan)["prompt"])
        [(mem_room, mem_text, _)] = await self.memories(wan)
        self.assertEqual(mem_room, dm[wan])

        # 群聊可见：成员投影按登记名字显示，点名谁谁回答。
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            for rid in team.values():
                await scenes.join(db, self.round, rid)
            await db.commit()
        members = {m["id"]: m["name"] for m in (await room_routes.get_room(self.round))["members"]}
        self.assertEqual((members[wan], members[qing]), ("晚晴", "青禾"))
        await self.send(self.round, "@青禾 来下棋")
        self.assertEqual(self.calls[-1]["actor"], qing)

        # 改名、换线路：身份、署名、记忆都不动，自动生成的私聊标题同步更新、自定义标题保持原样，下一句就用新名字和新线路。
        await self.edit(wan, name="晚晴花匠", route="api-che")
        await self.edit(qing, route="api-man")
        self.assertEqual((await room_routes.get_room(dm[wan]))["title"], "和 晚晴花匠 私聊")
        self.assertEqual((await room_routes.get_room(custom_dm))["title"], "东边花园笔记")
        self.assertEqual({m["id"]: m["name"] for m in (await room_routes.get_room(dm[wan]))["members"]}[wan], "晚晴花匠")
        await self.send(dm[wan], "还记得花园吗")
        self.assertEqual(self.call(wan)["key"], "api-che")
        self.assertIn("晚晴的花园在东边", self.call(wan)["prompt"])
        await self.send(dm[qing], "再来一盘")
        self.assertEqual(self.call(qing)["key"], "api-man")
        self.assertEqual(await self.memories(wan), [(mem_room, mem_text, _)])
        history = {rid: await self.messages(room) for rid, room in dm.items()}
        self.assertEqual({s for _, s, _ in history[wan]}, {"user", wan})

        # 停用：不再出现在单聊对象里、不在群聊发言；单聊与群聊的记录、记忆和成员关系都保留。
        await self.edit(wan, active=False)
        self.assertNotIn(wan, {r["id"] for r in await room_routes.list_direct_residents()})
        self.assertEqual((await self.row(wan))["rooms"], {"group": 1, "direct": 2})
        # 停用状态下改名也能同步自动标题，且不改自定义标题。
        await self.edit(wan, name="晚晴三号")
        self.assertEqual((await room_routes.get_room(dm[wan]))["title"], "和 晚晴三号 私聊")
        self.assertEqual((await room_routes.get_room(custom_dm))["title"], "东边花园笔记")
        await self.edit(wan, name="晚晴花匠")
        self.assertEqual((await room_routes.get_room(dm[wan]))["title"], "和 晚晴花匠 私聊")
        async with self.connect() as db:
            self.assertNotIn(wan, (await scenes.roster(db, self.round)).speakers)
        self.calls.clear()
        await self.send(self.round, "@晚晴花匠 在吗")
        self.assertNotIn(wan, {c["actor"] for c in self.calls})
        page = await room_routes.list_messages(dm[wan], limit=50, before=None, before_id=None, after=None, after_id=None)
        self.assertEqual([m["id"] for m in page], [mid for mid, _, _ in history[wan]])
        self.assertEqual({m["id"]: m["name"] for m in (await room_routes.get_room(dm[wan]))["members"]}[wan], "晚晴花匠")
        self.calls.clear()
        # 停用居民的单聊只能看记录：发送、编辑重发、重新生成在写入前就明确拒绝，不留没人回的话，也不删他说过的话。
        with self.assertRaises(HTTPException) as caught:
            await room_routes.send_message(dm[wan], room_routes.MsgSend(content="停用后还发得出去吗"))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("晚晴花匠已停用", caught.exception.detail)
        first_user = history[wan][0][0]
        with self.assertRaises(HTTPException):
            await room_routes.edit_resend_chatroom_message(first_user, room_routes.MsgEditResend(content="改一下"))
        first_ai = next(mid for mid, sender, _ in history[wan] if sender == wan)
        with self.assertRaises(HTTPException) as caught_regen:
            await room_routes.regenerate_chatroom_message(first_ai, room_routes.MsgRegenerate())
        self.assertEqual(caught_regen.exception.status_code, 409)
        self.assertIn("晚晴花匠已停用", caught_regen.exception.detail)
        await self.settle()
        self.assertEqual(self.calls, [])
        self.assertEqual(await self.messages(dm[wan]), history[wan])
        self.assertEqual(await self.memories(wan), [(mem_room, mem_text, _)])

        # 重新入住：同一个 ID 回到原来的单聊与群聊，历史与记忆都还在。
        await self.edit(wan, active=True)
        self.assertIn(wan, {r["id"] for r in await room_routes.list_direct_residents()})
        await self.send(dm[wan], "欢迎回来，花园怎么样")
        self.assertEqual(self.call(wan)["key"], "api-che")
        self.assertIn("晚晴的花园在东边", self.call(wan)["prompt"])
        self.assertEqual((await self.messages(dm[wan]))[:len(history[wan])], history[wan])
        await self.send(self.round, "@晚晴花匠 你回来啦")
        self.assertEqual(self.calls[-1]["actor"], wan)

        # 其他居民与岚、Lumi 的登记一字未动。
        after = {e["id"]: e for e in json.loads(registry.read_text(encoding="utf-8"))["residents"]}
        self.assertEqual([after[e["id"]] for e in others_before], others_before)
        self.assertEqual(set(after), {MAN, CHE, GONE, wan, qing})
        self.assertEqual([(r.id, r.name, r.persona, r.route) for r in residents.DIRECTORY.active()
                          if r.id in residents.LEGACY_IDS], legacy_before)
        self.assertEqual(await self.memories(MAN), [])
        self.assertEqual(await self.memories(residents.COMPANION), [])

    async def test_deactivation_mid_stream_discards_direct_reply_and_blocks_background_digest(self):
        import resident_memory
        rid = (await self.admin("POST", name="流萤", persona="爱看星", route="api-man"))["id"]
        await self.edit(rid, active=True)
        dm = (await self.open_dm(rid))["id"]
        started = asyncio.Event()
        proceed = asyncio.Event()
        original_stream = room_routes.stream_ai

        async def slow_stream(messages, key, meta=None, **kwargs):
            yield "说到一半[MEMORY:不该落库的记忆]"
            started.set()
            await asyncio.wait_for(proceed.wait(), 5)

        with patch.object(room_routes, "stream_ai", slow_stream):
            response = await room_routes.send_message(dm, room_routes.MsgSend(content="今晚有星星吗"))
            events = []

            async def drain():
                async for chunk in response.body_iterator:
                    text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                    for line in text.splitlines():
                        if line.startswith("data: "):
                            events.append(json.loads(line[6:]))

            reader = asyncio.create_task(drain())
            await asyncio.wait_for(started.wait(), 5)
            await self.edit(rid, active=False)
            proceed.set()
            await asyncio.wait_for(reader, 5)
            await self.settle()
        # 停用前已经开始生成的单聊回复：既不落库也不写记忆，且 SSE 明确发出 message=None 通知前端收起气泡。
        self.assertEqual([s for _, s, _ in await self.messages(dm)], ["user"])
        self.assertEqual(await self.memories(rid), [])
        done_events = [e for e in events if e.get("type") == "resident_done" and e.get("sender") == rid]
        self.assertEqual(len(done_events), 1, events)
        self.assertIsNone(done_events[0].get("message"))

        # 后台整理进行到一半时停用：提交前重查授权拒绝，不写记忆也不推进覆盖。
        await self.edit(rid, active=True)
        with patch.object(room_routes, "stream_ai", original_stream):
            await self.send(dm, "再聊一句")
        digest_started = asyncio.Event()
        digest_proceed = asyncio.Event()

        async def slow_digest(route, prompt):
            digest_started.set()
            await asyncio.wait_for(digest_proceed.wait(), 5)
            return json.dumps({"memories": [{"content": "不应提交的整理记忆", "keywords": ["星"],
                                             "importance": 3, "memory_type": "long_term",
                                             "source_message_ids": [f"chatroom:{(await self.messages(dm))[-1][0]}"]}]},
                              ensure_ascii=False)

        task = asyncio.create_task(resident_memory.digest(rid, minimum=1, call_model=slow_digest))
        await asyncio.wait_for(digest_started.wait(), 5)
        await self.edit(rid, active=False)
        digest_proceed.set()
        with self.assertRaises(residents.IdentityError):
            await asyncio.wait_for(task, 5)
        self.assertEqual(await self.memories(rid), [])


if __name__ == "__main__":
    unittest.main()
