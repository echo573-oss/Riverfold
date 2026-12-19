"""相册文件与记录：只新增原图，移出相册永远不删除本机文件。"""

import residents
import asyncio
import hashlib
import io
import re
import sqlite3
import time
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import date
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

import config

MAX_IMAGE_BYTES = 40 * 1024 * 1024
IMAGE_EXTENSIONS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}
ALBUM_IDS = ("family", *residents.LEGACY_IDS)
_SVG_LEADING_RE = re.compile(r"^(?:\ufeff)?\s*(?:<\?xml\b[^>]*>\s*|<!--[\s\S]*?-->\s*|<!DOCTYPE\s+svg\b[^>]*>\s*)*<svg\b", re.IGNORECASE)


def _looks_like_svg(data: bytes, original_name: str = "") -> bool:
    if not data or b"<svg" not in data[:4096].lower():
        return False
    try:
        head = data[:4096].decode("utf-8", errors="ignore")
    except Exception:
        return False
    if _SVG_LEADING_RE.match(head):
        return True
    return original_name.lower().endswith(".svg") and "<svg" in head.lower()


def _parse_svg_dimensions(svg_text: str) -> tuple[int, int]:
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError:
        return 800, 600
    view_box = (root.attrib.get("viewBox") or root.attrib.get("viewbox") or "").strip()
    if view_box:
        parts = re.split(r"[\s,]+", view_box)
        if len(parts) == 4:
            try:
                vb_w, vb_h = float(parts[2]), float(parts[3])
                if vb_w > 0 and vb_h > 0:
                    return max(1, int(round(vb_w))), max(1, int(round(vb_h)))
            except ValueError:
                pass
    def _num(raw: str) -> float:
        m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)", str(raw or ""))
        return float(m.group(1)) if m else 0.0
    w, h = _num(root.attrib.get("width", "")), _num(root.attrib.get("height", ""))
    if w > 0 and h > 0:
        return max(1, int(round(w))), max(1, int(round(h)))
    return 800, 600


def _sanitize_svg_for_album(data: bytes, *, kind: str = "", title: str = "") -> tuple[bytes, int, int, str, str]:
    try:
        raw_text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("SVG 文件必须是 UTF-8 编码") from exc
    from chat_web_cards import is_interactive_svg, sanitize_interactive_svg
    from future_letters.svg_sanitizer import sanitize_svg_illustration

    interactive = (kind == "svg_interactive") or is_interactive_svg(raw_text)
    if interactive:
        sanitized_svg, parsed_title = sanitize_interactive_svg(raw_text)
        final_kind = kind or "svg_interactive"
        final_title = title.strip()[:160] if title and title.strip() else (parsed_title if parsed_title and parsed_title != "小动画" else "")
    else:
        result = sanitize_svg_illustration(raw_text)
        sanitized_svg = result.sanitized_svg
        final_kind = kind or "svg"
        final_title = title.strip()[:160] if title and title.strip() else ""
    width, height = _parse_svg_dimensions(sanitized_svg)
    return sanitized_svg.encode("utf-8"), width, height, final_kind, final_title


class AlbumStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.images_dir = self.root / "images"
        self.thumbnails_dir = self.root / "thumbnails"
        self.references_dir = self.root / "references"
        for directory in (self.images_dir, self.thumbnails_dir, self.references_dir):
            directory.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "album.sqlite3"
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS photos (
                id TEXT PRIMARY KEY, filename TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL, actor TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT '', prompt TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '', original_name TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
                taken_on TEXT NOT NULL, created_at REAL NOT NULL,
                width INTEGER NOT NULL, height INTEGER NOT NULL, size_bytes INTEGER NOT NULL,
                reference_filename TEXT NOT NULL DEFAULT '', favorite INTEGER NOT NULL DEFAULT 0,
                removed_at REAL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS photos_timeline ON photos(removed_at, taken_on DESC, created_at DESC)")
            if "album_id" not in {row[1] for row in db.execute("PRAGMA table_info(photos)")}:
                db.execute("ALTER TABLE photos ADD COLUMN album_id TEXT NOT NULL DEFAULT 'family'")
                db.execute("""UPDATE photos SET album_id = CASE
                    WHEN source='upload' THEN 'family'
                    WHEN actor='connor' THEN 'connor' ELSE 'aion' END""")
            db.execute("CREATE INDEX IF NOT EXISTS photos_album ON photos(album_id, removed_at)")
            db.execute("""CREATE TABLE IF NOT EXISTS photo_views (
                actor TEXT NOT NULL, photo_id TEXT NOT NULL, viewed_at REAL NOT NULL,
                PRIMARY KEY(actor, photo_id))""")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _date(value):
        try:
            return date.fromisoformat(value).isoformat() if value else date.today().isoformat()
        except (ValueError, TypeError):
            raise ValueError("照片日期格式应为 YYYY-MM-DD")

    @staticmethod
    def _photo(row):
        photo = dict(row)
        photo["favorite"] = bool(photo["favorite"])
        photo["url"] = "/uploads/album/" + photo["filename"]
        photo["thumbnail_url"] = "/api/album/photos/" + photo["id"] + "/thumbnail"
        photo["reference_url"] = ("/api/album/photos/" + photo["id"] + "/reference") if photo["reference_filename"] else ""
        return photo

    def save_photo(self, data: bytes, *, source: str, actor: str = "", kind: str = "",
                   prompt: str = "", model: str = "", original_name: str = "",
                   taken_on: str = "", reference_bytes: bytes | None = None, album_id: str = "",
                   title: str = "") -> dict:
        if source not in ("generated", "upload"):
            raise ValueError("未知照片来源")
        taken_on = self._date(taken_on)
        if source == "generated":
            if actor or not album_id:
                residents.require_actor(actor)
        elif actor not in ("", "user"):
            raise residents.IdentityError()
        album_id = album_id or ("family" if source == "upload" else actor)
        if album_id not in ALBUM_IDS:
            raise ValueError("未知相册分类")
        if not data or len(data) > MAX_IMAGE_BYTES:
            raise ValueError("单张照片不能超过 40 MB，也不能为空")
        thumb_payload: bytes | None = None
        final_title = (title or "").strip()[:160]
        if _looks_like_svg(data, original_name):
            data, width, height, kind, final_title = _sanitize_svg_for_album(data, kind=kind, title=final_title)
            ext = "svg"
        else:
            try:
                with Image.open(io.BytesIO(data)) as image:
                    ext = IMAGE_EXTENSIONS.get(image.format)
                    if not ext:
                        raise ValueError("支持 JPG、PNG、WebP、GIF 和 SVG 图片")
                    if image.width * image.height > 40_000_000:
                        raise ValueError("照片像素过大，请缩小后上传")
                    image.load()
                    thumbnail = ImageOps.exif_transpose(image)
                    width, height = thumbnail.size
                    thumbnail.thumbnail((480, 480), Image.Resampling.LANCZOS)
                    if thumbnail.mode not in ("RGB", "RGBA"):
                        thumbnail = thumbnail.convert("RGB")
                    thumb_bytes = io.BytesIO()
                    thumbnail.save(thumb_bytes, "WEBP", quality=78)
                    thumb_payload = thumb_bytes.getvalue()
            except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
                raise ValueError("无法读取图片，请上传完整的 JPG、PNG、WebP、GIF 或 SVG")

        photo_id = uuid.uuid4().hex
        filename = photo_id + "." + ext
        # 原图保持字节不变（SVG 为安全清洗后的完整矢量源），不经过压缩或覆盖。
        (self.images_dir / filename).write_bytes(data)
        if thumb_payload is not None:
            (self.thumbnails_dir / (photo_id + ".webp")).write_bytes(thumb_payload)
        reference_filename = ""
        if reference_bytes:
            reference_filename = hashlib.sha256(reference_bytes).hexdigest() + ".jpg"
            reference_path = self.references_dir / reference_filename
            if not reference_path.exists():
                reference_path.write_bytes(reference_bytes)
        with self._connect() as db:
            db.execute("""INSERT INTO photos
                (id, filename, source, actor, kind, prompt, model, original_name, title, taken_on,
                 created_at, width, height, size_bytes, reference_filename, album_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (photo_id, filename, source, actor, kind, prompt, model, original_name, final_title,
                 taken_on, time.time(), width, height, len(data), reference_filename, album_id))
        return self.get_photo(photo_id)

    def has_generated_original(self, *, actor: str, original_name: str) -> bool:
        if not original_name:
            return False
        with self._connect() as db:
            row = db.execute(
                "SELECT 1 FROM photos WHERE source='generated' AND actor=? AND original_name=? LIMIT 1",
                (actor, original_name),
            ).fetchone()
        return row is not None

    def get_photo(self, photo_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM photos WHERE id=? AND removed_at IS NULL", (photo_id,)).fetchone()
        return self._photo(row) if row else None

    def list_photos(self, *, offset: int = 0, limit: int = 60, source: str = "",
                    favorite: bool = False, query: str = "", album_id: str = "") -> dict:
        where, values = ["removed_at IS NULL"], []
        if album_id:
            if album_id not in ALBUM_IDS:
                raise ValueError("未知相册分类")
            where.append("album_id=?")
            values.append(album_id)
        if source:
            where.append("source=?")
            values.append(source)
        if favorite:
            where.append("favorite=1")
        if query.strip():
            where.append("(title LIKE ? OR note LIKE ? OR prompt LIKE ? OR original_name LIKE ?)")
            values.extend(["%" + query.strip() + "%"] * 4)
        condition = " AND ".join(where)
        with self._connect() as db:
            total = db.execute("SELECT COUNT(*) FROM photos WHERE " + condition, values).fetchone()[0]
            rows = db.execute("SELECT * FROM photos WHERE " + condition +
                              " ORDER BY taken_on DESC, created_at DESC, id DESC LIMIT ? OFFSET ?",
                              [*values, min(max(limit, 1), 100), max(offset, 0)]).fetchall()
        return {"photos": [self._photo(row) for row in rows], "total": total}

    def update_photo(self, photo_id: str, **changes) -> dict | None:
        allowed = {key: value for key, value in changes.items()
                   if key in ("title", "note", "taken_on", "favorite", "album_id") and value is not None}
        if "album_id" in allowed and allowed["album_id"] not in ALBUM_IDS:
            raise ValueError("未知相册分类")
        if "taken_on" in allowed:
            allowed["taken_on"] = self._date(allowed["taken_on"])
        if allowed:
            with self._connect() as db:
                db.execute("UPDATE photos SET " + ", ".join(key + "=?" for key in allowed) +
                           " WHERE id=? AND removed_at IS NULL", [*allowed.values(), photo_id])
        return self.get_photo(photo_id)

    def move_photos(self, photo_ids: list[str], album_id: str) -> int:
        if album_id not in ALBUM_IDS:
            raise ValueError("未知相册分类")
        # 一次事务只更新分类；原图、其他元数据和各角色的浏览记录不变。
        with self._connect() as db:
            result = db.executemany(
                "UPDATE photos SET album_id=? WHERE id=? AND removed_at IS NULL",
                [(album_id, photo_id) for photo_id in dict.fromkeys(photo_ids)])
            return result.rowcount

    def remove_photo(self, photo_id: str) -> bool:
        # 不执行 unlink，不扫描文件自动补回，不影响聊天和礼物引用的原图。
        with self._connect() as db:
            result = db.execute("UPDATE photos SET removed_at=? WHERE id=? AND removed_at IS NULL",
                                (time.time(), photo_id))
            return result.rowcount > 0

    def random_unseen_photos(self, actor: str, limit: int = 2) -> list[dict]:
        residents.require_actor(actor)
        selected = []
        with self._connect() as db:
            rows = db.execute("""SELECT p.* FROM photos p
                WHERE p.album_id='family' AND p.removed_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM photo_views v WHERE v.actor=? AND v.photo_id=p.id)
                ORDER BY RANDOM()""", (actor,))
            for row in rows:
                if row["filename"].lower().endswith(".svg"):
                    continue
                if not (self.images_dir / row["filename"]).is_file():
                    continue
                selected.append(self._photo(row))
                if len(selected) >= min(max(limit, 1), 2):
                    break
        return selected

    def has_unseen_photos(self, actor: str) -> bool:
        return bool(self.random_unseen_photos(actor, limit=1))

    def get_photo_views(self, photo_id: str) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("SELECT actor, viewed_at FROM photo_views WHERE photo_id=? ORDER BY actor",
                              (photo_id,)).fetchall()
        return [dict(row) for row in rows]

    def mark_viewed(self, actor: str, photo_ids: list[str]) -> None:
        residents.require_actor(actor)
        with self._connect() as db:
            db.executemany("""INSERT OR IGNORE INTO photo_views(actor, photo_id, viewed_at)
                SELECT ?, id, ? FROM photos WHERE id=? AND album_id='family' AND removed_at IS NULL""",
                [(actor, time.time(), photo_id) for photo_id in photo_ids])


@lru_cache(maxsize=4)
def _album_store_for_dir(root: str) -> AlbumStore:
    return AlbumStore(Path(root))


def get_album_store() -> AlbumStore:
    return _album_store_for_dir(str(config.ALBUM_DIR))


async def save_generated_image(data: bytes, *, prompt: str, model: str, actor: str = "",
                               kind: str = "draw", reference_bytes: bytes | None = None) -> str:
    # 无作者的通用插画归家庭，不冒充居民。
    if actor:
        residents.require_actor(actor)
    photo = await asyncio.to_thread(get_album_store().save_photo, data, source="generated",
                                   actor=actor, album_id=actor or "family", kind=kind, prompt=prompt, model=model,
                                   reference_bytes=reference_bytes)
    # 保留现有调用者 /uploads/{filename} 的契约，实际目录独立挂载。
    return "album/" + photo["filename"]


def save_generated_svg(data: bytes, *, actor: str, interactive: bool = False,
                       title: str = "", original_name: str = "") -> dict | None:
    """将聊天生成的 SVG 同步收录进对应角色相册；同一角色同内容哈希自动去重。"""
    residents.require_actor(actor)
    store = get_album_store()
    if original_name and store.has_generated_original(actor=actor, original_name=original_name):
        return None
    return store.save_photo(
        data,
        source="generated",
        actor=actor,
        kind="svg_interactive" if interactive else "svg",
        original_name=original_name,
        title=title,
    )
