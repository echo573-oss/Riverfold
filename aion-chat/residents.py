"""居民目录与存量协议适配。名字只用于显示；注册、在住和入口准入是三件事。"""
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4


class IdentityError(ValueError):
    def __init__(self, message="身份或场景不受支持"):
        super().__init__(message)


# 唯一保留旧标识和旧字段含义的适配边界。新居民不分配这些槽位。
PRIMARY, COMPANION = "aion", "connor"
LEGACY_IDS = (PRIMARY, COMPANION)
SENTINEL_KEYS = {PRIMARY: "main_ai", COMPANION: "second_ai"}


@dataclass(frozen=True)
class Resident:
    """目录只描述数据：稳定 ID、显示名、在住与否、人格原文和聊天线路绑定。

    旧两人的人格与线路仍读原配置（具名兼容绑定），这里的 persona/route 只对新居民生效。
    """
    name: str
    id: str = field(default_factory=lambda: str(uuid4()))
    active: bool = True
    persona: str = ""
    route: str = ""

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name.strip() or type(self.active) is not bool:
            raise IdentityError()
        if not isinstance(self.id, str) or (self.id not in LEGACY_IDS and not _uuid(self.id)):
            raise IdentityError()
        if not isinstance(self.persona, str) or not isinstance(self.route, str):
            raise IdentityError()


def _uuid(value: str) -> bool:
    try:
        parsed = UUID(value)
        return parsed.int != 0 and str(parsed) == value
    except ValueError:
        return False


class Directory:
    def __init__(self, residents):
        self._records = {}
        for resident in residents:
            if resident.id in self._records:
                raise IdentityError()
            self._records[resident.id] = resident

    def history(self, key: str) -> Resident:
        if not isinstance(key, str) or key not in self._records:
            raise IdentityError()
        return self._records[key]

    def require(self, key: str) -> str:
        if not self.history(key).active:
            raise IdentityError()
        return key

    def active(self) -> tuple[Resident, ...]:
        """在住的居民（含原两人），按登记顺序。"""
        return tuple(r for r in self._records.values() if r.active)


# 存量默认名仅供原配置缺失时显示，不参与身份校验。
_BUILTIN = (Resident("AI", PRIMARY), Resident("第二AI", COMPANION))
# 新居民只登记在数据目录的这份文件里；文件不存在时只有原有两位。
DIRECTORY_FILE = "residents.json"
_ENTRY_FIELDS = {"id", "name", "active", "persona", "route"}


def load_directory(path) -> Directory:
    """读取登记文件：内置原有两位，再加文件里的居民。任何一条无效都整份拒绝，不挑着收。"""
    records = list(_BUILTIN)
    path = Path(path)
    if path.exists():
        payload = json.loads(path.read_text(encoding="utf-8"))
        entries = payload.get("residents") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            raise IdentityError("居民登记文件格式无效")
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) - _ENTRY_FIELDS or entry.get("id") in LEGACY_IDS:
                raise IdentityError("居民登记文件格式无效")
            records.append(Resident(entry.get("name"), entry.get("id"), entry.get("active", True),
                                    entry.get("persona", ""), entry.get("route", "")))
    return Directory(records)


def _registered_directory() -> Directory:
    import config
    path = Path(config.DATA_DIR) / DIRECTORY_FILE
    try:
        return load_directory(path)
    except (IdentityError, OSError, ValueError) as exc:
        # 登记文件坏了只停用新居民：引用他们的房间会在成员核对时拒绝，原有两位照常。
        logging.getLogger(__name__).error("居民登记文件无效，只启用原有两位：%s", type(exc).__name__)
        return Directory(_BUILTIN)


def reload_directory() -> Directory:
    """重新读取登记文件（启动时与测试里模拟重启用）。"""
    global DIRECTORY
    DIRECTORY = _registered_directory()
    return DIRECTORY


DIRECTORY = _registered_directory()


def other(actor: str) -> str:
    require_actor(actor)
    return require_actor(next(key for key in LEGACY_IDS if key != actor))


def legacy_directory(names):
    _, primary, companion = names
    return Directory([Resident(primary, PRIMARY), Resident(companion, COMPANION)])


def require_actor(key: str) -> str:
    """首批只开放原有两个槽位；不依赖可变的展示配置。"""
    DIRECTORY.require(key)
    if key not in LEGACY_IDS:
        raise IdentityError()
    return key


def private_author(role: str) -> str:
    if role == "assistant":
        return require_actor(PRIMARY)
    if role in ("user", "system"):
        return role
    raise IdentityError()


def private_reply_actor(message: dict) -> str:
    """旧私聊角色只代表原主槽。同步层的显式发送者必须已登记且不能借用另一个旧槽。"""
    if message.get("role") != "assistant":
        raise IdentityError()
    expected = private_author(message["role"])
    actor = DIRECTORY.require(message.get("sender", expected))
    if actor in LEGACY_IDS and actor != expected:
        raise IdentityError()
    return actor


def display_name(key: str, configured: dict | None = None) -> str:
    """显示名：configured 里有的（原两人与主人读原配置）照用；其余登记过的居民（含已停用）
    按目录显示名；未知标识原样返回。"""
    if configured and key in configured:
        return configured[key]
    try:
        return DIRECTORY.history(key).name
    except IdentityError:
        return key


def stream_prefix(actor: str) -> str:
    """流式事件名前缀：旧客户端只认原两个槽位的 aion_/connor_ 事件，其余居民用通用名并带 sender。"""
    DIRECTORY.require(actor)
    return actor if actor in LEGACY_IDS else "resident"


def message_id(actor: str, now: float) -> str:
    """回复消息 ID：旧两人沿用原格式；其余居民带随机后缀，首字母相同也不会撞号。"""
    DIRECTORY.require(actor)
    if actor in LEGACY_IDS:
        return f"cm_{int(now * 1000)}_{actor[:1]}"
    return f"cm_{int(now * 1000)}_r{uuid4().hex[:12]}"


def is_self(sender: str, actor: str) -> bool:
    """时间线里的这条发言是否出自 actor 本人；旧私聊的 assistant 只代表原主槽。"""
    return sender == actor or (sender == "assistant" and actor == PRIMARY)


# 旧两人的人格来源是具名兼容绑定：原主槽读世界书（含系统提示与本机个性化指令），
# 原第二槽读聊天室配置的人设。新居民只读自己登记的人格原文。
WORLDBOOK_PERSONA, CHATROOM_PERSONA, DIRECTORY_PERSONA = "worldbook", "chatroom_config", "directory"
_PERSONA_SOURCES = {PRIMARY: WORLDBOOK_PERSONA, COMPANION: CHATROOM_PERSONA}


def persona_source(actor: str) -> str:
    DIRECTORY.require(actor)
    return _PERSONA_SOURCES.get(actor, DIRECTORY_PERSONA)


def persona_text(actor: str) -> str:
    """新居民登记的人格原文；旧两人不走这里。"""
    if persona_source(actor) != DIRECTORY_PERSONA:
        raise IdentityError()
    return DIRECTORY.history(actor).persona


def voice_actor(sender: str) -> str:
    if sender in ("assistant", "ai"):
        return require_actor(PRIMARY)
    return require_actor(sender)


def schedule_actor(origin: str) -> str:
    # 主人建立的日程沿用旧主私聊的提醒线路，不改作者。
    return require_actor(PRIMARY if origin == "user" else origin)

