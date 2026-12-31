"""
《河》与主记忆整理（digest）的联动续写。

续写机制与《记忆星云》共用 narrative/digest.py：岚按《河》的叙事尺度决定跳过、新写草稿，
或只向既有篇章追加「后来」；新篇可以接进已有卷、新开一卷、加入或新建回声主题，也可以先不归类。
这里保留记忆整理与旧调用方使用的入口名。
"""

from __future__ import annotations

from typing import Any, Optional

from narrative import digest, runtime, sources, store
from narrative.works import RIVER

DIGEST_SOURCE_PREFIX = RIVER.digest_key_prefix
_extract_media_transcript = sources.extract_media_transcript


def aiosqlite_row_factory():
    import aiosqlite

    return aiosqlite.Row


async def ensure_river_digest_schema(db) -> None:
    await store.ensure_schema(db, RIVER)


def parse_river_payload(raw: str) -> Optional[dict[str, Any]]:
    return digest.parse_payload(raw)


async def maybe_continue_river_from_digest(
    *,
    batch_msgs: list[dict[str, Any]],
    created_memories: list[dict[str, Any]],
    model_key: str,
    ai_name: str,
    user_name: str,
    persona_block: str,
    forced: bool = True,
) -> dict[str, Any]:
    """主私聊 digest 完成后调用；forced=False 时遵守「《河》自动续写」开关。"""
    rt = await runtime.river_runtime(model_key=model_key, ai_name=ai_name, user_name=user_name,
                                     persona_block=persona_block)
    return await digest.continue_from_digest(RIVER, rt, batch_msgs=batch_msgs,
                                             created_memories=created_memories, forced=forced)


async def get_river_digest_status(limit: int = 12) -> dict[str, Any]:
    return await digest.status(RIVER, limit)


async def continue_river_from_recent(days: int = 3, *, model_key: str | None = None) -> dict[str, Any]:
    rt = await runtime.river_runtime(model_key=model_key)
    return await digest.continue_recent(RIVER, days, rt=rt)
