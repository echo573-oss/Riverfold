"""《河》目录与旧版记忆星云迁入共用书稿表，并核对无损。

默认只在临时副本上演练：用 SQLite 在线备份复制 chat.db、复制数据目录里的 JSON 配置和 memory-sky/data，
迁入后逐项核对，副本在结束时删除，不碰真实数据。

    python scripts/narrative_cutover.py                    # 演练：只迁入与核对
    python scripts/narrative_cutover.py --backfill         # 演练并让 Lumi 用真实线路评估旧星云没读过的单聊窗口
    python scripts/narrative_cutover.py --apply            # 正式切换（须先停用旧计划任务 AionsHome-LumiSky）

--apply 会先把 chat.db、river_navigation.json 与 memory-sky/data 备份到 backups/narrative-cutover-<时间>/，
再在真实库上迁入；旧文件一律原样保留。迁入完成后用 --enable 打开《记忆星云》自动续写。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
APP = REPO / "aion-chat"
LIVE_DATA = APP / "data"
LIVE_SKY = REPO / "memory-sky" / "data"
OLD_TASK = "AionsHome-LumiSky"


def sqlite_copy(src: Path, dst: Path) -> None:
    source = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def old_task_state() -> str:
    try:
        out = subprocess.run(["schtasks", "/Query", "/TN", OLD_TASK, "/FO", "CSV", "/NH"], capture_output=True,
                             text=True, timeout=30, encoding="gbk", errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if out.returncode != 0:
        return "missing"
    fields = [f.strip('"') for f in out.stdout.strip().split('","')]
    return fields[-1] if fields else "unknown"


def chapter_fingerprint(db_path: Path) -> dict:
    """《河》篇章与周边资产的逐行指纹，迁入前后必须完全一致。"""
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        def digest(sql):
            h = hashlib.sha256()
            rows = con.execute(sql).fetchall()
            for row in rows:
                h.update(json.dumps(row, ensure_ascii=False).encode())
            return {"rows": len(rows), "sha256": h.hexdigest()}
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        out = {}
        for name, sql in (
            ("river_chapters", "SELECT * FROM river_chapters ORDER BY id"),
            ("river_revisions", "SELECT * FROM river_revisions ORDER BY chapter_id, version"),
            ("river_margin_notes", "SELECT * FROM river_margin_notes ORDER BY id"),
            ("river_digest_runs", "SELECT * FROM river_digest_runs ORDER BY id"),
            ("river_navigation_additions", "SELECT * FROM river_navigation_additions ORDER BY chapter_id, kind, target"),
        ):
            out[name] = digest(sql) if name in tables else {"rows": 0, "sha256": ""}
        return out
    finally:
        con.close()


def expected_river_navigation(db_path: Path, nav_path: Path) -> dict:
    """按改造前页面的合并规则算出原来看到的目录（正式编排优先，续写追加按篇章顺序补在后面）。"""
    sys.path.insert(0, str(APP))
    from river_navigation import load_navigation

    base = load_navigation(nav_path)
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        volumes = {v["title"].split("｜", 1)[0].strip(): {"title": v["title"], "keys": [k.upper() for k in v["keys"]]}
                   for v in base["volumes"]}
        themes = {t["title"]: [e["key"].upper() for e in t["entries"]] for t in base["themes"]}
        in_volume = {k for v in volumes.values() for k in v["keys"]}
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        rows = con.execute(
            "SELECT a.kind, a.target, c.source_key FROM river_navigation_additions a JOIN river_chapters c "
            "ON c.id=a.chapter_id WHERE c.source_key <> '' ORDER BY c.sort_order, c.created_at, c.id"
        ).fetchall() if "river_navigation_additions" in tables else []
        for kind, target, key in rows:
            key = key.upper()
            if kind == "volume" and target in volumes and key not in in_volume:
                volumes[target]["keys"].append(key)
                in_volume.add(key)
            elif kind == "echo" and target in themes and key not in themes[target]:
                themes[target].append(key)
        existing = {r[0].upper() for r in con.execute("SELECT source_key FROM river_chapters WHERE source_key <> ''")}
    finally:
        con.close()
    return {
        "volumes": [(v["title"], [k for k in v["keys"] if k in existing]) for v in volumes.values()],
        "themes": [(title, [k for k in keys if k in existing]) for title, keys in themes.items()],
    }


async def migrate_and_verify(data_dir: Path, sky_dir: Path, *, backfill: bool, enable: bool) -> dict:
    os.environ["AIONSHOME_DATA_DIR"] = str(data_dir)
    sys.path.insert(0, str(APP))
    import config
    import database

    assert Path(config.DATA_DIR).resolve() == data_dir.resolve()
    assert Path(database.DB_PATH).resolve() == (data_dir / "chat.db").resolve()
    from narrative import digest, legacy, sky, sources, store
    from narrative.works import NEBULA, RIVER

    db_path = data_dir / "chat.db"
    nav_path = data_dir / "river_navigation.json"
    report: dict = {"data_dir": str(data_dir), "checks": {}}
    before = chapter_fingerprint(db_path)
    expected_nav = expected_river_navigation(db_path, nav_path) if nav_path.is_file() else None
    old_sky = json.loads((sky_dir / "sky.json").read_text(encoding="utf-8"))
    old_state = json.loads((sky_dir / "state.json").read_text(encoding="utf-8"))

    async with database.get_db() as db:
        await store.ensure_schema(db, RIVER)
        await store.ensure_schema(db, NEBULA)
        await db.commit()
        await db.execute("BEGIN IMMEDIATE")
        try:
            report["river"] = await legacy.ensure_navigation_imported(db, RIVER)
            report["nebula"] = await legacy.import_legacy_sky(db, sky_dir)
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    after = chapter_fingerprint(db_path)
    checks = report["checks"]
    checks["river_assets_unchanged"] = before == after
    async with database.get_db() as db:
        nav = await store.navigation(db, RIVER)
        cursor = await digest.load_cursor(db, NEBULA)
        front = await store.get_frontispiece(db, NEBULA)
    if expected_nav is not None:
        got = {"volumes": [(v["title"], [k.upper() for k in v["keys"]]) for v in nav["volumes"]],
               "themes": [(t["title"], [e["key"].upper() for e in t["entries"]]) for t in nav["themes"]]}
        checks["river_navigation_same_as_before"] = got == expected_nav
        report["river_navigation_counts"] = {"volumes": len(got["volumes"]), "themes": len(got["themes"]),
                                             "volume_members": sum(len(k) for _, k in got["volumes"]),
                                             "theme_members": sum(len(k) for _, k in got["themes"])}
    data = await sky.sky_data(NEBULA)
    by_id = {n["id"]: n for n in data["nodes"]}
    node_diffs = []
    for node in old_sky["nodes"]:
        got = by_id.get(node["id"])
        for key in ("title", "content", "date", "importance", "valence", "arousal"):
            if key in node and (got is None or got.get(key) != node[key]):
                node_diffs.append((node["id"], key))
    checks["nebula_nodes_same"] = not node_diffs and len(data["nodes"]) == len(old_sky["nodes"])
    checks["nebula_core_same"] = front is not None and front["content"] == next(
        n for n in old_sky["nodes"] if n.get("kind") == "core").get("content", "")
    checks["nebula_families_same"] = [(f["title"], f["members"], f.get("description", "")) for f in old_sky["families"]] == \
        [(f["title"], f["members"], f["description"]) for f in data["families"]]
    pair = lambda items: sorted(tuple(sorted(p)) for p in items)
    known = {n["id"] for n in old_sky["nodes"]}
    checks["nebula_links_same"] = pair(p for p in old_sky["links"] if set(p) <= known) == pair(data["links"])
    checks["nebula_softlinks_same"] = pair(p for p in old_sky["softlinks"] if set(p) <= known) == pair(data["softlinks"])
    checks["nebula_cursor_carried"] = cursor is not None and cursor[0] == float(old_state["last_ts"])
    report["node_diffs"] = node_diffs

    async with database.get_db() as db:
        lumi = await sources.fetch_messages(db, NEBULA, after_ts=0, up_to_ts=cursor[0] if cursor else None, limit=100000)
    source_room = None
    room_file = sky_dir / "source_room.json"
    if room_file.is_file():
        source_room = json.loads(room_file.read_text(encoding="utf-8-sig")).get("room_id")
    unread_windows = [m for m in lumi if m.get("room_id") != source_room]
    report["lumi_history"] = {
        "own_direct_messages_before_cursor": len(lumi),
        "other_window_messages_never_read": len(unread_windows),
        "other_windows": sorted({m["room_id"] for m in unread_windows}),
        "main_window_before_old_start": len([m for m in lumi if m.get("room_id") == source_room
                                             and float(m["created_at"]) < datetime(2026, 11, 15).timestamp()]),
    }
    if backfill:
        async with database.get_db() as db:
            done = await store.get_state(db, NEBULA, "legacy_backfill_done")
        if done is None and unread_windows:
            result = await digest.evaluate_messages(NEBULA, unread_windows, mode="backfill")
            report["backfill"] = {k: result.get(k) for k in ("decision", "reason", "chapter_title", "chunks",
                                                             "pending_left", "message")}
            if result.get("decision") != "error":
                async with database.get_db() as db:
                    await store.set_state(db, NEBULA, "legacy_backfill_done", json.dumps(report["backfill"],
                                                                                          ensure_ascii=False))
                    await db.commit()
        else:
            report["backfill"] = {"skipped": "已经补读过" if done else "没有需要补读的窗口"}
    if enable:
        import capabilities

        capabilities.set_capability_enabled(NEBULA.capability, True)
        report["enabled"] = True
    report["ok"] = all(checks.values())
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="在真实数据上迁入（先备份）")
    ap.add_argument("--backfill", action="store_true", help="让 Lumi 用真实线路评估旧星云没读过的单聊窗口")
    ap.add_argument("--enable", action="store_true", help="迁入后打开《记忆星云》自动续写")
    ap.add_argument("--data-dir", type=Path, default=LIVE_DATA)
    ap.add_argument("--sky-dir", type=Path, default=LIVE_SKY)
    ap.add_argument("--report", type=Path, help="把核对报告另存一份 JSON")
    args = ap.parse_args(argv)
    if not (args.sky_dir / "sky.json").is_file():
        print(f"找不到旧星云数据：{args.sky_dir}", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="narrative-cutover-", dir=os.environ.get("TEMP")) as tmp:
        if args.apply:
            state = old_task_state()
            if state not in ("missing", "已禁用", "Disabled"):
                print(f"旧计划任务 {OLD_TASK} 仍是「{state}」，先停用再切换，避免两边同时写。", file=sys.stderr)
                return 3
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = REPO / "backups" / f"narrative-cutover-{stamp}"
            backup.mkdir(parents=True)
            sqlite_copy(args.data_dir / "chat.db", backup / "chat.db")
            if (args.data_dir / "river_navigation.json").is_file():
                shutil.copy2(args.data_dir / "river_navigation.json", backup / "river_navigation.json")
            if (args.data_dir / "digest_anchor.json").is_file():
                shutil.copy2(args.data_dir / "digest_anchor.json", backup / "digest_anchor.json")
            shutil.copytree(args.sky_dir, backup / "memory-sky-data")
            print(f"已备份到 {backup}")
            data_dir, sky_dir = args.data_dir, args.sky_dir
        else:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir()
            sqlite_copy(args.data_dir / "chat.db", data_dir / "chat.db")
            for item in args.data_dir.glob("*.json"):
                shutil.copy2(item, data_dir / item.name)
            sky_dir = Path(tmp) / "memory-sky-data"
            shutil.copytree(args.sky_dir, sky_dir)
            backup = None
        started = time.time()
        report = asyncio.run(migrate_and_verify(data_dir, sky_dir, backfill=args.backfill, enable=args.enable))
        report["mode"] = "apply" if args.apply else "rehearsal"
        report["seconds"] = round(time.time() - started, 1)
        text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
        if backup:
            (backup / "report.json").write_text(text, encoding="utf-8")
        if args.report:
            args.report.write_text(text, encoding="utf-8")
        print(text)
        return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
