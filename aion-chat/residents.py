"""居民目录与存量协议适配。名字只用于显示；注册、在住和入口准入是三件事。"""
from dataclasses import dataclass, field
from uuid import UUID, uuid4


class IdentityError(ValueError):
    def __init__(self, message="身份或场景不受支持"):
        super().__init__(message)


# 唯一保留旧标识和旧字段含义的适配边界。新居民不分配这些槽位。
PRIMARY, COMPANION = "aion", "connor"
LEGACY_IDS = (PRIMARY, COMPANION)
COVERAGE = {PRIMARY: "main", COMPANION: "second"}
SENTINEL_KEYS = {PRIMARY: "main_ai", COMPANION: "second_ai"}


@dataclass(frozen=True)
class Resident:
    name: str
    id: str = field(default_factory=lambda: str(uuid4()))
    active: bool = True

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name.strip() or type(self.active) is not bool:
            raise IdentityError()
        if not isinstance(self.id, str) or (self.id not in LEGACY_IDS and not _uuid(self.id)):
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


# 存量默认名仅供原配置缺失时显示，不参与身份校验。
DIRECTORY = Directory([Resident("AI", PRIMARY), Resident("第二AI", COMPANION)])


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
# 原第二槽读聊天室配置的人设。新居民没有这类绑定。
WORLDBOOK_PERSONA, CHATROOM_PERSONA = "worldbook", "chatroom_config"
_PERSONA_SOURCES = {PRIMARY: WORLDBOOK_PERSONA, COMPANION: CHATROOM_PERSONA}


def persona_source(actor: str) -> str:
    DIRECTORY.require(actor)
    return _PERSONA_SOURCES.get(actor, "")


def voice_actor(sender: str) -> str:
    if sender in ("assistant", "ai"):
        return require_actor(PRIMARY)
    return require_actor(sender)


def coverage_key(actor: str) -> str:
    return COVERAGE[require_actor(actor)]


def schedule_actor(origin: str) -> str:
    # 主人建立的日程沿用旧主私聊的提醒线路，不改作者。
    return require_actor(PRIMARY if origin == "user" else origin)


def require_coverage(owner: str) -> str:
    for key, value in COVERAGE.items():
        if owner == value:
            return coverage_key(key)
    raise IdentityError()
