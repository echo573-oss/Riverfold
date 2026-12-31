"""历史资产一次性迁入：《河》的手工目录与续写追加关联、旧版记忆星云的星星与星座。

只读旧文件，不改写、不删除；迁入在一个事务里完成，可以重复执行而不会重复写。
旧星星缺少原始聊天编号时只保留真实已有的信息，不补造溯源。
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from narrative import store
from narrative.store import THEME, VOLUME
from narrative.works import NEBULA, RIVER, NarrativeWork

RIVER_NAV_IMPORTED = "legacy_navigation_imported"
NEBULA_IMPORTED = "legacy_sky_imported"
LEGACY_ORIGIN = "legacy"
MIGRATION_ACTOR = "migration"


def river_navigation_path() -> Path:
    from config import DATA_DIR

    return Path(DATA_DIR) / "river_navigation.json"


async def ensure_navigation_imported(db, work: NarrativeWork) -> dict[str, Any] | None:
    """《河》第一次读目录时，把 river_navigation.json 与旧的续写追加关联迁进数据库。"""
    if work.id != RIVER.id:
        return None
    if await store.get_state(db, work, RIVER_NAV_IMPORTED) is not None:
        return None
    existing = await (await db.execute(f"SELECT 1 FROM {work.table('groups')} LIMIT 1")).fetchone()
    if existing:
        return None
    path = river_navigation_path()
    if not path.is_file():
        return None
    from river_navigation import load_navigation

    try:
        base = load_navigation(path)
    except (OSError, ValueError):
        return None
    return await import_river_navigation(db, base)


async def import_river_navigation(db, base: dict[str, Any]) -> dict[str, Any]:
    work = RIVER
    now = time.time()
    by_key = {
        str(row[0]).upper(): row[1]
        for row in await (await db.execute(
            f"SELECT source_key, id FROM {work.table('chapters')} WHERE source_key <> ''"
        )).fetchall()
    }
    report = {"volumes": 0, "themes": 0, "volume_members": 0, "theme_members": 0,
              "digest_volume_members": 0, "digest_theme_members": 0, "missing_keys": []}
    volume_ids: dict[str, str] = {}
    for index, volume in enumerate(base.get("volumes") or []):
        group, _ = await store.create_group(db, work, kind=VOLUME, title=volume["title"], actor=MIGRATION_ACTOR,
                                            origin=LEGACY_ORIGIN, legacy_ref=f"navigation.volumes[{index}]", now=now,
                                            group_id=f"river_v_legacy_{index:02d}")
        volume_ids[store.volume_short(volume["title"])] = group["id"]
        report["volumes"] += 1
        for key in volume["keys"]:
            chapter_id = by_key.get(str(key).upper())
            if not chapter_id:
                report["missing_keys"].append(str(key))
                continue
            if await store.add_member(db, work, group["id"], chapter_id, actor=MIGRATION_ACTOR, origin=LEGACY_ORIGIN,
                                      now=now, log=False):
                report["volume_members"] += 1
    theme_ids: dict[str, str] = {}
    for index, theme in enumerate(base.get("themes") or []):
        group, _ = await store.create_group(db, work, kind=THEME, title=theme["title"], actor=MIGRATION_ACTOR,
                                            origin=LEGACY_ORIGIN, legacy_ref=f"navigation.themes[{index}]", now=now,
                                            group_id=f"river_t_legacy_{index:02d}")
        theme_ids[theme["title"]] = group["id"]
        report["themes"] += 1
        for entry in theme["entries"]:
            chapter_id = by_key.get(str(entry["key"]).upper())
            if not chapter_id:
                report["missing_keys"].append(str(entry["key"]))
                continue
            if await store.add_member(db, work, group["id"], chapter_id, actor=MIGRATION_ACTOR, origin=LEGACY_ORIGIN,
                                      now=now, log=False):
                report["theme_members"] += 1
    if await store.table_exists(db, "river_navigation_additions"):
        # 与旧的显示合并顺序一致：按篇章顺序追加，正式编排已收录的不重复。
        rows = await (await db.execute(
            f"SELECT a.kind, a.target, c.id FROM river_navigation_additions a "
            f"JOIN {work.table('chapters')} c ON c.id=a.chapter_id ORDER BY c.sort_order, c.created_at, c.id"
        )).fetchall()
        for kind, target, chapter_id in rows:
            group_id = volume_ids.get(target) if kind == "volume" else theme_ids.get(target)
            if not group_id:
                report["missing_keys"].append(f"{kind}:{target}")
                continue
            if await store.add_member(db, work, group_id, chapter_id, actor=work.actor, origin="digest", now=now,
                                      log=False):
                report["digest_volume_members" if kind == "volume" else "digest_theme_members"] += 1
    await store.log_event(db, work, actor=MIGRATION_ACTOR, origin=LEGACY_ORIGIN, action="legacy_import",
                          summary="迁入原有卷目与回声索引", detail=report, now=now)
    await store.set_state(db, work, RIVER_NAV_IMPORTED, json.dumps(report, ensure_ascii=False), now)
    return report


# ── 旧版记忆星云 ─────────────────────────────────────────────────────

def _day_ts(day: str, end: bool = False) -> float:
    try:
        base = datetime.strptime(day, "%Y-%m-%d")
    except (TypeError, ValueError):
        return 0.0
    return base.timestamp() + (86399 if end else 0)


def _read_runs(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    runs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            runs.append(item)
    return runs


def _run_time(item: dict[str, Any]) -> float:
    try:
        return datetime.fromisoformat(str(item.get("time"))).timestamp()
    except (TypeError, ValueError):
        return 0.0


def legacy_chapter_id(node_id: str) -> str:
    return NEBULA.chapter_id_prefix + node_id


async def import_legacy_sky(db, sky_dir: Path) -> dict[str, Any]:
    """把旧版 sky.json、runs.log、state.json 迁入《记忆星云》；已迁过时直接返回原报告。"""
    work = NEBULA
    await store.ensure_schema(db, work)
    done = await store.get_state(db, work, NEBULA_IMPORTED)
    if done is not None:
        return {**json.loads(done), "already_imported": True}
    sky = json.loads((sky_dir / "sky.json").read_text(encoding="utf-8"))
    runs = _read_runs(sky_dir / "runs.log")
    state_path = sky_dir / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
    now = time.time()
    written_by: dict[str, dict[str, Any]] = {}
    for item in runs:
        report = item.get("report") if isinstance(item.get("report"), dict) else {}
        for node in report.get("new_nodes") or []:
            if isinstance(node, dict) and node.get("id"):
                written_by.setdefault(str(node["id"]), item)
    nodes = [n for n in sky.get("nodes") or [] if isinstance(n, dict) and isinstance(n.get("id"), str)]
    core = next((n for n in nodes if n.get("kind") == "core"), None)
    events = sorted((n for n in nodes if n.get("kind") != "core"),
                    key=lambda n: (str(n.get("date") or ""), n["id"]))
    report = {"chapters": 0, "frontispiece": bool(core and str(core.get("content") or "").strip()),
              "themes": 0, "theme_members": 0, "links": 0, "softlinks": 0, "runs": 0,
              "skipped_links": [], "cursor": None}
    if core is not None:
        await store.save_frontispiece(db, work, content=str(core.get("content") or ""), actor=MIGRATION_ACTOR,
                                      origin=LEGACY_ORIGIN, title=str(core.get("title") or store.FRONTISPIECE_TITLE),
                                      now=now)
    for order, node in enumerate(events, 1):
        run = written_by.get(node["id"])
        written_at = _run_time(run) if run else 0.0
        created = written_at or _day_ts(str(node.get("date") or "")) or now
        refs = []
        if run and run.get("range"):
            refs.append(f"旧版记忆星云迁入 · 当时读的私聊 {str(run['range']).replace('~', ' ~ ')}")
        fields = {
            "source_key": node["id"],
            "title": str(node.get("title") or "无题").strip()[:160],
            "subtitle": "",
            "period_label": str(node.get("date") or "").strip()[:120],
            "content": str(node.get("content") or "").strip() or "（这颗星还没有写下正文）",
            "reflection": "",
            "source_refs": json.dumps(refs, ensure_ascii=False),
            "memory_ids": "[]",
            "status": "draft",
            "attrs": json.dumps(store.clean_star(node), ensure_ascii=False),
        }
        await store.insert_chapter(db, work, fields, chapter_id=legacy_chapter_id(node["id"]), now=created,
                                   sort_order=order, created_at=created)
        report["chapters"] += 1
    known = {n["id"] for n in events}
    for index, family in enumerate(sky.get("families") or []):
        if not isinstance(family, dict) or not family.get("title"):
            continue
        group, _ = await store.create_group(db, work, kind=THEME, title=str(family["title"]),
                                            description=str(family.get("description") or ""),
                                            actor=MIGRATION_ACTOR, origin=LEGACY_ORIGIN,
                                            legacy_ref=str(family.get("id") or f"families[{index}]"), now=now,
                                            group_id=f"nebula_t_legacy_{index:02d}")
        report["themes"] += 1
        for position, member in enumerate(family.get("members") or [], 1):
            if member in known and await store.add_member(
                    db, work, group["id"], legacy_chapter_id(member), actor=MIGRATION_ACTOR,
                    origin=LEGACY_ORIGIN, position=float(position), now=now, log=False):
                report["theme_members"] += 1
    for key, strength in (("links", "strong"), ("softlinks", "soft")):
        for pair in sky.get(key) or []:
            if not (isinstance(pair, (list, tuple)) and len(pair) == 2 and all(p in known for p in pair)):
                report["skipped_links"].append(pair)
                continue
            if await store.add_link(db, work, legacy_chapter_id(pair[0]), legacy_chapter_id(pair[1]), strength,
                                    actor=MIGRATION_ACTOR, origin=LEGACY_ORIGIN, now=now, log=False):
                report[key] += 1
    for item in runs:
        decision = str(item.get("decision") or "")
        if decision not in ("written", "skipped", "error"):
            continue
        rng = str(item.get("range") or "")
        start_day, _, end_day = rng.partition("~")
        report_nodes = (item.get("report") or {}).get("new_nodes") if isinstance(item.get("report"), dict) else []
        first = next((n for n in report_nodes or [] if isinstance(n, dict) and n.get("id") in known), None)
        await db.execute(
            f"INSERT INTO {work.table('digest_runs')}(id, mode, decision, reason, chapter_id, chapter_title, "
            "source_start_ts, source_end_ts, message_count, memory_count, model, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"nebularun_legacy_{report['runs']:04d}", LEGACY_ORIGIN, decision, str(item.get("reason") or "")[:600],
             legacy_chapter_id(first["id"]) if first else "", str(first.get("title") or "")[:160] if first else "",
             _day_ts(start_day.strip()), _day_ts((end_day or start_day).strip(), end=True),
             int(item.get("messages") or 0), 0, str(item.get("model") or "")[:120], _run_time(item) or now),
        )
        report["runs"] += 1
    if state.get("last_ts"):
        cursor_ts = float(state["last_ts"])
        ids = sorted(f"chatroom:{mid}" for mid in state.get("last_ids_at_ts") or [])
        from narrative.digest import CURSOR_IDS, CURSOR_TS

        await store.set_state(db, work, CURSOR_TS, repr(cursor_ts), now)
        await store.set_state(db, work, CURSOR_IDS, json.dumps(ids, ensure_ascii=False), now)
        report["cursor"] = {"ts": cursor_ts, "ids": ids}
    await store.log_event(db, work, actor=MIGRATION_ACTOR, origin=LEGACY_ORIGIN, action="legacy_import",
                          summary="迁入旧版记忆星云", detail=report, now=now)
    await store.set_state(db, work, NEBULA_IMPORTED, json.dumps(report, ensure_ascii=False), now)
    return report
