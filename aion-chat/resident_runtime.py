"""群聊回复的准入范围与新居民线路：谁在什么场景里能带上哪些上下文、走哪条线路。

原两人在只有原成员的房里沿用原获准范围（跨窗、私聊、全家感知、工具）。房里一旦有新居民，
或发言者本人是新居民，就只开放群聊发言：人格、群聊说明和本房在场期间的记录，不带跨窗与私聊、
感知、工具与联想，模型输出的动作标签也不执行。
"""
from __future__ import annotations

import resident_scenes as scenes
import residents
from residents import IdentityError

# 新居民只走没有本机工作区的接口线路。命令行与本机代理线路能读写工作区文件，逐项授权前一律拒绝；
# 新出现的线路类型也默认拒绝。
API_PROVIDERS = frozenset({
    "siliconflow", "gemini", "vertex", "aipro", "302.ai", "custom_openai", "deepseek", "minimax", "siwc",
})


class RouteError(RuntimeError):
    """线路无效时这位居民本次显式失败，不改用缺省线路，也不影响房里其他人继续回复。"""

    def __init__(self, message="这位居民的线路不可用，请检查线路设置"):
        super().__init__(message)


# 能读本机工作区、自带工具的命令行与本机代理线路。扩员房只开放群聊发言：原两人在那里也不走这类线路。
WORKSPACE_PROVIDERS = frozenset({"codex_cli", "codex", "antigravity_cli", "antigravity_acp", "kiro_acp"})
CLI_ALIAS = "Codex"


def require_scene_route(key: str) -> str:
    """原两人在扩员房里的线路：命令行与本机代理线路显式失败，请主人给这个房间换一条接口线路。"""
    from config import MODELS
    if key == CLI_ALIAS or (MODELS.get(key) or {}).get("provider") in WORKSPACE_PROVIDERS:
        raise RouteError("有其他居民的房间里不走能读本机文件的线路，请给这个房间换一条接口线路")
    return key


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


def _checked(key: str) -> str:
    from config import MODELS, is_model_deprecated
    key = (key or "").strip()
    cfg = MODELS.get(key)
    if not key or cfg is None or is_model_deprecated(key) or cfg.get("provider") not in API_PROVIDERS:
        raise RouteError()
    return key


def resident_route(roster, actor: str) -> str:
    """房间覆盖优先于居民自己的线路绑定；任一处无效都显式失败。"""
    record = _record(actor)
    return _checked(roster.stint(actor).model or record.route)


def binding_route(actor: str) -> str:
    """不在某个房间里的调用（如整理记忆）用居民自己的线路绑定；无效即显式失败。"""
    return _checked(_record(actor).route)
