"""两部作品接到真实运行环境的地方：作者身份与人设、模型线路、记忆整理锚点。

《河》跟随岚这次记忆整理所用的模型；《记忆星云》每次调用时读取 Lumi 的全局默认聊天线路，
换线后下一次续写自然生效，不读窗口单独选的模型。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from narrative.works import NEBULA, RIVER, NarrativeWork

NEBULA_ANCHOR_KEY = "connor_unified"


def _flatten_messages_for_single_prompt(messages: list[dict[str, Any]]) -> str:
    """兼容仅接受单条 prompt 的旧调用方/测试替身：将多轮探索消息平铺为连贯续问文本。"""
    if not messages:
        return ""
    if len(messages) == 1:
        return str(messages[0].get("content") or "")
    parts = [str(messages[0].get("content") or "")]
    for msg in messages[1:]:
        role = str(msg.get("role") or "user")
        label = "【你刚才的查询请求】" if role == "assistant" else "【系统返回的查询结果与提示】"
        parts.append(f"{label}\n{str(msg.get('content') or '')}")
    return "\n\n".join(parts)


@dataclass
class Runtime:
    ai_name: str
    user_name: str
    persona_block: str
    model_label: str
    call: Callable[[str], Awaitable[str]]
    call_messages: Callable[[list[dict[str, Any]]], Awaitable[str]] | None = None

    async def invoke(self, messages: list[dict[str, Any]]) -> str:
        """首轮沿用单 prompt 调用以保持零额外开销与既有契约；多轮探索优先走原生 messages 列表。"""
        if len(messages) == 1 and str(messages[0].get("role") or "user") == "user":
            return await self.call(str(messages[0].get("content") or ""))
        if self.call_messages is not None:
            return await self.call_messages(list(messages))
        return await self.call(_flatten_messages_for_single_prompt(messages))


def _worldbook_persona(wb: dict) -> tuple[str, str, str]:
    user_name = wb.get("user_name", "用户")
    ai_name = wb.get("ai_name", "AI")
    block = ""
    if wb.get("ai_persona"):
        block += f"[{ai_name}的人设]\n{wb['ai_persona']}\n\n"
    if wb.get("user_persona"):
        block += f"[{user_name}的人设]\n{wb['user_persona']}\n\n"
    return ai_name, user_name, block


async def _river_active_model() -> str:
    from config import DEFAULT_MODEL

    try:
        from memory import _get_active_model_and_conv

        model_key, _ = await _get_active_model_and_conv()
        return model_key or DEFAULT_MODEL
    except Exception:
        return DEFAULT_MODEL


async def river_runtime(*, model_key: str | None = None, ai_name: str | None = None,
                        user_name: str | None = None, persona_block: str | None = None) -> Runtime:
    from config import DEFAULT_MODEL, load_worldbook

    if ai_name is None or user_name is None or persona_block is None:
        wb_ai, wb_user, wb_block = _worldbook_persona(load_worldbook())
        ai_name = wb_ai if ai_name is None else ai_name
        user_name = wb_user if user_name is None else user_name
        persona_block = wb_block if persona_block is None else persona_block
    chosen = model_key or await _river_active_model() or DEFAULT_MODEL

    async def call(prompt: str) -> str:
        from ai_providers import simple_ai_call

        return await simple_ai_call([{"role": "user", "content": prompt}], chosen, trace_label=RIVER.trace_label)

    async def call_messages(messages: list[dict[str, Any]]) -> str:
        from ai_providers import simple_ai_call

        return await simple_ai_call(messages, chosen, trace_label=RIVER.trace_label)

    return Runtime(ai_name, user_name, persona_block, chosen, call, call_messages=call_messages)


def _nebula_model_label() -> str:
    from chatroom import load_chatroom_config

    return (load_chatroom_config().get("connor_model") or "Codex").strip() or "Codex"


async def nebula_runtime() -> Runtime:
    from chatroom import _read_connor_persona, get_chatroom_names
    from config import load_worldbook

    user_name, _primary_name, lumi_name = get_chatroom_names()
    block = ""
    persona = _read_connor_persona()
    if persona:
        block += f"[{lumi_name}的人设]\n{persona}\n\n"
    wb = load_worldbook()
    if wb.get("user_persona"):
        block += f"[{user_name}的信息]\n{wb['user_persona']}\n\n"

    async def call(prompt: str) -> str:
        from chatroom import simple_connor_cli_call

        # model_key=None：调用时再读全局默认线路，与 Lumi 的记忆整理走同一条调用链。
        return await simple_connor_cli_call(
            prompt, None, trace_label=NEBULA.trace_label, include_device_context=False,
        ) or ""

    async def call_messages(messages: list[dict[str, Any]]) -> str:
        from chatroom import simple_connor_cli_call

        try:
            return await simple_connor_cli_call(
                "",
                None,
                messages=messages,
                trace_label=NEBULA.trace_label,
                include_device_context=False,
            ) or ""
        except TypeError:
            # 兼容单测中未声明 messages 参数的 simple_connor_cli_call 替身
            return await simple_connor_cli_call(
                _flatten_messages_for_single_prompt(messages),
                None,
                trace_label=NEBULA.trace_label,
                include_device_context=False,
            ) or ""

    return Runtime(lumi_name, user_name, block, _nebula_model_label(), call, call_messages=call_messages)


async def runtime_for(work: NarrativeWork) -> Runtime:
    return await (river_runtime() if work.id == RIVER.id else nebula_runtime())


async def digest_anchor(db, work: NarrativeWork) -> float:
    """记忆整理已经推进到的位置；叙事只评估已经整理过的原文。"""
    if work.id == RIVER.id:
        from config import load_digest_anchor

        return float(load_digest_anchor() or 0)
    try:
        row = await (await db.execute(
            "SELECT anchor_ts FROM chatroom_digest_anchors WHERE room_id=?", (NEBULA_ANCHOR_KEY,)
        )).fetchone()
    except Exception:
        return 0.0
    return float(row[0]) if row else 0.0
