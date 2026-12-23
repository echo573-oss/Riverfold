"""备份包中的附件路径及聊天附件覆盖统计。"""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlsplit

CONNOR_DIR = "connor_uploads"
VISITOR_LOUNGE_DB = "visitor-lounge.sqlite3"
_ROUTES = (
    ("/uploads/album/", "album/images"),
    ("/uploads/", "uploads"),
    ("/cr-uploads/", CONNOR_DIR),
    ("/image-anchors/", "image_anchors"),
    ("/songs/", "songs"),
    ("/screenshots/", "screenshots"),
)
_PATH_FIELDS = ("url", "src", "path", "image_url", "audio_url", "thumbnail_url")


def connor_uploads_dir(data_dir: Path, live_data_dir: Path) -> Path:
    """正式目录沿用外部附件位置；独立恢复目录不向正式附件目录写入。"""
    live = live_data_dir.resolve()
    if data_dir.resolve() == live:
        return live.parent.parent / "Connor-Codex" / "uploads"
    return data_dir.resolve() / CONNOR_DIR


def visitor_lounge_db_path(data_dir: Path, live_data_dir: Path) -> Path:
    """正式目录沿用独立会客室库位置；独立恢复与测试目录不碰正式会客室库。"""
    live = live_data_dir.resolve()
    if data_dir.resolve() == live:
        return live.parent.parent / "AionsHome-Visitor-Lounge" / "data" / VISITOR_LOUNGE_DB
    return data_dir.resolve() / VISITOR_LOUNGE_DB


def _attachment_members(value):
    if isinstance(value, list):
        for item in value:
            yield from _attachment_members(item)
    elif isinstance(value, dict):
        for field in _PATH_FIELDS:
            if field in value:
                yield from _attachment_members(value[field])
    elif isinstance(value, str) and value.startswith("/") and not value.startswith("//"):
        try:
            path = unquote(urlsplit(value).path)
        except ValueError:
            return
        for route, folder in _ROUTES:
            if path.startswith(route):
                parts = path[len(route):].split("/")
                if all(part and part not in (".", "..") and not any(c in part for c in "\\:\0")
                       for part in parts):
                    yield route, folder + "/" + "/".join(parts)
                return


def attachment_coverage(db: Path, available: Callable[[str], bool]) -> dict:
    """仅统计聊天附件字段中的去重本站路径，不输出文件名或内容。"""
    refs: set[tuple[str, str]] = set()
    unreadable_rows = 0
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        for table in ("messages", "chatroom_messages"):
            columns = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
            if "attachments" not in columns:
                continue
            for (value,) in con.execute(f"SELECT attachments FROM {table} WHERE attachments NOT IN ('', '[]')"):
                try:
                    refs.update(_attachment_members(json.loads(value)))
                except (TypeError, ValueError, RecursionError):
                    unreadable_rows += 1
    routes: dict[str, dict[str, int]] = {}
    for route, member in sorted(refs):
        counts = routes.setdefault(route, {"present": 0, "missing": 0})
        counts["present" if available(member) else "missing"] += 1
    return {"routes": routes, "unreadable_rows": unreadable_rows}


def coverage_totals(coverage: dict) -> tuple[int, int]:
    return tuple(sum(row[key] for row in coverage["routes"].values())
                 for key in ("present", "missing"))
