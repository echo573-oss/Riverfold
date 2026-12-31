"""《河》目录与旧版记忆星云迁入共用书稿表，并核对无损；可在隔离副本上让 Lumi 补写更早的旧日私聊。

    python scripts/narrative_cutover.py                  # 演练：临时副本上迁入并核对，结束即删副本
    python scripts/narrative_cutover.py --history        # 隔离副本上补写主窗口旧星云开始前的私聊（真实线路，可续办）
    python scripts/narrative_cutover.py --apply [--bundle 文件] [--enable]   # 正式切换
    python scripts/narrative_cutover.py --enable-only    # 已迁入、开启没成功时，只重试开启新版续写

迁入与核对在同一个事务里完成，任何一项核对不通过就整体回滚，不补写也不开启新版续写。
--history 的副本放在 backups/narrative-rehearsal/（不入库）：失败或中断后再次运行从停下处接着补写，已完成的段不再调用模型；
补完后导出迁入包，并在另一份新副本上演练迁入、比对结果一致。
--apply 先确认旧计划任务 AionsHome-LumiSky 已停用且没在运行、现役服务已经停止，再备份，然后迁入；
带 --bundle 时把副本里补写的书稿与关联逐行并入（不重新调用模型，不覆盖数据库）。
旧任务的状态查不清（拒绝访问、查询出错）一律当作“可能还在写”，在备份前停下。
迁入提交之后才写开启设置；开启失败时报告“已迁入、未启用”，用 --enable-only 只补开启，不再重复迁入。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import socket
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
LIVE_PORT = 8080
REHEARSAL = REPO / "backups" / "narrative-rehearsal"
LEGACY_FALLBACK_START = "2026-11-15"


def sqlite_copy(src: Path, dst: Path) -> None:
    source = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def copy_data(data_dir: Path, sky_dir: Path, target: Path) -> tuple[Path, Path]:
    data = target / "data"
    data.mkdir(parents=True)
    sqlite_copy(data_dir / "chat.db", data / "chat.db")
    for name in ("chat.db-journal",):
        (data / name).unlink(missing_ok=True)
    for item in data_dir.glob("*.json"):
        shutil.copy2(item, data / item.name)
    sky = target / "memory-sky-data"
    shutil.copytree(sky_dir, sky)
    return data, sky


# 经任务计划程序接口查询：只有“找不到该任务”（0x80070002）才算不存在，拒绝访问等其他错误照常报错。
_TASK_QUERY = r"""
$ErrorActionPreference = 'Stop'
$service = New-Object -ComObject Schedule.Service
$service.Connect()
try { $task = $service.GetFolder('\').GetTask('%s') } catch {
  $e = $_.Exception; while ($e.InnerException) { $e = $e.InnerException }
  if ($e.HResult -eq -2147024894) { 'missing'; exit 0 }
  throw
}
'{0}|{1}' -f $task.Enabled, $task.State
"""
SAFE_TASK_STATES = ("missing", "disabled")


def old_task_state() -> str:
    """missing / disabled（已禁用且没在运行）/ ready / running；查不清时返回 unknown:原因。"""
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _TASK_QUERY % OLD_TASK],
                             capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"unknown:{type(exc).__name__}"
    text = (out.stdout or "").strip()
    if out.returncode != 0:
        return f"unknown:{((out.stderr or text).strip().splitlines() or ['查询失败'])[0]}"
    if text == "missing":
        return "missing"
    enabled, _, state = text.partition("|")
    if state == "4":  # TASK_STATE_RUNNING：即使已禁用，正在跑的那一次也可能还在写
        return "running"
    if enabled == "False" and state == "1":  # TASK_STATE_DISABLED
        return "disabled"
    if enabled == "True" and state in ("2", "3"):
        return "ready"
    return f"unknown:{text or '无输出'}"


def service_listening(port: int = LIVE_PORT) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def legacy_start(sky_dir: Path) -> tuple[str, float]:
    """旧星云从哪一天开始读主窗口：取运行记录里最早一批的起始日；没有记录时用它的默认起点。"""
    days = []
    log = sky_dir / "runs.log"
    if log.is_file():
        for line in log.read_text(encoding="utf-8").splitlines():
            try:
                rng = str(json.loads(line).get("range") or "")
            except ValueError:
                continue
            if rng[:10].count("-") == 2:
                days.append(rng[:10])
    day = min(days) if days else LEGACY_FALLBACK_START
    return day, datetime.strptime(day, "%Y-%m-%d").timestamp()


def source_room(sky_dir: Path) -> str | None:
    path = sky_dir / "source_room.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8-sig")).get("room_id")


def bind(data_dir: Path):
    os.environ["AIONSHOME_DATA_DIR"] = str(data_dir)
    sys.path.insert(0, str(APP))
    import config
    import database

    assert Path(config.DATA_DIR).resolve() == data_dir.resolve(), "数据目录没有指到目标"
    assert Path(database.DB_PATH).resolve() == (data_dir / "chat.db").resolve(), "数据库没有指到目标"
    return database


async def _fingerprint(db) -> dict:
    """《河》篇章与周边资产的逐行指纹，迁入前后必须完全一致。"""
    tables = {r[0] for r in await (await db.execute("SELECT name FROM sqlite_master WHERE type='table'")).fetchall()}
    out = {}
    for name, order in (("river_chapters", "id"), ("river_revisions", "chapter_id, version"),
                        ("river_margin_notes", "id"), ("river_digest_runs", "id"),
                        ("river_navigation_additions", "chapter_id, kind, target")):
        h = hashlib.sha256()
        count = 0
        if name in tables:
            for row in await (await db.execute(f"SELECT * FROM {name} ORDER BY {order}")).fetchall():
                h.update(json.dumps(list(row), ensure_ascii=False).encode())
                count += 1
        out[name] = {"rows": count, "sha256": h.hexdigest() if count else ""}
    return out


async def _expected_river_navigation(db, nav_path: Path) -> dict | None:
    """按改造前页面的合并规则算出原来看到的目录（正式编排优先，续写追加按篇章顺序补在后面）。"""
    if not nav_path.is_file():
        return None
    from river_navigation import load_navigation

    base = load_navigation(nav_path)
    volumes = {v["title"].split("｜", 1)[0].strip(): {"title": v["title"], "keys": [k.upper() for k in v["keys"]]}
               for v in base["volumes"]}
    themes = {t["title"]: [e["key"].upper() for e in t["entries"]] for t in base["themes"]}
    in_volume = {k for v in volumes.values() for k in v["keys"]}
    tables = {r[0] for r in await (await db.execute("SELECT name FROM sqlite_master WHERE type='table'")).fetchall()}
    rows = await (await db.execute(
        "SELECT a.kind, a.target, c.source_key FROM river_navigation_additions a JOIN river_chapters c "
        "ON c.id=a.chapter_id WHERE c.source_key <> '' ORDER BY c.sort_order, c.created_at, c.id"
    )).fetchall() if "river_navigation_additions" in tables else []
    for kind, target, key in rows:
        key = key.upper()
        if kind == "volume" and target in volumes and key not in in_volume:
            volumes[target]["keys"].append(key)
            in_volume.add(key)
        elif kind == "echo" and target in themes and key not in themes[target]:
            themes[target].append(key)
    existing = {r[0].upper() for r in await (await db.execute(
        "SELECT source_key FROM river_chapters WHERE source_key <> ''")).fetchall()}
    return {"volumes": [(v["title"], [k for k in v["keys"] if k in existing]) for v in volumes.values()],
            "themes": [(title, [k for k in keys if k in existing]) for title, keys in themes.items()]}


async def migrate_in(db, data_dir: Path, sky_dir: Path) -> dict:
    """在调用方已开启的事务里迁入并核对；是否提交由调用方按 report['ok'] 决定。"""
    from narrative import digest, legacy, sky, store
    from narrative.works import NEBULA, RIVER

    report: dict = {"checks": {}}
    before = await _fingerprint(db)
    expected_nav = await _expected_river_navigation(db, data_dir / "river_navigation.json")
    old_sky = json.loads((sky_dir / "sky.json").read_text(encoding="utf-8"))
    old_state = json.loads((sky_dir / "state.json").read_text(encoding="utf-8"))
    await store.ensure_schema(db, RIVER)
    await store.ensure_schema(db, NEBULA)
    report["river"] = await legacy.ensure_navigation_imported(db, RIVER)
    report["nebula"] = await legacy.import_legacy_sky(db, sky_dir)
    checks = report["checks"]
    checks["river_assets_unchanged"] = before == await _fingerprint(db)
    nav = await store.navigation(db, RIVER)
    if expected_nav is not None:
        got = {"volumes": [(v["title"], [k.upper() for k in v["keys"]]) for v in nav["volumes"]],
               "themes": [(t["title"], [e["key"].upper() for e in t["entries"]]) for t in nav["themes"]]}
        checks["river_navigation_same_as_before"] = got == expected_nav
        report["river_navigation_counts"] = {"volumes": len(got["volumes"]), "themes": len(got["themes"]),
                                             "volume_members": sum(len(k) for _, k in got["volumes"]),
                                             "theme_members": sum(len(k) for _, k in got["themes"])}
    data = await sky.sky_data(NEBULA, db)
    by_id = {n["id"]: n for n in data["nodes"]}
    diffs = [(node["id"], key) for node in old_sky["nodes"]
             for key in ("title", "content", "date", "importance", "valence", "arousal")
             if key in node and (by_id.get(node["id"]) or {}).get(key) != node[key]]
    checks["nebula_nodes_same"] = not diffs and len(data["nodes"]) == len(old_sky["nodes"])
    front = await store.get_frontispiece(db, NEBULA)
    core = next((n for n in old_sky["nodes"] if n.get("kind") == "core"), {})
    checks["nebula_core_same"] = front is not None and front["content"] == core.get("content", "")
    checks["nebula_families_same"] = [(f["title"], f["members"], f.get("description", "")) for f in old_sky["families"]] == \
        [(f["title"], f["members"], f["description"]) for f in data["families"]]
    pair = lambda items: sorted(tuple(sorted(p)) for p in items)
    known = {n["id"] for n in old_sky["nodes"]}
    checks["nebula_links_same"] = pair(p for p in old_sky["links"] if set(p) <= known) == pair(data["links"])
    checks["nebula_softlinks_same"] = pair(p for p in old_sky["softlinks"] if set(p) <= known) == pair(data["softlinks"])
    cursor = await digest.load_cursor(db, NEBULA)
    checks["nebula_cursor_carried"] = cursor is not None and cursor[0] == float(old_state["last_ts"])
    report["node_diffs"] = diffs
    report["ok"] = all(checks.values())
    return report


async def history_scope(db, sky_dir: Path) -> dict:
    from narrative import sources
    from narrative.works import NEBULA

    day, start_ts = legacy_start(sky_dir)
    room = source_room(sky_dir)
    rows = await sources.fetch_messages(db, NEBULA, after_ts=0, up_to_ts=start_ts - 1e-6, limit=100000,
                                        rooms={room} if room else None) if room else []
    return {"start_day": day, "start_ts": start_ts, "room": room, "messages": len(rows),
            "first": rows[0]["created_at"] if rows else None, "last": rows[-1]["created_at"] if rows else None}


async def run_rehearsal(data_dir: Path, sky_dir: Path) -> dict:
    database = bind(data_dir)
    async with database.get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        report = await migrate_in(db, data_dir, sky_dir)
        report["history_scope"] = await history_scope(db, sky_dir)
        await (db.commit() if report["ok"] else db.rollback())
    return report


async def run_history(work_dir: Path, data_dir: Path, sky_dir: Path) -> dict:
    """在持久副本上补写主窗口旧星云开始之前的私聊；完成后导出迁入包并演练迁入。"""
    database = bind(data_dir)
    from narrative import bundle, digest
    from narrative.works import NEBULA

    report: dict = {"work_dir": str(work_dir)}
    before_path = work_dir / "before-history.json"
    async with database.get_db() as db:
        if not before_path.is_file():
            await db.execute("BEGIN IMMEDIATE")
            migration = await migrate_in(db, data_dir, sky_dir)
            if not migration["ok"]:
                await db.rollback()
                return {**report, "ok": False, "stage": "migrate", "migration": migration}
            await db.commit()
            before_path.write_text(json.dumps(await bundle.snapshot(db, NEBULA), ensure_ascii=False), encoding="utf-8")
        scope = await history_scope(db, sky_dir)
    report["scope"] = scope
    if not scope["room"]:
        return {**report, "ok": False, "stage": "scope", "reason": "找不到旧星云读取的主窗口"}
    result = await digest.continue_history(NEBULA, upper_ts=scope["start_ts"] - 1e-6, rooms={scope["room"]})
    report["history"] = {k: result.get(k) for k in ("decision", "reason", "message", "chunks", "pending_left",
                                                     "failed", "complete")}
    if not result["complete"]:
        return {**report, "ok": False, "stage": "history", "reason": "还有没评估完的原文，或有一段失败；再次运行会接着补写"}
    async with database.get_db() as db:
        exported = await bundle.export_changes(db, NEBULA, json.loads(before_path.read_text(encoding="utf-8")),
                                               state_prefix="history_")
        expected = await bundle.content_view(db, NEBULA)
        runs = [dict(zip(("decision", "title", "start", "end"), r)) for r in await (await db.execute(
            "SELECT decision, chapter_title, source_start_ts, source_end_ts FROM nebula_digest_runs "
            "WHERE mode='history' ORDER BY created_at")).fetchall()]
    bundle_path = work_dir / "history-bundle.json"
    bundle_path.write_text(json.dumps(exported, ensure_ascii=False), encoding="utf-8")
    report["bundle"] = {"path": str(bundle_path),
                        "inserts": {k: len(v) for k, v in exported["inserts"].items()},
                        "updates": {k: len(v) for k, v in exported["updates"].items()},
                        "appended": {k: len(v) for k, v in exported["appended"].items()}}
    report["history_runs"] = runs
    report["roundtrip_same"] = await _roundtrip(work_dir, exported, expected)
    report["ok"] = report["roundtrip_same"]
    return report


async def _roundtrip(work_dir: Path, exported: dict, expected: dict) -> bool:
    """在另一份新副本上走一遍正式切换的迁入，确认结果与补写副本一致。"""
    base = work_dir / "base"
    script = (
        "import asyncio, json, sys; sys.path.insert(0, {scripts!r}); import narrative_cutover as c; "
        "from pathlib import Path; print(json.dumps(asyncio.run(c._roundtrip_child(Path({data!r}), Path({sky!r}), "
        "Path({bundle!r})))))"
    )
    with tempfile.TemporaryDirectory(prefix="narrative-roundtrip-", dir=os.environ.get("TEMP")) as tmp:
        data, sky = copy_data(base / "data", base / "memory-sky-data", Path(tmp))
        bundle_file = Path(tmp) / "bundle.json"
        bundle_file.write_text(json.dumps(exported, ensure_ascii=False), encoding="utf-8")
        out = subprocess.run([sys.executable, "-c", script.format(scripts=str(REPO / "scripts"), data=str(data),
                                                                   sky=str(sky), bundle=str(bundle_file))],
                             capture_output=True, text=True, timeout=600, encoding="utf-8",
                             env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        if out.returncode != 0:
            print(out.stderr, file=sys.stderr)
            return False
        got = json.loads(out.stdout.strip().splitlines()[-1])
    return got == json.loads(json.dumps(expected, ensure_ascii=False, default=str))


async def _roundtrip_child(data_dir: Path, sky_dir: Path, bundle_file: Path) -> dict:
    database = bind(data_dir)
    from narrative import bundle
    from narrative.works import NEBULA

    async with database.get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        migration = await migrate_in(db, data_dir, sky_dir)
        assert migration["ok"], migration
        await bundle.apply(db, NEBULA, json.loads(bundle_file.read_text(encoding="utf-8")))
        await db.commit()
        return json.loads(json.dumps(await bundle.content_view(db, NEBULA), ensure_ascii=False, default=str))


async def run_apply(data_dir: Path, sky_dir: Path, bundle_file: Path | None, enable: bool) -> dict:
    database = bind(data_dir)
    from narrative import bundle as bundle_mod
    from narrative.works import NEBULA

    report: dict = {}
    async with database.get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            report = await migrate_in(db, data_dir, sky_dir)
            if report["ok"] and bundle_file:
                report["bundle"] = await bundle_mod.apply(db, NEBULA, json.loads(bundle_file.read_text(encoding="utf-8")))
        except bundle_mod.BundleConflict as exc:
            report = {**report, "ok": False, "bundle_conflict": str(exc)}
        if report.get("ok"):
            await db.commit()
        else:
            await db.rollback()
    report["migrated"] = bool(report.get("ok"))
    if report["migrated"] and enable:
        report.update(enable_continuation())
        report["ok"] = report["enabled"]
    return report


def enable_continuation() -> dict:
    """迁入已经提交之后才写开启设置；失败不回滚书稿，只报告“已迁入、未启用”并给出续办命令。"""
    import capabilities
    from narrative.works import NEBULA

    try:
        capabilities.set_capability_enabled(NEBULA.capability, True)
    except Exception as exc:  # 设置文件写不进去等：迁入结果保留
        return {"enabled": False, "stage": "enable", "enable_error": f"{type(exc).__name__}: {exc}",
                "message": "已迁入、未启用：开启《记忆星云》自动续写没有成功；排除原因后运行 "
                           "python scripts/narrative_cutover.py --enable-only 只重试开启"}
    return {"enabled": True}


async def migrated(data_dir: Path) -> bool:
    database = bind(data_dir)
    from narrative import legacy, store
    from narrative.works import NEBULA

    async with database.get_db() as db:
        if not await store.table_exists(db, NEBULA.table("digest_state")):
            return False
        return await store.get_state(db, NEBULA, legacy.NEBULA_IMPORTED) is not None


def run_enable_only(data_dir: Path) -> dict:
    if not asyncio.run(migrated(data_dir)):
        return {"ok": False, "migrated": False, "enabled": False,
                "message": "还没有迁入旧星云，不能只开启续写；先运行 --apply"}
    report = {"migrated": True, **enable_continuation()}
    report["ok"] = report["enabled"]
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--history", action="store_true", help="在隔离副本上补写主窗口旧星云开始前的私聊")
    mode.add_argument("--apply", action="store_true", help="在真实数据上迁入（先备份）")
    mode.add_argument("--enable-only", action="store_true", help="已迁入、开启失败时只重试开启新版续写")
    ap.add_argument("--bundle", type=Path, help="--apply 时一并迁入的补写包（--history 导出的 history-bundle.json）")
    ap.add_argument("--enable", action="store_true", help="迁入通过后打开《记忆星云》自动续写")
    ap.add_argument("--data-dir", type=Path, default=LIVE_DATA)
    ap.add_argument("--sky-dir", type=Path, default=LIVE_SKY)
    ap.add_argument("--work-dir", type=Path, default=REHEARSAL, help="--history 的持久副本目录")
    ap.add_argument("--report", type=Path, help="把核对报告另存一份 JSON")
    args = ap.parse_args(argv)
    if not (args.sky_dir / "sky.json").is_file():
        print(f"找不到旧星云数据：{args.sky_dir}", file=sys.stderr)
        return 2
    started = time.time()
    if args.apply or args.enable_only:
        state = old_task_state()
        if state not in SAFE_TASK_STATES:
            print(f"旧计划任务 {OLD_TASK} 的状态是「{state}」：只有确认不存在，或已禁用且没在运行才能切换，"
                  "先停用并等它跑完；查询失败时先排除原因。", file=sys.stderr)
            return 3
        if service_listening():
            print(f"现役服务还在 {LIVE_PORT} 端口运行，先停止服务再切换。", file=sys.stderr)
            return 3
    if args.enable_only:
        report = run_enable_only(args.data_dir)
    elif args.apply:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = REPO / "backups" / f"narrative-cutover-{stamp}"
        backup.mkdir(parents=True)
        sqlite_copy(args.data_dir / "chat.db", backup / "chat.db")
        for name in ("river_navigation.json", "digest_anchor.json", "settings.json"):
            if (args.data_dir / name).is_file():
                shutil.copy2(args.data_dir / name, backup / name)
        shutil.copytree(args.sky_dir, backup / "memory-sky-data")
        print(f"已备份到 {backup}")
        report = asyncio.run(run_apply(args.data_dir, args.sky_dir, args.bundle, args.enable))
        (backup / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    elif args.history:
        work = args.work_dir
        if not (work / "data" / "chat.db").is_file():
            # base 是复制当时的原样，只给迁入演练用；data 是补写用的工作副本。
            work.mkdir(parents=True, exist_ok=True)
            copy_data(args.data_dir, args.sky_dir, work / "base")
            shutil.copytree(work / "base" / "data", work / "data")
            shutil.copytree(work / "base" / "memory-sky-data", work / "memory-sky-data")
            (work / "source.json").write_text(json.dumps({"copied_at": time.time()}), encoding="utf-8")
        report = asyncio.run(run_history(work, work / "data", work / "memory-sky-data"))
    else:
        with tempfile.TemporaryDirectory(prefix="narrative-cutover-", dir=os.environ.get("TEMP")) as tmp:
            data, sky = copy_data(args.data_dir, args.sky_dir, Path(tmp))
            report = asyncio.run(run_rehearsal(data, sky))
    report["mode"] = ("enable-only" if args.enable_only else "apply" if args.apply
                      else "history" if args.history else "rehearsal")
    report["seconds"] = round(time.time() - started, 1)
    text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    if args.report:
        args.report.write_text(text, encoding="utf-8")
    print(text)
    if report.get("migrated") and not report.get("ok"):
        return 4  # 已迁入、未启用
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
