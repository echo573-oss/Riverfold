"""通用人格测试窗口自动代聊编排器（自由聊天模式、后台运行、人工接管与日常聊天优先）。

设计边界：
- 完全基于共享核心 persona_lab_core，不依赖具体人格名称或正式聊天表。
- 代聊 Agent 只读本测试窗口对话历史与用户给定的聊天指导，绝不接触被测人格私有记忆或系统设定。
- 代聊 Agent 发言明确标注 source='auto_agent'，绝不记录为真人发言。
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

from ai_providers import CLI_STATUS_PREFIX, StreamActivity, stream_ai
from config import SETTINGS
from database import get_db
from persona_lab_core import (
    lab_dialogue,
    cancel_lab_generation,
    extract_lab_usage,
    get_lab_window,
    get_model_lab_capabilities,
    list_lab_messages,
    record_lab_call_log,
    run_lab_turn_stream,
    sanitize_no_credentials,
)

DEFAULT_AUTO_AGENT_PROMPT = (
    "你是一位自然、真诚的对话者，正在和一个聊天伙伴进行多轮自由对话。"
    "请根据对方的上一条回复和下方的聊天指导，自然地延伸话题、追问、分享看法或自然切入新话题。"
    "直接输出你要发送给对方的下一条消息，不要输出任何旁白、分析、评分、元说明或扮演标签。"
)

_PRIORITY_WAIT_STEP_SECONDS = 0.25
_PRIORITY_MAX_WAIT_SECONDS = 8.0


@dataclass
class _AutoChatRuntime:
    window_id: str
    task: asyncio.Task | None = None
    pause_requested: bool = False
    stop_requested: bool = False
    agent_cancel_event: asyncio.Event | None = None
    candidate_cancel_event: asyncio.Event | None = None
    op_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_runtimes: dict[str, _AutoChatRuntime] = {}


def _get_runtime(window_id: str) -> _AutoChatRuntime:
    rt = _runtimes.get(window_id)
    if rt is None:
        rt = _AutoChatRuntime(window_id=window_id)
        _runtimes[window_id] = rt
    return rt


def _is_daily_chat_busy() -> bool:
    """检查主私聊或聊天室是否有前台日常对话正在生成，确保日常聊天优先。"""
    try:
        from routes import chat as chat_routes
        if getattr(chat_routes, "active_generations", None):
            if any(not ev.is_set() for ev in chat_routes.active_generations.values()):
                return True
    except Exception:
        pass
    try:
        import generation_control
        active = getattr(generation_control, "_active_generations", None)
        if isinstance(active, dict) and active:
            return True
    except Exception:
        pass
    return False


async def _yield_to_daily_chat(rt: _AutoChatRuntime) -> None:
    """若前台正在进行日常聊天，自动代聊短暂礼让等待。"""
    waited = 0.0
    while _is_daily_chat_busy() and waited < _PRIORITY_MAX_WAIT_SECONDS:
        if rt.stop_requested or rt.pause_requested:
            return
        await asyncio.sleep(_PRIORITY_WAIT_STEP_SECONDS)
        waited += _PRIORITY_WAIT_STEP_SECONDS


def normalize_auto_chat_config(
    raw_config: dict[str, Any],
    *,
    fallback_model_key: str = "",
) -> dict[str, Any]:
    cfg = sanitize_no_credentials(raw_config or {})
    agent_model_key = str(cfg.get("agent_model_key") or fallback_model_key or "").strip()
    if not agent_model_key:
        raise ValueError("请选择代聊 Agent 模型")
    caps = get_model_lab_capabilities(agent_model_key)
    if not caps["allowed_in_lab"]:
        raise ValueError(caps["disabled_reason"] or f"代聊模型 {agent_model_key} 不可在测试窗口使用")

    try:
        max_rounds = int(cfg.get("max_rounds") or 5)
    except (TypeError, ValueError):
        raise ValueError("聊天轮数必须是正整数")
    max_rounds = max(1, min(50, max_rounds))

    supports = caps["supports"]
    from reasoning_effort import validate_effort_for_model

    effort = validate_effort_for_model(caps["model_key"], cfg.get("reasoning_effort"))
    if effort["error"]:
        raise ValueError(effort["error"])
    reasoning_effort = effort["effective_effort"]

    temperature = None
    if supports["temperature"] and cfg.get("temperature") not in (None, ""):
        try:
            temperature = max(0.0, min(2.0, float(cfg["temperature"])))
        except (TypeError, ValueError):
            raise ValueError("代聊 temperature 必须是 0 到 2 之间的数字")

    max_tokens = None
    if supports["max_tokens"] and cfg.get("max_tokens") not in (None, ""):
        try:
            max_tokens = max(64, min(16384, int(cfg["max_tokens"])))
        except (TypeError, ValueError):
            raise ValueError("代聊 max_tokens 必须是 64 到 16384 之间的整数")

    return {
        "mode": "free_chat",
        "agent_model_key": caps["model_key"],
        "agent_model_name": caps["name"],
        "agent_provider": caps["provider"],
        "agent_prompt": str(cfg.get("agent_prompt") or "").strip() or DEFAULT_AUTO_AGENT_PROMPT,
        "guidance": str(cfg.get("guidance") or "").strip(),
        "opening_message": str(cfg.get("opening_message") or "").strip(),
        "max_rounds": max_rounds,
        "reasoning_effort": reasoning_effort,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }


async def _persist_auto_state(
    window_id: str,
    *,
    status: str,
    auto_config: dict[str, Any] | None = None,
    auto_state: dict[str, Any] | None = None,
) -> None:
    now = time.time()
    async with get_db() as db:
        if auto_config is not None and auto_state is not None:
            await db.execute(
                """
                UPDATE persona_lab_windows
                SET status=?, auto_chat_config=?, auto_chat_state=?, updated_at=?
                WHERE id=?
                """,
                (
                    status,
                    json.dumps(auto_config, ensure_ascii=False),
                    json.dumps(auto_state, ensure_ascii=False),
                    now,
                    window_id,
                ),
            )
        elif auto_state is not None:
            await db.execute(
                """
                UPDATE persona_lab_windows
                SET status=?, auto_chat_state=?, updated_at=?
                WHERE id=?
                """,
                (status, json.dumps(auto_state, ensure_ascii=False), now, window_id),
            )
        else:
            await db.execute(
                "UPDATE persona_lab_windows SET status=?, updated_at=? WHERE id=?",
                (status, now, window_id),
            )
        await db.commit()


def _build_agent_messages(
    auto_config: dict[str, Any],
    lab_messages: list[dict[str, Any]],
    *,
    round_index: int,
    target_rounds: int,
) -> list[dict[str, str]]:
    """为代聊 Agent 构造完全独立的上下文（仅含指导与本测试窗记录，不含被测人格私有记忆/设定）。"""
    sys_parts = [auto_config.get("agent_prompt") or DEFAULT_AUTO_AGENT_PROMPT]
    guidance = str(auto_config.get("guidance") or "").strip()
    if guidance:
        sys_parts.append(f"[聊天指导 / 希望自然聊到的话题]\n{guidance}")
    sys_parts.append(
        f"[当前进度] 这是第 {round_index}/{target_rounds} 轮自由对话。"
        "请只输出你要发送给对方的下一条自然消息正文。"
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": "\n\n".join(sys_parts)}
    ]

    lab_messages = lab_dialogue(lab_messages)
    if not lab_messages:
        messages.append({
            "role": "user",
            "content": "对话刚刚开始，请根据上面的聊天指导自然地发出第一条开场消息。",
        })
        return messages

    # 角色视角转换：候选模型（assistant）在代聊 Agent 视角下是对方（user）；
    # 之前发给候选模型的用户侧消息在代聊 Agent 视角下是自己（assistant）。
    for msg in lab_messages[-24:]:
        content = str(msg.get("content") or "").strip()
        if not content:
            continue
        if msg.get("role") == "assistant":
            messages.append({"role": "user", "content": content})
        else:
            messages.append({"role": "assistant", "content": content})

    if messages[-1]["role"] != "user":
        messages.append({
            "role": "user",
            "content": "请接着上面的聊天内容自然地说下一句话。",
        })
    return messages


async def _generate_agent_utterance(
    window: dict[str, Any],
    auto_config: dict[str, Any],
    lab_messages: list[dict[str, Any]],
    *,
    round_index: int,
    target_rounds: int,
    cancel_event: asyncio.Event,
) -> tuple[str | None, str, str | None]:
    """调用代聊 Agent 生成下一条模拟用户消息，并单独记录 auto_agent 用量。"""
    agent_messages = _build_agent_messages(
        auto_config,
        lab_messages,
        round_index=round_index,
        target_rounds=target_rounds,
    )
    agent_provider = str(auto_config.get("agent_provider") or "")
    call_meta: dict[str, Any] = {
        "_sandbox_no_tools": True,
        "_source": f"persona_lab_agent:{window['persona_id']}:{window['id']}",
        "_lab_window_id": window["id"],
        "_lab_persona_id": window["persona_id"],
        "_lab_caller_role": "auto_agent",
    }
    if agent_provider in ("codex_cli", "antigravity_cli", "antigravity_acp", "kiro_acp"):
        # 代聊 Agent 拥有自己独立的隔离热会话，与候选模型会话完全分离
        call_meta["_lab_session_key"] = f"plab:{window['persona_id']}:{window['id']}:auto_agent"
    else:
        call_meta["_ephemeral_session"] = True
    if auto_config.get("reasoning_effort"):
        call_meta["reasoning_effort"] = auto_config["reasoning_effort"]
    elif "reasoning_effort" in auto_config:
        call_meta["_reasoning_effort_unset"] = True

    started = time.monotonic()
    parts: list[str] = []
    status = "ok"
    error_text: str | None = None
    try:
        async for chunk in stream_ai(
            agent_messages,
            auto_config["agent_model_key"],
            meta=call_meta,
            temperature=auto_config.get("temperature"),
            max_tokens=auto_config.get("max_tokens"),
            cancel_event=cancel_event,
            include_device_context=False,
        ):
            if cancel_event.is_set():
                status = "cancelled"
                break
            if isinstance(chunk, StreamActivity):
                continue
            if isinstance(chunk, str) and chunk.startswith(CLI_STATUS_PREFIX):
                continue
            if chunk:
                parts.append(str(chunk))
        if cancel_event.is_set():
            status = "cancelled"
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except Exception as exc:
        status = "error"
        error_text = str(exc)

    duration_ms = round((time.monotonic() - started) * 1000)
    text = "".join(parts).strip()
    if status == "ok" and text.startswith("[") and "错误]" in text[:24]:
        status = "error"
        error_text = text
        text = ""
    if status == "ok" and not text:
        status = "error"
        error_text = "代聊 Agent 未返回有效内容"

    usage = extract_lab_usage(call_meta, duration_ms=duration_ms, visible_reply_chars=len(text) if status == "ok" else None)
    await record_lab_call_log(
        window["id"],
        message_id=None,
        caller_role="auto_agent",
        model_key=auto_config["agent_model_key"],
        provider=str(auto_config.get("agent_provider") or ""),
        system_log_id=call_meta.get("system_log_id"),
        usage=usage,
        duration_ms=duration_ms,
        status=status,
        error=error_text,
    )
    return (text if status == "ok" else None), status, error_text


async def _auto_chat_loop(window_id: str, rt: _AutoChatRuntime) -> None:
    window = await get_lab_window(window_id)
    if not window:
        return
    auto_config = dict(window.get("auto_chat_config") or {})
    state = dict(window.get("auto_chat_state") or {})
    completed_rounds = int(state.get("completed_rounds") or 0)
    target_rounds = int(state.get("target_rounds") or auto_config.get("max_rounds") or 1)
    opening_message = str(auto_config.get("opening_message") or "").strip()
    opening_used = bool(state.get("opening_used", False))

    try:
        while completed_rounds < target_rounds:
            if rt.stop_requested:
                state.update({
                    "status": "stopped",
                    "completed_rounds": completed_rounds,
                    "target_rounds": target_rounds,
                    "opening_used": opening_used,
                    "stop_reason": state.get("stop_reason") or "已手动停止",
                    "updated_at": time.time(),
                })
                await _persist_auto_state(window_id, status="stopped", auto_state=state)
                return

            if rt.pause_requested:
                state.update({
                    "status": "paused",
                    "completed_rounds": completed_rounds,
                    "target_rounds": target_rounds,
                    "opening_used": opening_used,
                    "pause_reason": state.get("pause_reason") or "已暂停",
                    "updated_at": time.time(),
                })
                await _persist_auto_state(window_id, status="paused", auto_state=state)
                return

            await _yield_to_daily_chat(rt)
            if rt.stop_requested or rt.pause_requested:
                continue

            current_round = completed_rounds + 1
            existing_msgs = await list_lab_messages(window_id, limit=300)

            # 1. 准备本轮用户侧发言（首轮有开场白且窗口为空时直接原样发送，否则由代聊 Agent 生成）
            user_text: str | None = None
            if opening_message and not opening_used and not existing_msgs:
                user_text = opening_message
                opening_used = True
            else:
                agent_cancel = asyncio.Event()
                rt.agent_cancel_event = agent_cancel
                try:
                    user_text, agent_status, agent_err = await _generate_agent_utterance(
                        window,
                        auto_config,
                        existing_msgs,
                        round_index=current_round,
                        target_rounds=target_rounds,
                        cancel_event=agent_cancel,
                    )
                finally:
                    rt.agent_cancel_event = None

                if rt.stop_requested or agent_status == "cancelled":
                    state.update({
                        "status": "stopped" if rt.stop_requested else "paused",
                        "completed_rounds": completed_rounds,
                        "target_rounds": target_rounds,
                        "opening_used": opening_used,
                        "updated_at": time.time(),
                    })
                    await _persist_auto_state(
                        window_id,
                        status=state["status"],
                        auto_state=state,
                    )
                    return

                if agent_status != "ok" or not user_text:
                    state.update({
                        "status": "error",
                        "completed_rounds": completed_rounds,
                        "target_rounds": target_rounds,
                        "opening_used": opening_used,
                        "last_error": agent_err or "代聊 Agent 生成失败",
                        "updated_at": time.time(),
                    })
                    await _persist_auto_state(window_id, status="error", auto_state=state)
                    return

            # 二次检查：如果刚才代聊生成期间用户点了人工接管或停止，绝不把这条代聊消息发出
            if rt.stop_requested or rt.pause_requested:
                final_status = "stopped" if rt.stop_requested else "paused"
                state.update({
                    "status": final_status,
                    "completed_rounds": completed_rounds,
                    "target_rounds": target_rounds,
                    "opening_used": opening_used,
                    "updated_at": time.time(),
                })
                await _persist_auto_state(window_id, status=final_status, auto_state=state)
                return

            # 2. 发送给候选模型（source 明确标注为 auto_agent，绝不记录为真人发言）
            cand_cancel = asyncio.Event()
            rt.candidate_cancel_event = cand_cancel
            done_event: dict[str, Any] | None = None
            try:
                async for ev in run_lab_turn_stream(
                    window_id,
                    user_text,
                    source="auto_agent",
                    save_user_message=True,
                    external_cancel_event=cand_cancel,
                ):
                    if ev.get("type") == "done":
                        done_event = ev
            finally:
                rt.candidate_cancel_event = None

            if not done_event or done_event.get("status") == "cancelled" or rt.stop_requested:
                state.update({
                    "status": "stopped",
                    "completed_rounds": completed_rounds,
                    "target_rounds": target_rounds,
                    "opening_used": opening_used,
                    "stop_reason": state.get("stop_reason") or "已停止",
                    "updated_at": time.time(),
                })
                await _persist_auto_state(window_id, status="stopped", auto_state=state)
                return

            if done_event.get("status") == "error":
                state.update({
                    "status": "error",
                    "completed_rounds": completed_rounds,
                    "target_rounds": target_rounds,
                    "opening_used": opening_used,
                    "last_error": done_event.get("error") or "候选模型调用失败",
                    "updated_at": time.time(),
                })
                await _persist_auto_state(window_id, status="error", auto_state=state)
                return

            completed_rounds += 1
            state.update({
                "status": "running",
                "completed_rounds": completed_rounds,
                "target_rounds": target_rounds,
                "opening_used": opening_used,
                "last_error": None,
                "updated_at": time.time(),
            })
            await _persist_auto_state(window_id, status="running", auto_state=state)

            # 暂停在当前轮结束后优雅生效
            if rt.pause_requested:
                state.update({
                    "status": "paused",
                    "pause_reason": state.get("pause_reason") or "已在本轮结束后暂停",
                    "updated_at": time.time(),
                })
                await _persist_auto_state(window_id, status="paused", auto_state=state)
                return

        state.update({
            "status": "completed",
            "completed_rounds": completed_rounds,
            "target_rounds": target_rounds,
            "opening_used": opening_used,
            "last_error": None,
            "updated_at": time.time(),
        })
        await _persist_auto_state(window_id, status="completed", auto_state=state)
    except asyncio.CancelledError:
        state.update({
            "status": "stopped",
            "completed_rounds": completed_rounds,
            "target_rounds": target_rounds,
            "opening_used": opening_used,
            "updated_at": time.time(),
        })
        await _persist_auto_state(window_id, status="stopped", auto_state=state)
    except Exception as exc:
        state.update({
            "status": "error",
            "completed_rounds": completed_rounds,
            "target_rounds": target_rounds,
            "opening_used": opening_used,
            "last_error": str(exc),
            "updated_at": time.time(),
        })
        await _persist_auto_state(window_id, status="error", auto_state=state)
    finally:
        if rt.task is asyncio.current_task():
            rt.task = None


async def start_auto_chat(
    window_id: str,
    raw_config: dict[str, Any],
    *,
    append_rounds: bool = False,
) -> dict[str, Any]:
    """启动或追加后台自动代聊（防重复点击，按 window_id 独立锁保护）。"""
    window = await get_lab_window(window_id)
    if not window:
        raise KeyError(f"测试窗口不存在: {window_id}")

    rt = _get_runtime(window_id)
    async with rt.op_lock:
        if rt.task and not rt.task.done():
            raise ValueError("该测试窗口的自动试聊正在运行中，请先暂停或停止")

        fallback_model = str(
            (window.get("config_snapshot") or {}).get("model_key")
            or SETTINGS.get("default_model")
            or ""
        )
        auto_config = normalize_auto_chat_config(raw_config, fallback_model_key=fallback_model)
        prev_state = dict(window.get("auto_chat_state") or {})
        completed = int(prev_state.get("completed_rounds") or 0) if append_rounds else 0
        target = completed + auto_config["max_rounds"] if append_rounds else auto_config["max_rounds"]

        state = {
            "status": "running",
            "completed_rounds": completed,
            "target_rounds": target,
            "opening_used": bool(prev_state.get("opening_used", False)) if append_rounds else False,
            "pause_reason": None,
            "stop_reason": None,
            "last_error": None,
            "started_at": time.time(),
            "updated_at": time.time(),
        }
        rt.pause_requested = False
        rt.stop_requested = False
        await _persist_auto_state(
            window_id,
            status="running",
            auto_config=auto_config,
            auto_state=state,
        )
        rt.task = asyncio.create_task(_auto_chat_loop(window_id, rt))

    return await get_auto_chat_status(window_id)


async def pause_auto_chat(window_id: str, *, reason: str = "已请求暂停，当前轮结束后生效") -> dict[str, Any]:
    window = await get_lab_window(window_id)
    if not window:
        raise KeyError(f"测试窗口不存在: {window_id}")
    rt = _get_runtime(window_id)
    async with rt.op_lock:
        rt.pause_requested = True
        state = dict(window.get("auto_chat_state") or {})
        state["pause_reason"] = reason
        state["updated_at"] = time.time()
        if not rt.task or rt.task.done():
            state["status"] = "paused"
            await _persist_auto_state(window_id, status="paused", auto_state=state)
        else:
            await _persist_auto_state(window_id, status=window["status"], auto_state=state)
    return await get_auto_chat_status(window_id)


async def resume_auto_chat(
    window_id: str,
    *,
    additional_rounds: int | None = None,
) -> dict[str, Any]:
    window = await get_lab_window(window_id)
    if not window:
        raise KeyError(f"测试窗口不存在: {window_id}")
    rt = _get_runtime(window_id)
    async with rt.op_lock:
        if rt.task and not rt.task.done():
            rt.pause_requested = False
            return await get_auto_chat_status(window_id)
        auto_config = dict(window.get("auto_chat_config") or {})
        if not auto_config.get("agent_model_key"):
            raise ValueError("该测试窗口尚未配置自动试聊参数，请先启动一次自动试聊")
        state = dict(window.get("auto_chat_state") or {})
        completed = int(state.get("completed_rounds") or 0)
        target = int(state.get("target_rounds") or auto_config.get("max_rounds") or 1)
        if additional_rounds is not None:
            extra = max(1, min(50, int(additional_rounds)))
            target = max(target, completed) + extra
        elif completed >= target:
            raise ValueError("已完成全部设定轮数，请传入 additional_rounds 追加轮数")

        state.update({
            "status": "running",
            "completed_rounds": completed,
            "target_rounds": target,
            "pause_reason": None,
            "stop_reason": None,
            "last_error": None,
            "updated_at": time.time(),
        })
        rt.pause_requested = False
        rt.stop_requested = False
        await _persist_auto_state(window_id, status="running", auto_state=state)
        rt.task = asyncio.create_task(_auto_chat_loop(window_id, rt))

    return await get_auto_chat_status(window_id)


async def stop_auto_chat(window_id: str, *, reason: str = "已手动停止") -> dict[str, Any]:
    window = await get_lab_window(window_id)
    if not window:
        raise KeyError(f"测试窗口不存在: {window_id}")
    rt = _get_runtime(window_id)
    task_to_wait: asyncio.Task | None = None
    async with rt.op_lock:
        rt.stop_requested = True
        rt.pause_requested = True
        if rt.agent_cancel_event is not None:
            rt.agent_cancel_event.set()
        if rt.candidate_cancel_event is not None:
            rt.candidate_cancel_event.set()
        cancel_lab_generation(window_id)
        task_to_wait = rt.task

    if task_to_wait and not task_to_wait.done():
        try:
            await asyncio.wait_for(asyncio.shield(task_to_wait), timeout=3.0)
        except Exception:
            task_to_wait.cancel()
            try:
                await task_to_wait
            except BaseException:
                pass

    latest = await get_lab_window(window_id)
    if latest and latest["status"] == "running":
        state = dict(latest.get("auto_chat_state") or {})
        state.update({"status": "stopped", "stop_reason": reason, "updated_at": time.time()})
        await _persist_auto_state(window_id, status="stopped", auto_state=state)
    return await get_auto_chat_status(window_id)


async def human_takeover(window_id: str) -> dict[str, Any]:
    """人工接管：真人发消息前立即阻止自动代聊继续产生用户发言，并中断正在进行的主动搜索/二次回复。"""
    rt = _get_runtime(window_id)
    task_to_wait: asyncio.Task | None = None
    async with rt.op_lock:
        rt.pause_requested = True
        # 如果当前正在由代聊 Agent 生成下一条用户发言，立刻中止，绝不让 Agent 与真人同时发言
        if rt.agent_cancel_event is not None:
            rt.agent_cancel_event.set()
        if rt.candidate_cancel_event is not None:
            rt.candidate_cancel_event.set()
        cancel_lab_generation(window_id)
        if rt.task and not rt.task.done():
            task_to_wait = rt.task

    if task_to_wait and not task_to_wait.done():
        try:
            await asyncio.wait_for(asyncio.shield(task_to_wait), timeout=3.0)
        except Exception:
            # 若候选模型本轮仍卡住未收尾，也通知停止避免阻塞真人接管
            if rt.candidate_cancel_event is not None:
                rt.candidate_cancel_event.set()
            cancel_lab_generation(window_id)
            try:
                await asyncio.wait_for(asyncio.shield(task_to_wait), timeout=2.0)
            except Exception:
                pass

    latest = await get_lab_window(window_id)
    if latest and latest["status"] == "running":
        state = dict(latest.get("auto_chat_state") or {})
        state.update({
            "status": "paused",
            "pause_reason": "用户已人工接管对话",
            "updated_at": time.time(),
        })
        await _persist_auto_state(window_id, status="paused", auto_state=state)
    return await get_auto_chat_status(window_id)


async def get_auto_chat_status(window_id: str) -> dict[str, Any]:
    window = await get_lab_window(window_id)
    if not window:
        raise KeyError(f"测试窗口不存在: {window_id}")
    rt = _runtimes.get(window_id)
    is_task_alive = bool(rt and rt.task and not rt.task.done())
    return {
        "window_id": window_id,
        "status": window["status"],
        "is_running": is_task_alive,
        "pause_requested": bool(rt and rt.pause_requested),
        "auto_chat_config": window.get("auto_chat_config") or {},
        "auto_chat_state": window.get("auto_chat_state") or {},
    }


async def stop_all_auto_chats() -> None:
    """服务退出时优雅暂停所有后台自动代聊，保留已完成记录。"""
    active_ids = [wid for wid, rt in list(_runtimes.items()) if rt.task and not rt.task.done()]
    for wid in active_ids:
        try:
            await stop_auto_chat(wid, reason="服务正在关闭，已自动暂停")
        except Exception:
            pass
