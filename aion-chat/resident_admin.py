"""居民登记的管理写口：新增、改名、改人格与线路、停用与重新启用。

登记文件仍是 residents.json（格式与字段不变，读取与校验仍归 residents.load_directory）。这里只负责：
- 新居民的稳定 ID 由服务端生成（规范 UUID），之后改名、换头像、换线路都不改 ID；
- 一次只改一位居民，在进程锁里重读文件、按版本号核对、整份校验后原子替换，再刷新目录；
- 登记文件读不出或校验不过时拒绝写入，不覆盖原文件；
- 不提供删除：停用只是不再发言与开单聊，聊天记录、记忆和身份都留在原处。

线路只从已登记、未停用、通过陪伴隔离核验的线路里选（与回复时同一套核对 resident_runtime.require_companion_route）；
隐藏、废弃及未审计的编码代理线路不出现在可选列表里，也存不进去。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import uuid
from contextlib import aclosing
from pathlib import Path

import config
import resident_runtime
import residents

# 归巢 v2 与按月归档遇到新居民的房间和记忆会整包拒绝；兼容专项合流前，新居民只能先登记为停用。
# 由部署方显式设成 1 才允许启用（隔离验证与测试里设置），页面不提供这个开关。
ADMISSION_ENV = "AIONSHOME_RESIDENT_ADMISSION"
NAME_MAX = 24
PERSONA_MAX = 20000
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_LOCK = threading.RLock()


def auto_direct_room_title(name: str) -> str:
    """新居民单聊房的自动标题格式（与前端建房一致）。"""
    return f"和 {name} 私聊"


class AdminError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def admission_open() -> bool:
    return os.environ.get(ADMISSION_ENV, "").strip() == "1"


def _path() -> Path:
    return Path(config.DATA_DIR) / residents.DIRECTORY_FILE


def revision(entry: dict) -> str:
    """一位居民登记内容的版本号：内容变了它就变，用来拦住两处同时修改同一位居民。"""
    canonical = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _read() -> tuple[dict, list[dict]]:
    """原样读出登记文件（文件不存在时为空）；读不出或校验不过就拒绝，管理写口不碰坏文件。"""
    with _LOCK:
        path = _path()
        if not path.exists():
            return {}, []
        try:
            residents.load_directory(path)
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (residents.IdentityError, OSError, ValueError):
            raise AdminError("居民登记文件读不出来，先恢复备份或手动修好后再改", 409)
        return payload, [dict(entry) for entry in payload["residents"]]


def _write(payload: dict, entries: list[dict]) -> None:
    """整份校验后原子替换：先写同目录临时文件并落盘，用正式读取逻辑再读一遍，通过了才替换。"""
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({**payload, "residents": entries}, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        residents.load_directory(tmp)
        os.replace(tmp, path)
    except residents.IdentityError:
        raise AdminError("登记内容没有通过校验，没有保存")
    finally:
        tmp.unlink(missing_ok=True)
    residents.reload_directory()


def _reserved_names() -> set[str]:
    """主人与原两人的显示名：点名按名字分辨，新居民不能与他们重名。"""
    try:
        from chatroom import get_chatroom_names
        names = get_chatroom_names()
    except Exception:
        names = ()
    return {_fold(name) for name in names if name}


def _fold(name: str) -> str:
    return re.sub(r"\s+", "", str(name or "")).casefold()


def _clean_name(value, entries: list[dict], own_id: str | None) -> str:
    name = str(value if isinstance(value, str) else "").strip()
    if not name or _CONTROL.search(name):
        raise AdminError("请填写名字")
    if len(name) > NAME_MAX:
        raise AdminError(f"名字最多 {NAME_MAX} 个字")
    taken = {_fold(e.get("name")) for e in entries if e.get("id") != own_id} | _reserved_names()
    if _fold(name) in taken:
        raise AdminError("已经有人叫这个名字了，换一个吧（群聊里按名字点名）")
    return name


def _clean_persona(value) -> str:
    if not isinstance(value, str):
        raise AdminError("人格设定格式不对")
    persona = value.strip()
    if len(persona) > PERSONA_MAX:
        raise AdminError(f"人格设定最多 {PERSONA_MAX} 字")
    return persona


def _clean_route(value) -> str:
    """空串表示还没选；选了的必须是现在可用的隔离陪伴线路，存它实际执行的键。"""
    if not isinstance(value, str):
        raise AdminError("线路格式不对")
    if not value.strip():
        return ""
    try:
        return resident_runtime.require_companion_route(value.strip())
    except resident_runtime.RouteError:
        raise AdminError(route_status(value)["message"])


def route_status(route: str) -> dict:
    """线路此刻能不能用（只看登记与隔离陪伴白名单，不联网）；不可用时给出原因。"""
    from config import MODELS, registered_model_key
    if not route:
        return {"ok": False, "message": "还没选聊天线路"}
    resolved = registered_model_key(route)
    if resolved is None:
        return {"ok": False, "message": "这条线路已不在模型列表里，请换一条"}
    if (MODELS.get(resolved) or {}).get("provider") not in resident_runtime.COMPANION_PROVIDERS:
        return {"ok": False, "message": "这条线路未通过隔离陪伴核验，居民不能用"}
    return {"ok": True, "message": "线路可用"}


def compatible_routes() -> list[dict]:
    """居民可以选的线路：已登记、未停用、不隐藏且通过陪伴隔离核验的线路。只给名字和来源，不给地址与密钥。"""
    rows = []
    for key, cfg in config.iter_visible_models():
        if cfg.get("provider") in resident_runtime.COMPANION_PROVIDERS:
            rows.append({"key": key, "group": cfg.get("route_name") or "", "custom": cfg.get("provider") == "custom_openai"})
    return rows


def _check_admission(active: bool, entry: dict) -> None:
    if not active:
        return
    if not admission_open():
        raise AdminError("紧急归巢还不支持新居民，支持之前只能先登记、暂不入住", 409)
    status = route_status(entry.get("route", ""))
    if not status["ok"]:
        raise AdminError(f"入住前先选一条能用的线路：{status['message']}")


def _find(entries: list[dict], resident_id: str) -> dict:
    for entry in entries:
        if entry.get("id") == resident_id:
            return entry
    raise AdminError("找不到这位居民", 404)


def create(*, name, persona="", route="", active=False) -> dict:
    with _LOCK:
        payload, entries = _read()
        entry = {"id": str(uuid.uuid4()), "name": _clean_name(name, entries, None),
                 "active": bool(active), "persona": _clean_persona(persona), "route": _clean_route(route)}
        _check_admission(entry["active"], entry)
        _write(payload, [*entries, entry])
        return entry


def apply_update(resident_id: str, *, expected: str, changes: dict) -> tuple[dict, dict]:
    """改一位居民并返回修改前后的登记项；expected 是页面读到时的版本号，期间别处改过就拒绝，不覆盖。"""
    if resident_id in residents.LEGACY_IDS:
        raise AdminError("这里只管理新居民", 403)
    with _LOCK:
        payload, entries = _read()
        current = _find(entries, resident_id)
        if revision(current) != expected:
            raise AdminError("这位居民刚在别处改过，请刷新后再改", 409)
        entry = dict(current)
        if "name" in changes:
            entry["name"] = _clean_name(changes["name"], entries, resident_id)
        if "persona" in changes:
            entry["persona"] = _clean_persona(changes["persona"])
        if "route" in changes:
            entry["route"] = _clean_route(changes["route"])
        if "active" in changes:
            entry["active"] = bool(changes["active"])
        # 从停用改成在住要过入住闸；在住时不能把线路换成空的（选了的线路已由 _clean_route 核过）；停用随时可以。
        if entry.get("active", True) and not current.get("active", True):
            _check_admission(True, entry)
        elif entry.get("active", True) and "route" in changes and not entry["route"]:
            raise AdminError("在住的居民不能没有线路，先停用再清空")
        if entry == current:
            return dict(current), entry
        _write(payload, [entry if e is current else e for e in entries])
        return dict(current), entry


def update(resident_id: str, *, expected: str, changes: dict) -> dict:
    """改一位居民；expected 是页面读到时的版本号，期间别处改过就拒绝，不覆盖。"""
    return apply_update(resident_id, expected=expected, changes=changes)[1]


async def sync_direct_room_titles(resident_id: str, old_name: str, new_name: str) -> list[dict]:
    """居民改名后同步仍使用自动标题的私聊房标题；用户自定义标题保持原样。

    不改动表结构，以精确匹配自动标题模板“和 <旧名> 私聊”作为最小兼容判据；无论该居民此刻在住还是停用都适用。
    """
    if resident_id in residents.LEGACY_IDS or not old_name or not new_name or old_name == new_name:
        return []
    old_title = auto_direct_room_title(old_name)
    new_title = auto_direct_room_title(new_name)
    from database import get_db
    import resident_scenes as scenes
    updated: list[dict] = []
    async with get_db() as db:
        if not await scenes.has_members(db):
            return updated
        await db.execute("BEGIN IMMEDIATE")
        try:
            rows = await (await db.execute(
                "SELECT r.id FROM chatroom_rooms r "
                "WHERE r.type = ? AND r.title = ? "
                "AND EXISTS (SELECT 1 FROM chatroom_members dm "
                "WHERE dm.room_id = r.id AND dm.member_id = ? AND dm.left_seq IS NULL)",
                (scenes.DIRECT, old_title, resident_id),
            )).fetchall()
            for (room_id,) in rows:
                await db.execute("UPDATE chatroom_rooms SET title = ? WHERE id = ?", (new_title, room_id))
                updated.append({"id": room_id, "title": new_title})
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
    return updated


async def room_counts() -> dict[str, dict[str, int]]:
    """每位新居民现在所在的群聊与单聊数（停用不退房，房间与记录都保留）。"""
    from database import get_db
    import resident_scenes as scenes
    counts: dict[str, dict[str, int]] = {}
    marks = ",".join("?" for _ in scenes.SCENE_BASE)
    async with get_db() as db:
        if not await scenes.has_members(db):
            return counts
        rows = await (await db.execute(
            "SELECT m.member_id, r.type, COUNT(*) FROM chatroom_members m JOIN chatroom_rooms r ON r.id=m.room_id "
            f"WHERE m.left_seq IS NULL AND m.member_id NOT IN ({marks}) GROUP BY m.member_id, r.type",
            scenes.SCENE_BASE)).fetchall()
    for member, kind, total in rows:
        bucket = counts.setdefault(member, {"group": 0, "direct": 0})
        bucket["direct" if kind == scenes.DIRECT else "group"] += int(total)
    return counts


async def overview() -> dict:
    payload, entries = await asyncio.to_thread(_read)
    counts = await room_counts()
    import themes
    rows = []
    for entry in entries:
        rows.append({
            **{key: entry.get(key, default) for key, default in
               (("id", ""), ("name", ""), ("active", True), ("persona", ""), ("route", ""))},
            "revision": revision(entry),
            "route_status": route_status(entry.get("route", "")),
            "rooms": counts.get(entry["id"], {"group": 0, "direct": 0}),
            "avatar_url": await asyncio.to_thread(themes.resident_avatar_url, entry["id"]),
        })
    return {"admission_open": admission_open(), "residents": rows, "routes": compatible_routes(),
            "limits": {"name": NAME_MAX, "persona": PERSONA_MAX}}


# ── 线路连通测试 ──────────────────────────────────
_TEST_TIMEOUT = 30
# 各家线路出错时以“[某某错误]”开头的一段文字代替回复（见 ai_providers）。
_ERROR_TEXT = re.compile(r"^\[[^\]\n]{0,16}错误")
_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{6,}"),
    re.compile(r"(?i)((?:api[_-]?)?key|token|authorization|secret)([\"']?\s*[=:]\s*[\"']?)[^\s&\"',;}\]]+"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{10,}"),
)


def _secrets() -> set[str]:
    found = set()
    for key, value in (config.SETTINGS or {}).items():
        if isinstance(value, str) and len(value) >= 6 and re.search(r"(?i)key|token|cookie|music_u|secret", key):
            found.add(value)
    for provider in resident_runtime.API_PROVIDERS:
        try:
            value = config.get_key(provider)
        except Exception:
            value = None
        if isinstance(value, str) and len(value) >= 6:
            found.add(value)
    for cfg in config.MODELS.values():
        value = cfg.get("api_key") if isinstance(cfg, dict) else None
        if isinstance(value, str) and len(value) >= 6:
            found.add(value)
    for route in config.SETTINGS.get("custom_model_routes") or []:
        value = route.get("api_key") if isinstance(route, dict) else None
        if isinstance(value, str) and len(value) >= 6:
            found.add(value)
    return found


def redact(text: str, limit: int = 200) -> str:
    """出错原文里可能带着地址参数或请求头里的密钥：已知密钥整串替换，其余常见写法按格式遮住。"""
    text = str(text or "")
    for secret in sorted(_secrets(), key=len, reverse=True):
        text = text.replace(secret, "****")
    text = _SECRET_PATTERNS[0].sub(lambda m: f"{m.group(1)} ****", text)
    text = _SECRET_PATTERNS[1].sub(lambda m: f"{m.group(1)}{m.group(2)}****", text)
    for pattern in _SECRET_PATTERNS[2:]:
        text = pattern.sub("****", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


async def test_route(route: str) -> dict:
    """用一句极短的话试一次这条线路：只走居民能用的隔离陪伴线路，不带设备感知、不写聊天记录、不复用热会话。"""
    status = route_status(route.strip() if isinstance(route, str) else "")
    if not status["ok"]:
        return {"ok": False, "message": status["message"]}
    key = resident_runtime.require_companion_route(route.strip())
    from ai_providers import CLI_STATUS_PREFIX, stream_ai
    started = time.monotonic()
    prompt = [{"role": "user", "content": "这是一次线路连通测试，请只回复一个字：好"}]
    meta: dict = {"_isolated_companion": True, "_ephemeral_session": True}

    async def first_text() -> str:
        async with aclosing(stream_ai(prompt, key, meta=meta, max_tokens=16, include_device_context=False,
                                      request_timeout=_TEST_TIMEOUT)) as source:
            async for chunk in source:
                if meta.get("provider_error"):
                    break
                if not isinstance(chunk, str) or chunk.startswith(CLI_STATUS_PREFIX):
                    continue
                if chunk.strip():
                    return chunk
        return ""

    try:
        text = await asyncio.wait_for(first_text(), _TEST_TIMEOUT + 5)
    except asyncio.TimeoutError:
        return {"ok": False, "message": f"等了 {_TEST_TIMEOUT} 秒没有回应，请检查网络或这条线路的服务"}
    except Exception as exc:
        print(f"[RESIDENT_ADMIN] 线路测试失败：{type(exc).__name__}")
        return {"ok": False, "message": f"线路出错：{redact(str(exc) or type(exc).__name__)}"}
    elapsed = int((time.monotonic() - started) * 1000)
    stripped = text.strip()
    if meta.get("provider_error"):
        return {"ok": False, "message": f"线路出错：{redact(meta['provider_error'])}"}
    if _ERROR_TEXT.match(stripped):
        return {"ok": False, "message": f"线路出错：{redact(stripped)}"}
    if not stripped:
        return {"ok": True, "message": f"线路通了（{elapsed} 毫秒），但模型这次没有回文字"}
    return {"ok": True, "message": f"线路通了，{elapsed} 毫秒收到回复"}
