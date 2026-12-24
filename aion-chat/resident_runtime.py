"""房间回复的准入范围与新居民线路：谁在什么场景里能带上哪些上下文、走哪条线路。

原两人在只有原成员的房里沿用原获准范围（跨窗、私聊、全家感知、工具）。房里一旦有新居民，
或发言者本人是新居民，就只开放聊天发言（群聊与新居民单聊同一档）：人格、场景说明和本房在场
期间的记录，不带跨窗与别的私聊、感知、工具与联想，模型输出的动作标签也不执行。
"""
from __future__ import annotations

import resident_scenes as scenes
import residents
from residents import IdentityError

# 无本机工作区的 HTTP / 代理接口线路。
API_PROVIDERS = frozenset({
    "siliconflow", "gemini", "vertex", "aipro", "302.ai", "custom_openai", "deepseek", "minimax", "dtmaas", "siwc",
})
# 已完成仓库外独立工作目录、执行前禁原生工具与成员版本热会话隔离验证的陪伴 Harness。
# 隐藏（antigravity_cli）、废弃（gemini_cli）及编码代理线路不列入；新出现的线路类型默认拒绝。
ISOLATED_COMPANION_PROVIDERS = frozenset({
    "codex_cli", "antigravity_acp", "kiro_acp",
})
COMPANION_PROVIDERS = API_PROVIDERS | ISOLATED_COMPANION_PROVIDERS


class RouteError(RuntimeError):
    """线路无效时这位居民本次显式失败，不改用缺省线路，也不影响房里其他人继续回复。"""

    def __init__(self, message="这位居民的线路不可用，请检查线路设置"):
        super().__init__(message)


def require_companion_route(key: str, message: str | None = None) -> str:
    """一条线路实际执行时用哪个键：与模型调用同一套解析（config.registered_model_key：键本身、旧别名、
    去掉推理强度后缀），但不回退到默认线路。只放行已登记、未停用且通过隔离陪伴核验的线路
    （COMPANION_PROVIDERS）；未知、停用、隐藏旧 CLI 与未审计代理线路一律显式失败，不改用别的线路。
    调用方拿返回的键去执行。
    """
    from config import MODELS, registered_model_key
    resolved = registered_model_key(key)
    if resolved is None or (MODELS.get(resolved) or {}).get("provider") not in COMPANION_PROVIDERS:
        raise RouteError(*((message,) if message else ()))
    return resolved


def require_scene_route(key: str) -> str:
    """原两人在扩员房里的线路：和新居民按同一套隔离陪伴标准核对，返回实际执行的键。"""
    return require_companion_route(key, "有其他居民的房间里只走已通过隔离核验的陪伴线路：这条线路不可用或未通过隔离核验，请给这个房间换一条可用线路")


def legacy_scene(roster) -> bool:
    """当前成员（含停用但未离开的）只有主人与原两人；与 resident_scenes.expanded 互为反面。"""
    return all(member in scenes.SCENE_BASE for member in roster.ids)


def full_access(roster, actor: str) -> bool:
    """原两人在只有原成员的房里，沿用原获准共享范围。"""
    return actor in residents.LEGACY_IDS and legacy_scene(roster)


def _record(actor: str):
    if actor in residents.LEGACY_IDS:
        raise IdentityError()
    return residents.DIRECTORY.history(residents.DIRECTORY.require(actor))


def resident_route(roster, actor: str) -> str:
    """房间覆盖优先于居民自己的线路绑定；任一处无效都显式失败。"""
    record = _record(actor)
    return require_companion_route(roster.stint(actor).model or record.route)


def binding_route(actor: str) -> str:
    """不在某个房间里的调用（如整理记忆）用居民自己的线路绑定；无效即显式失败。"""
    return require_companion_route(_record(actor).route)
