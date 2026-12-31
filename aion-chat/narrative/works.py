"""两部作品的身份与数据归属：谁在写、写进哪几张表、用哪套记忆库、能做哪些事。

共用代码只读这里的参数，不在业务里按居民名字分支；两部作品的内容、进度和权限互不相通。
"""
from __future__ import annotations

from dataclasses import dataclass

import residents


@dataclass(frozen=True)
class NarrativeWork:
    id: str
    actor: str
    book_title: str
    table_prefix: str
    api_prefix: str
    page_path: str
    chapter_id_prefix: str
    digest_key_prefix: str
    capability: str
    theme_label: str
    trace_label: str
    memory_href: str
    star_view: bool = False
    frontispiece: bool = False

    def table(self, name: str) -> str:
        return f"{self.table_prefix}_{name}"

    @property
    def changed_event(self) -> str:
        return f"{self.table_prefix}_changed"

    @property
    def digest_event(self) -> str:
        return f"{self.table_prefix}_digest_changed"


RIVER = NarrativeWork(
    id="river",
    actor=residents.PRIMARY,
    book_title="《河》",
    table_prefix="river",
    api_prefix="/api/river",
    page_path="/river",
    chapter_id_prefix="river_",
    digest_key_prefix="DIGEST-RIVER-",
    capability="river_digest",
    theme_label="回声",
    trace_label="memory_digest_river",
    memory_href="/memory?store=main",
)

NEBULA = NarrativeWork(
    id="nebula",
    actor=residents.COMPANION,
    book_title="《记忆星云》",
    table_prefix="nebula",
    api_prefix="/api/memory-nebula",
    page_path="/memory-nebula",
    chapter_id_prefix="nebula_",
    digest_key_prefix="NEBULA-",
    capability="nebula_digest",
    theme_label="星座",
    trace_label="chatroom_digest_nebula",
    memory_href="/memory?store=chatroom",
    star_view=True,
    frontispiece=True,
)

WORKS = {work.id: work for work in (RIVER, NEBULA)}


def work_for_actor(actor: str | None) -> NarrativeWork | None:
    """每位居民只拥有自己那一部；没有作品的居民返回 None。"""
    return next((work for work in WORKS.values() if work.actor == actor), None)
