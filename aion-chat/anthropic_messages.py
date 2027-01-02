"""302.AI 原生 Messages；不拼人格，不回放其他请求的推理签名。"""
import asyncio
import json
import time
from contextlib import aclosing

import httpx

from config import SETTINGS, get_key
from context_blocks import CTX_PERSONA, CTX_RULES
from http_pool import acquire_http_client
from stream_safety import StreamActivity
from system_logs import logged_ai_call, record_generation_params, record_runtime_info

URL = "https://api.302.ai/v1/messages"


def build_request(messages, cfg, meta, max_tokens):
    from ai_providers import build_multimodal_messages, _chat_effort
    body = dict(model=cfg["model"], stream=True, max_tokens=max_tokens or cfg["max_tokens"])
    if cfg.get("adaptive"):
        body["thinking"] = {"type": "adaptive", "display": "summarized"}
        if meta and (meta.get("_effort_validated") or meta.get("_reasoning_effort_unset")):
            eff_302 = meta.get("reasoning_effort")
        else:
            eff_302 = _chat_effort(meta, native=True)
        if eff_302:
            body["output_config"] = {"effort": eff_302}
    if max_tokens == 0:
        raise ValueError("302.AI 的零输出请求仍会生成正文，未发送")
    mode = SETTINGS.get("fable_cache", "5m") if cfg.get("cache_modes") else None
    if mode is not None:
        if mode not in cfg["cache_modes"]:
            raise ValueError("不支持的缓存策略")
        meta["cache_mode"] = mode
        if mode != "mixed":
            body["cache_control"] = {"type": "ephemeral", "ttl": mode}
    stable_prefix = True
    stable_end = history_end = None
    if meta.get("_native_tools"):
        body["tools"] = meta["_native_tools"]
    turns = body["messages"] = []
    sizes = meta["context_chars"] = {}
    receipts = []
    notices = []
    for src, msg in zip(messages, build_multimodal_messages(messages), strict=True):
        role, content = msg["role"], msg["content"]
        if role not in ("assistant", "user", "system"):
            raise ValueError("不支持的角色")
        parts = content if isinstance(content, list) else [{"type": "text", "text": content}]
        blocks = []
        for part in parts:
            if part["type"] == "text":
                if not part["text"].strip():
                    continue
                group = src.get("_ctx") or role
                sizes[group] = sizes.get(group, 0) + len(part["text"])
                blocks.append(dict(part))
            elif part["type"] == "image_url" and role == "user":
                header, data = part["image_url"]["url"].split(",", 1)
                if header not in ("data:image/jpeg;base64", "data:image/png;base64",
                                  "data:image/webp;base64", "data:image/gif;base64"):
                    raise ValueError("图片格式不支持")
                blocks.append(dict(type="image", source=dict(type="base64", media_type=header[5:-7], data=data)))
            else:
                raise ValueError("不支持的消息块")
        if not blocks:
            continue
        if mode == "mixed":
            # 只标记连续的固定前缀，不把后面的工具、召回或状态算作人格。
            stable_prefix = stable_prefix and role == "system" and src.get("_ctx") in (CTX_PERSONA, CTX_RULES)
            if stable_prefix:
                stable_end = blocks[-1]
            if role in ("user", "assistant") and not src.get("_ctx") and not src.get("_native_mcp"):
                history_end = blocks[-1]
        if src.get("_native_mcp"):
            receipts.append((src["_native_mcp"], blocks))
        elif role == "system" and not turns:
            body.setdefault("system", []).extend(blocks)
        elif role == "system":
            # 回合内指令必须紧跟该轮完整 user，不能夹在两条 user 之间。
            notices.extend(blocks)
        elif role == "assistant" and notices:
            if turns[-1]["role"] != "user":
                raise ValueError("系统消息缺少对应用户回合")
            turns.append(dict(role="system", content=notices))
            notices = []
            turns.append(dict(role=role, content=blocks))
        elif turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)
        else:
            turns.append(dict(role=role, content=blocks))
    if not turns or turns[-1]["role"] != "user":
        raise ValueError("302.AI 需要用户回合，不支持助手预填")
    if notices:
        turns.append(dict(role="system", content=notices))
    for tool, blocks in receipts:
        turns.append(dict(role="assistant", content=[tool]))
        turns.append(dict(role="user", content=[dict(type="tool_result", tool_use_id=tool["id"], content=blocks)]))
    if mode == "mixed":
        meta["cache_breakpoints"] = []
        for block, ttl in ((stable_end, "1h"), (history_end, "5m")):
            if block is not None:
                block["cache_control"] = {"type": "ephemeral", "ttl": ttl}
                meta["cache_breakpoints"].append(ttl)
    return body


def record_usage(meta, usage, cfg, complete):
    fields = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    meta.update({k: usage.get(k) for k in fields})
    details = usage.get("output_tokens_details") or {}
    writes = usage.get("cache_creation") or {}
    short = writes.get("ephemeral_5m_input_tokens")
    long = writes.get("ephemeral_1h_input_tokens")
    meta.update(completion_tokens=usage.get("output_tokens"), cached_input_tokens=usage.get(fields[3]),
                reasoning_tokens=details.get("thinking_tokens", usage.get("reasoning_tokens")),
                cache_write_5m=short, cache_write_1h=long, cache_hit_pct=None,
                estimated_usd=None, complete=complete)
    if not all(type(meta[k]) is int and meta[k] >= 0 for k in fields):
        return
    total = meta["input_tokens"] + meta["cache_creation_input_tokens"] + meta["cache_read_input_tokens"]
    meta.update(prompt_tokens=total, total_tokens=total + meta["output_tokens"],
                cache_hit_pct=round(meta["cache_read_input_tokens"] * 100 / total, 2) if total else None)
    if not complete:
        return
    units = {k: meta[k] for k in fields}
    if units["cache_creation_input_tokens"] or short or long:
        if not all(type(v) is int and v >= 0 for v in (short, long)) or short + long != units["cache_creation_input_tokens"]:
            return
        units["cache_creation_input_tokens"] = short
        units["ephemeral_1h_input_tokens"] = long
    prices = SETTINGS.get("ai302_prices", {}).get(cfg["model"], cfg.get("usd_per_million"))
    if prices and all(isinstance(prices.get(k), (int, float)) for k, v in units.items() if v):
        meta["estimated_usd"] = round(sum(v * prices[k] for k, v in units.items() if v) / 1e6, 10)


async def _events(body, key, timeout):
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    async with acquire_http_client(httpx, timeout=timeout) as client:
        async with client.stream("POST", URL, headers=headers, json=body) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]"):
                    yield json.loads(line[5:])


@logged_ai_call("302.ai")
async def call_302(messages, cfg, meta, max_tokens=None, cancel_event=None, request_timeout=120):
    key = get_key("302.ai")
    if not key:
        raise RuntimeError("未设置 302.AI 密钥 AIONSHOME_302_API_KEY")
    body = build_request(messages, cfg, meta, max_tokens)
    params = dict(stream=True, max_tokens=body["max_tokens"])
    if "output_config" in body:
        params["reasoning_effort"] = body["output_config"]["effort"]
    record_runtime_info(provider="302.ai", model_id=cfg["model"], endpoint=URL, api_interface="anthropic_messages")
    record_generation_params(actual_sent=params, unsupported=("temperature", "top_p", "seed"),
                             field_aliases={"reasoning_effort": "output_config.effort"})
    meta.update(request_model=cfg["model"], protocol="anthropic_messages", response_model=None,
                first_token_ms=None, first_text_ms=None)
    started = time.monotonic()
    usage = {}
    tools = {}
    complete = False
    waiter = asyncio.create_task(cancel_event.wait()) if cancel_event else None
    try:
        async with aclosing(_events(body, key, request_timeout)) as source:
            while not (cancel_event and cancel_event.is_set()):
                if waiter:
                    pending = asyncio.create_task(anext(source))
                    try:
                        await asyncio.wait((pending, waiter), return_when=asyncio.FIRST_COMPLETED)
                        if waiter.done():
                            return
                        event = pending.result()
                    finally:
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                else:
                    event = await anext(source)
                kind = event["type"]
                if kind == "message_start":
                    message = event["message"]
                    meta["response_model"] = message.get("model")
                    usage.update(message.get("usage") or {})
                elif kind == "message_delta":
                    usage.update(event.get("usage") or {})
                    meta["stop_reason"] = event["delta"].get("stop_reason")
                elif kind == "message_stop":
                    if meta.get("stop_reason") not in ("end_turn", "stop_sequence", "tool_use"):
                        raise RuntimeError("302.AI 未完整结束：" + str(meta.get("stop_reason")))
                    if tools or meta["stop_reason"] == "tool_use":
                        if not body.get("tools") or len(tools) != 1 or meta["stop_reason"] != "tool_use":
                            raise RuntimeError("302.AI 工具调用数量异常，未执行")
                        tool, fragments = next(iter(tools.values()))
                        if fragments:
                            tool["input"] = json.loads("".join(fragments))
                        if not isinstance(tool["input"], dict) or not tool.get("id"):
                            raise ValueError("工具参数不完整")
                        meta["_native_choice"] = tool
                    complete = True
                    return
                elif kind == "error":
                    raise RuntimeError("302.AI 流错误：" + str(event["error"].get("type")))
                elif kind in ("content_block_start", "content_block_delta"):
                    block = event.get("content_block") or event["delta"]
                    typ = block["type"]
                    if typ == "tool_use":
                        tools[event["index"]] = (dict(type=typ, id=block["id"], name=block["name"], input=block.get("input")), [])
                    elif typ == "input_json_delta":
                        tools[event["index"]][1].append(block["partial_json"])
                    elif typ not in ("text", "text_delta", "thinking", "thinking_delta", "signature_delta", "redacted_thinking"):
                        raise ValueError("不支持的 302.AI 输出块")
                    text = block.get("text") or ""
                    thinking = block.get("thinking") or ""
                    elapsed = round((time.monotonic() - started) * 1000)
                    if meta["first_token_ms"] is None and (text or thinking or typ in ("tool_use", "input_json_delta")):
                        meta["first_token_ms"] = elapsed
                    if thinking:
                        meta["reasoning_content"] = meta.get("reasoning_content", "") + thinking
                    if text and meta["first_text_ms"] is None:
                        meta["first_text_ms"] = elapsed
                    yield text or StreamActivity()
    except StopAsyncIteration:
        raise RuntimeError("302.AI 流提前断开") from None
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"302.AI 请求失败 HTTP {exc.response.status_code}") from None
    finally:
        if waiter:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
        meta["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        record_usage(meta, usage, cfg, complete)
