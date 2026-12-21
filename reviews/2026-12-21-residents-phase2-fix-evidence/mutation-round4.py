"""复验收尾轮变异核对（含第三轮全部用例）：逐处拿掉本轮防线，目标用例必须以断言失败（不是被更早的无关报错拦下）。

在 aion-chat 目录下运行；运行前把 AIONSHOME_DATA_DIR 指到临时目录。不进仓库测试套件。
"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.getcwd())
_data = os.environ.get("AIONSHOME_DATA_DIR", "")
assert _data and not os.path.abspath(_data).startswith(os.path.abspath("data")), "先把 AIONSHOME_DATA_DIR 指到仓库外的临时目录"

import memory_audience  # noqa: E402
import memory_store  # noqa: E402
import profile_audience  # noqa: E402
import resident_memory  # noqa: E402
import resident_runtime  # noqa: E402
import resident_scenes  # noqa: E402
import residents  # noqa: E402
import scene_migration  # noqa: E402
import window_toc  # noqa: E402
from routes import chatroom as cr  # noqa: E402


async def admits_everything(db, reader, memory, dest):
    return True


def lane_by_room_type(room_type, aion_in, connor_in, outsider_in):
    return {"connor_1v1": "connor", "group": "group"}.get(room_type)


async def every_chapter(db, room_id, actor, rows):
    return {str(r["id"]) for r in rows}


def no_visibility_filter(room_roster, actor, msgs):
    return list(msgs or [])


async def abort_the_round(actor, _q):
    raise residents.IdentityError()


async def reply_or_raise(actor, _q, digest, call):
    return await call


real_normalize = None


def items_dropping_unsourced(raw, batch):
    from memory import LONG_TERM_MEMORY_TYPE, _normalize_digest_memory_items, _parse_json_response
    result = _parse_json_response(raw or "")
    if not isinstance(result, dict) or not isinstance(result.get("memories"), list):
        raise resident_memory.DigestError("整理没有返回可用的结果")
    items = []
    for item in _normalize_digest_memory_items(result, batch):
        if item["source_message_ids"]:
            item["memory_kind"] = "long_term" if item["memory_type"] == LONG_TERM_MEMORY_TYPE else "daily"
            items.append(item)
    return items


async def no_refresh(db):
    return None


async def any_room_is_a_life_room(db, room_id, actor):
    return True


def any_scene_route(key):
    return key


def blacklist_route(key, message=None):
    """修复前的写法：按原始键查本机工作区黑名单，未知键放行。"""
    from config import MODELS
    if key == "Codex" or (MODELS.get(key) or {}).get("provider") in {
            "codex_cli", "codex", "antigravity_cli", "antigravity_acp", "kiro_acp"}:
        raise resident_runtime.RouteError()
    return key


real_save_msg = cr._save_msg


async def save_ignoring_life(*args, life=False, **kwargs):
    return await real_save_msg(*args, **kwargs)


real_check_room = resident_scenes.check_room


async def require_member_only(db, room_id, sender):
    return await real_check_room(db, room_id, sender)


async def no_life_filter(db, *actors):
    return "1=1"


async def insert_into_companion_scope(db, actor, *, memory_id, room_id, content, created_at, source_msg_id=None,
                                      keywords="", importance=0.5, memory_kind="long_term", embedding=None,
                                      embedding_model="", source_start_ts=None, source_end_ts=None):
    """写入归属变异：照常核对，但把行写进原第二槽的作用域。"""
    residents.DIRECTORY.require(actor)
    cursor = await db.execute(
        "INSERT OR IGNORE INTO chatroom_memories (id, room_id, scope, content, keywords, importance, embedding, "
        "embedding_model, created_at, unresolved, source_msg_id, memory_kind, source_start_ts, source_end_ts) "
        "VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?,?)",
        (memory_id, room_id, residents.COMPANION, content, keywords, importance, embedding, embedding_model,
         created_at, source_msg_id, memory_kind, source_start_ts, source_end_ts))
    return bool(cursor.rowcount)


CASES = [
    ("记忆不按目的地核对", "test_resident_audience.RecallAudienceTests.test_memories_follow_sources_and_destination_members",
     lambda: patch.object(memory_audience, "admits", admits_everything)),
    ("召回与检索不按目的地核对", "test_resident_audience.RecallAudienceTests."
     "test_group_recall_and_active_search_keep_the_absent_secret_out_of_room_b",
     lambda: patch.object(memory_audience, "admits", admits_everything)),
    ("画像按房型归受众", "test_resident_audience.ProfileLaneTests."
     "test_profile_lanes_follow_who_was_present_and_sentinel_reads_only_that_audience",
     lambda: patch.object(profile_audience, "chat_lane", lane_by_room_type)),
    ("目录章节不核在场", "test_resident_audience.FollowupAndTocTests."
     "test_room_chapters_go_only_to_readers_present_for_the_whole_chapter",
     lambda: patch.object(window_toc, "_reader_chapter_ids", every_chapter)),
    ("触发消息不按读者可见", "test_resident_audience.TriggerAndRosterTests."
     "test_first_reply_after_joining_uses_only_visible_messages_and_keeps_its_note",
     lambda: patch.object(cr, "_visible_to", no_visibility_filter)),
    ("一人离开中断整轮", "test_resident_audience.TriggerAndRosterTests."
     "test_a_speaker_removed_mid_turn_does_not_cancel_the_others",
     lambda: patch.object(cr, "_skip_departed", abort_the_round)),
    ("原两人房一人作废中断整轮", "test_resident_audience.TriggerAndRosterTests."
     "test_a_roster_change_in_an_original_pair_room_lets_the_next_speaker_continue",
     lambda: patch.object(cr, "_reply_or_skip", reply_or_raise)),
    ("已迁移库不刷新断言", "test_resident_audience.TriggerAndRosterTests."
     "test_never_joined_writer_is_refused_and_old_trigger_is_refreshed",
     lambda: patch.object(scene_migration, "_refresh_revoked_trigger", no_refresh)),
    ("生活功能落到扩员房", "test_resident_life_rooms.LifeRoomTests."
     "test_life_features_land_only_in_rooms_without_other_residents",
     lambda: patch.object(resident_scenes, "life_room", any_room_is_a_life_room)),
    ("提醒与相机唤醒落到扩员房", "test_resident_life_rooms.LifeRoomTests."
     "test_reminders_and_camera_wakeups_fall_back_from_expanded_rooms",
     lambda: patch.object(resident_scenes, "life_room", any_room_is_a_life_room)),
    ("牌局与回执选到扩员房", "test_resident_life_rooms.LifeRoomTests.test_life_features_land_only_in_rooms_without_other_residents",
     lambda: patch.object(resident_scenes, "life_room_filter", no_life_filter)),
    ("扩员房原两人不核线路", "test_resident_life_rooms.LifeRoomTests."
     "test_expanded_room_routes_are_checked_with_the_same_resolution_as_execution",
     lambda: patch.object(resident_runtime, "require_scene_route", any_scene_route)),
    ("线路按原始键查黑名单", "test_resident_life_rooms.LifeRoomTests."
     "test_expanded_room_routes_are_checked_with_the_same_resolution_as_execution",
     lambda: patch.object(resident_runtime, "_api_route", blacklist_route)),
    ("后台写口不核扩员", "test_resident_life_rooms.LifeWriteTests."
     "test_background_messages_and_notices_fall_back_instead_of_entering_expanded_rooms",
     lambda: patch.object(resident_scenes, "require_life_room", require_member_only)),
    ("落库不在写事务里核对", "test_resident_life_rooms.LifeWriteTests."
     "test_autonomous_deliveries_pick_safe_windows_and_recheck_inside_the_write",
     lambda: patch.object(cr, "_save_msg", save_ignoring_life)),
    ("生活房核对只看成员", "test_resident_life_rooms.LifeWriteTests."
     "test_autonomous_deliveries_pick_safe_windows_and_recheck_inside_the_write",
     lambda: patch.object(resident_scenes, "require_life_room", require_member_only)),
    ("战报存下的目标不改投", "test_resident_life_rooms.LifeWriteTests."
     "test_reports_menus_wishes_syncs_and_repairs_skip_expanded_rooms",
     lambda: patch.object(resident_scenes, "require_life_room", require_member_only)),
    ("战报厨房愿望选房不跳过扩员房", "test_resident_life_rooms.LifeWriteTests."
     "test_reports_menus_wishes_syncs_and_repairs_skip_expanded_rooms",
     lambda: patch.object(resident_scenes, "life_room_filter", no_life_filter)),
    ("整理吞掉缺来源的记忆", "test_resident_memory.DigestTests."
     "test_memories_keep_event_times_and_unsourced_items_leave_the_batch_retryable",
     lambda: patch.object(resident_memory, "_items", items_dropping_unsourced)),
    ("写入归属不按规范 ID", "test_resident_memory.ExplicitNoteTests."
     "test_a_note_changes_only_the_speakers_store_and_is_not_announced",
     lambda: patch.object(memory_store, "insert_room_memory", insert_into_companion_scope)),
]

by_assertion = 0
for label, name, mutation in CASES:
    suite = unittest.defaultTestLoader.loadTestsFromName(name)
    with mutation(), open(os.devnull, "w", encoding="utf-8") as sink:
        result = unittest.TextTestRunner(stream=sink, verbosity=0).run(suite)
    first = (result.failures or result.errors or [(None, "")])[0][1].strip().splitlines()
    why = next((line for line in reversed(first) if line.strip()), "")
    if result.failures and not result.errors:
        by_assertion += 1
        verdict = "断言拦住"
    elif result.errors:
        verdict = "报错拦住（不算）"
    else:
        verdict = "未拦住"
    print(f"{verdict}｜{label}｜{name.split('.')[-1]}｜{why[:160]}")
print(f"{by_assertion}/{len(CASES)} 处变异由目标断言拦住")
sys.exit(0 if by_assertion == len(CASES) else 1)
