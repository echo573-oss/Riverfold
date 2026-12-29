"""ElevenLabs 情感表演指导「副导演」适配层。

职责边界：
- 仅作用于 ElevenLabs 非实时主动语音与未来信件语音留言的送音文本；
- 程序确定性解析 [] 标签并原位拼回正文，保证台词正文一字不改；
- 简短自然标签零延迟直通，仅对过长/复杂/抽象标签批量调用轻量模型提炼；
- 超时、异常或模型不可用时执行确定性安全降级，不把高风险长标签原样送给 ElevenLabs。
"""

from __future__ import annotations

from collections import OrderedDict
import asyncio
from dataclasses import dataclass, field
import json
import logging
import os
import re
import time
import urllib.request
from typing import Any

import httpx

from config import SETTINGS, get_key, get_sentinel_config
from expressive_voice_markup import BRACKETS
from http_pool import acquire_http_client
from model_json import extract_json_object
from system_logs import (
    logged_ai_call,
    record_generation_params,
    record_runtime_info,
    update_runtime_info,
)
from vertex_route import VERTEX_CREDENTIALS_PATH, load_vertex_credentials, vertex_endpoint

log = logging.getLogger(__name__)

MODE_SMART = "smart"
MODE_ORIGINAL = "original"
MODE_CLEAN = "clean"
MODES = (MODE_SMART, MODE_ORIGINAL, MODE_CLEAN)
MODE_FIELD = "elevenlabs_directive_mode"

ROUTE_AUTO = "auto"
ROUTE_VERTEX = "vertex"
ROUTE_GEMINI = "gemini"
ROUTE_SENTINEL = "sentinel"
ROUTES = (ROUTE_AUTO, ROUTE_VERTEX, ROUTE_GEMINI, ROUTE_SENTINEL)
ROUTE_FIELD = "elevenlabs_director_route"
VERTEX_DEFAULT_MODEL = "gemini-3.1-flash-lite"

HTTP_TIMEOUT_SECONDS = 8.0
CLI_TIMEOUT_SECONDS = 20.0
_CACHE_MAX_SIZE = 256
_MAX_VALID_TAG_CHARS = 14
_MAX_PASS_ZH_CHARS = 10
_MAX_PASS_ZH_EFFECTIVE_CHARS = 9
_MAX_PASS_EN_CHARS = 32
_MAX_PASS_EN_WORDS = 4

_TAG_RE = re.compile(r"\[([^\[\]\r\n]*)\]")
_CLAUSE_SPLIT_RE = re.compile(r"[，,、；;。！？!?…—]+")
_SENTENCE_PUNCT_RE = re.compile(r"[。！？!?…—]")
_ASCII_TAG_RE = re.compile(r"[A-Za-z][A-Za-z0-9\s,'\-~]*")
_CJK_CHAR_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_BARE_MUAH_RE = re.compile(r"^muah~?$", re.IGNORECASE)
_DISALLOWED_TAG_CHARS_RE = re.compile(r'[\[\]【】［］\r\n"{}]')

# 过度指定声学细节的词（实测易导致 Eleven v4 演绎生硬不自然）
_ACOUSTIC_OVERCONTROL_TERMS = (
    "慢速", "放慢语速", "加快语速", "语速放慢", "语速加快", "语速偏慢", "语速偏快",
    "拖长尾音", "尾音轻拖", "尾音拖长", "尾音上扬", "尾音下沉",
    "提高音调", "压低音高", "拉长尾音", "刻意拖长", "故意拖长", "拉长音", "重读",
)

# 抽象心理描写、文学叙事转折、否定修饰与无声动作词
_LITERARY_ABSTRACT_TERMS = (
    "却又", "掩饰", "不易察觉", "内心", "流露", "仿佛", "像是",
    "带着一丝", "带着一点", "带着点", "在最后", "透出", "藏着", "压抑着", "暗自",
    "欲言又止", "百感交集", "若有所思", "不动声色",
    "嘴角", "眼底", "眼神", "眉眼", "心里", "心底", "思绪",
    "装作", "假装", "故意", "刻意", "强忍", "克制着", "潜台词", "意味深长",
    "俯身", "凑近耳边", "贴着耳朵", "低下头", "抬头", "闭上眼", "顿了顿", "停顿了一下",
)

_FALLBACK_NARRATIVE_FRAGMENTS = ("了一声", "了一下", "地看着", "着说", "说完", "接着")
_FALLBACK_PREFIX_RE = re.compile(
    r"^(?:声音|语气|语调|嗓音|气息|微微|轻轻地|轻声地|略带|带点|有点|夹杂着|透着|似乎|仿佛|像是|又|而)+"
)

DIRECTOR_SYSTEM_PROMPT = (
    "你是语音表演「副导演」。你的任务是把文字模型写的冗长、抽象或过于复杂的方括号表演指导，"
    "提炼为 ElevenLabs Eleven v4 容易自然演绎的简短中文表演标签。\n\n"
    "核心原则：\n"
    "1. 最大限度保留原本的情感意图，最小限度干预语音模型的表演。\n"
    "2. 优先提炼简短的情绪、语气或自然发声动作，每个标签 2~10 个汉字，最多用 1 个中文逗号组合两个短语。\n"
    "3. 避免过度指定语速、音高、拖音等声学细节（不要写「慢速」「放慢语速」「尾音轻拖」「提高音调」等）。\n"
    "4. 去掉抽象心理活动、时间转折和否定修饰（如「掩饰内心的…」「却又在最后流露…」「欲言又止」），"
    "只保留当下能自然听出的情绪或发声动作。\n"
    "5. 表达亲吻动作时，可参考实测效果较好的写法：Muah、[啧]、[吮吻]、[舔舐]、[舔吮]"
    "（仅在原指导确实包含亲吻/舔舐含义时选用，不要凭空添加；用 Muah 时 tag 直接写 \"Muah\"，其余写不带外层括号的词如 \"吮吻\"）。\n"
    "6. 若原指导纯属无法听出的画面或心理旁白、没有实际可演出的情绪或发声含义，可返回空字符串 \"\"。\n\n"
    "参考示例：\n"
    "- \"声音低沉而温柔，带着一丝刚睡醒的慵懒，故意拖长尾音，掩饰内心的笑意，却又在最后流露出一点不易察觉的宠溺\" -> \"低沉温柔，慵懒宠溺\"\n"
    "- \"轻哼了一声，带着点被吊胃口的促狭笑意\" -> \"轻哼，带笑意\"\n"
    "- \"低沉轻声，慢速，尾音轻拖\" -> \"低沉轻声\"\n"
    "- \"俯身轻轻亲了她一下\" -> \"Muah\"\n\n"
    "严格只输出 JSON：{\"items\":[{\"id\":0,\"tag\":\"简短标签\"}]}，"
    "tag 中不要加外层方括号，不要输出任何解释、Markdown 代码块或台词正文。"
)

_cache: OrderedDict[str, str] = OrderedDict()


@dataclass(frozen=True)
class TagDecision:
    raw: str
    replacement: str
    action: str  # passed | cached | adapted | fallback | removed | original
    reason: str = ""


@dataclass(frozen=True)
class AdaptResult:
    original_text: str
    adapted_text: str
    mode: str
    used_llm: bool = False
    fallback_used: bool = False
    cache_hits: int = 0
    latency_ms: float = 0.0
    decisions: tuple[TagDecision, ...] = field(default_factory=tuple)

    @property
    def changed(self) -> bool:
        return self.adapted_text != self.original_text


def clear_cache() -> None:
    _cache.clear()


def directive_mode(settings: dict | None = None) -> str:
    """读取当前 ElevenLabs 表演指导处理模式，非法值回落到 smart。"""
    cfg = SETTINGS if settings is None else settings
    value = str((cfg or {}).get(MODE_FIELD) or MODE_SMART).strip().lower()
    return value if value in MODES else MODE_SMART


def director_route(settings: dict | None = None) -> str:
    """读取 ElevenLabs 副导演模型线路，非法值回落到 auto。"""
    cfg = SETTINGS if settings is None else settings
    value = str((cfg or {}).get(ROUTE_FIELD) or ROUTE_AUTO).strip().lower()
    return value if value in ROUTES else ROUTE_AUTO


def _normalize_inner(raw_inner: str) -> str:
    return re.sub(r"\s+", " ", str(raw_inner or "")).strip()


def _effective_len(text: str) -> int:
    return len(re.sub(r"[\s，,、；;。！？!?·\-~]+", "", text))


def classify_tag(raw_inner: str) -> tuple[bool, str]:
    """确定性判定单个标签是否需要触发副导演。返回 (needs_adapt, reason)。"""
    inner = _normalize_inner(raw_inner)
    if not inner:
        return False, "empty"

    if _SENTENCE_PUNCT_RE.search(inner):
        return True, "sentence_punctuation"

    for term in _ACOUSTIC_OVERCONTROL_TERMS:
        if term in inner:
            return True, "acoustic_overcontrol"

    for term in _LITERARY_ABSTRACT_TERMS:
        if term in inner:
            return True, "literary_or_abstract"

    if _ASCII_TAG_RE.fullmatch(inner):
        clauses = [c.strip() for c in re.split(r"[,;]+", inner) if c.strip()]
        words = [w for w in re.split(r"[\s,]+", inner) if w]
        if len(clauses) <= 3 and len(words) <= _MAX_PASS_EN_WORDS and len(inner) <= _MAX_PASS_EN_CHARS:
            return False, "pass_short_en"
        return True, "too_long_en"

    clauses = [c.strip() for c in re.split(r"[，,、；;]+", inner) if c.strip()]
    if len(clauses) > 2:
        return True, "too_many_clauses"

    if len(inner) <= _MAX_PASS_ZH_CHARS and _effective_len(inner) <= _MAX_PASS_ZH_EFFECTIVE_CHARS:
        return False, "pass_short_zh"

    return True, "too_long"


def deterministic_fallback_tag(raw_inner: str) -> str:
    """当副导演不可用、超时或返回非法格式时的确定性安全降级。

    绝不把高风险复杂长标签原样送给 ElevenLabs：
    优先提取 1~2 个不含风险词的简短情绪/声音短语；提不出安全短语时直接移除标签。
    """
    inner = _normalize_inner(raw_inner)
    if not inner:
        return ""

    # 纯英文长标签不做生硬词截取，直接安全移除避免误读或语法残缺。
    if _ASCII_TAG_RE.fullmatch(inner):
        return ""

    kept: list[str] = []
    for raw_clause in _CLAUSE_SPLIT_RE.split(inner):
        clause = raw_clause.strip()
        if not clause:
            continue
        if any(term in clause for term in _ACOUSTIC_OVERCONTROL_TERMS):
            continue
        if any(term in clause for term in _LITERARY_ABSTRACT_TERMS):
            continue
        if any(frag in clause for frag in _FALLBACK_NARRATIVE_FRAGMENTS):
            continue
        cleaned = _FALLBACK_PREFIX_RE.sub("", clause).strip()
        if not cleaned or cleaned in kept:
            continue
        eff = _effective_len(cleaned)
        if 2 <= eff <= 6 and not _SENTENCE_PUNCT_RE.search(cleaned):
            candidate = "，".join(kept + [cleaned])
            if len(candidate) <= _MAX_PASS_ZH_CHARS and _effective_len(candidate) <= _MAX_PASS_ZH_EFFECTIVE_CHARS:
                needs_adapt, _ = classify_tag(candidate)
                if not needs_adapt:
                    kept.append(cleaned)
                    if len(kept) >= 2:
                        break

    if not kept:
        return ""
    return f"[{'，'.join(kept)}]"


def validate_adapted_tag(value: Any) -> tuple[bool, str]:
    """校验副导演返回的单条标签结果，返回 (is_valid, formatted_replacement)。"""
    if not isinstance(value, str):
        return False, ""
    cleaned = _normalize_inner(value)
    if not cleaned:
        return True, ""

    # 允许用户实测有效的裸亲吻拟声写法 Muah
    if _BARE_MUAH_RE.fullmatch(cleaned):
        return True, "Muah"

    # 容忍模型自带一层外括号
    if len(cleaned) >= 2 and cleaned[0] in "[【［" and cleaned[-1] in "]】］":
        cleaned = _normalize_inner(cleaned[1:-1])
        if not cleaned:
            return True, ""
        if _BARE_MUAH_RE.fullmatch(cleaned):
            return True, "[Muah]"

    if _DISALLOWED_TAG_CHARS_RE.search(cleaned):
        return False, ""
    if _SENTENCE_PUNCT_RE.search(cleaned):
        return False, ""
    if any(term in cleaned for term in _ACOUSTIC_OVERCONTROL_TERMS):
        return False, ""

    # 统一中文场景下的逗号，避免冗余空格
    if _CJK_CHAR_RE.search(cleaned):
        cleaned = re.sub(r"\s*[,，、]+\s*", "，", cleaned).strip("，")
        clauses = [c for c in cleaned.split("，") if c]
        if not clauses or len(clauses) > 2 or len(cleaned) > _MAX_VALID_TAG_CHARS:
            return False, ""
        return True, f"[{cleaned}]"

    if _ASCII_TAG_RE.fullmatch(cleaned):
        words = [w for w in re.split(r"[\s,]+", cleaned) if w]
        if len(words) <= _MAX_PASS_EN_WORDS and len(cleaned) <= _MAX_PASS_EN_CHARS:
            return True, f"[{cleaned}]"
    return False, ""


def _splice_text(text: str, spans: list[tuple[int, int]], replacements: list[str]) -> str:
    """按原始 span 精确原位替换，确保所有非括号台词正文逐字保留。"""
    out: list[str] = []
    cursor = 0
    for (start, end), rep in zip(spans, replacements):
        prefix = text[cursor:start]
        if prefix:
            out.append(prefix)
        if rep:
            if rep == "Muah":
                prev = "".join(out)
                if prev and prev[-1].isascii() and prev[-1].isalnum():
                    out.append(" ")
                out.append("Muah")
                next_ch = text[end:end + 1]
                if next_ch and not next_ch.isspace() and next_ch not in "，。！？、；：,.!?;:":
                    out.append(" ")
            else:
                out.append(rep)
        else:
            # 移除标签后，避免在句首或两个中文字符间残留多余空格
            next_ch = text[end:end + 1]
            if next_ch in (" ", "\t"):
                prev = "".join(out)
                prev_ch = prev[-1] if prev else ""
                after_space = text[end + 1:end + 2]
                if not prev_ch or prev_ch.isspace() or _CJK_CHAR_RE.match(prev_ch) or _CJK_CHAR_RE.match(after_space):
                    end += 1
        cursor = end
    tail = text[cursor:]
    if tail:
        out.append(tail)
    return "".join(out).strip()


def clean_directives(text: str) -> str:
    """纯净朗读模式：移除方括号表演指导，原样保留台词正文。"""
    normalized = str(text or "").translate(BRACKETS).strip()
    matches = list(_TAG_RE.finditer(normalized))
    if not matches:
        return normalized
    spans = [(m.start(), m.end()) for m in matches]
    return _splice_text(normalized, spans, [""] * len(spans))


def _cache_get(key: str) -> str | None:
    if key not in _cache:
        return None
    _cache.move_to_end(key)
    return _cache[key]


def _cache_put(key: str, value: str) -> None:
    _cache[key] = value
    _cache.move_to_end(key)
    while len(_cache) > _CACHE_MAX_SIZE:
        _cache.popitem(last=False)


def _resolve_openai_config(cfg: dict) -> dict | None:
    base_url = str(cfg.get("sentinel_base_url") or "").strip()
    api_key = str(cfg.get("sentinel_api_key") or "").strip()
    model = str(cfg.get("sentinel_model") or "").strip()
    if base_url and api_key:
        return {
            "provider": "openai_compatible",
            "base_url": base_url.rstrip("/"),
            "api_key": api_key,
            "model": model or "Qwen/Qwen3.6-35B-A3B",
            "timeout": HTTP_TIMEOUT_SECONDS,
        }
    return None


def _resolve_vertex_config(cfg: dict, *, use_runtime_fallback: bool) -> dict | None:
    vertex_key = (
        get_key("vertex")
        if use_runtime_fallback
        else str(cfg.get("vertex_key") or "").strip()
    )
    has_sa = use_runtime_fallback and VERTEX_CREDENTIALS_PATH.is_file()
    if not vertex_key and not has_sa:
        return None
    return {
        "provider": "vertex",
        "api_key": vertex_key,
        "model": VERTEX_DEFAULT_MODEL,
        "timeout": HTTP_TIMEOUT_SECONDS,
    }


def _resolve_gemini_config(cfg: dict, *, use_runtime_fallback: bool, scfg: dict) -> dict | None:
    model = str(cfg.get("sentinel_model") or "").strip()
    if scfg.get("provider") == "gemini" and scfg.get("ready"):
        return {
            "provider": "gemini",
            "api_key": scfg["api_key"],
            "model": scfg.get("model") or VERTEX_DEFAULT_MODEL,
            "timeout": HTTP_TIMEOUT_SECONDS,
        }
    gemini_key = (
        get_key("gemini_free")
        if use_runtime_fallback
        else str(cfg.get("gemini_free_key") or cfg.get("gemini_key") or "").strip()
    )
    if gemini_key:
        return {
            "provider": "gemini",
            "api_key": gemini_key,
            "model": model or VERTEX_DEFAULT_MODEL,
            "timeout": HTTP_TIMEOUT_SECONDS,
        }
    return None


def _resolve_codex_config(cfg: dict, *, use_runtime_fallback: bool, scfg: dict) -> dict | None:
    if scfg.get("provider") == "codex" and scfg.get("ready"):
        return {
            "provider": "codex",
            "model": scfg.get("model") or "gpt-5.6-luna",
            "timeout": CLI_TIMEOUT_SECONDS,
        }
    if not use_runtime_fallback:
        sentinel_route = str(cfg.get("sentinel_route") or "").strip().lower()
        if sentinel_route in ("codex_luna", "codex_luna_6"):
            return {
                "provider": "codex",
                "model": "gpt-6-luna" if sentinel_route == "codex_luna_6" else "gpt-5.6-luna",
                "timeout": CLI_TIMEOUT_SECONDS,
            }
    return None


def resolve_director_llm_config(settings: dict | None = None) -> dict | None:
    """解析副导演模型线路；默认 auto 优先选择低延迟 HTTP 线路（自定义中转 → Vertex → Gemini → Codex）。"""
    use_runtime_fallback = settings is None
    cfg = SETTINGS if use_runtime_fallback else settings
    scfg = get_sentinel_config() if use_runtime_fallback else {}
    route = director_route(cfg)

    if route == ROUTE_VERTEX:
        return _resolve_vertex_config(cfg, use_runtime_fallback=use_runtime_fallback)
    if route == ROUTE_GEMINI:
        return _resolve_gemini_config(cfg, use_runtime_fallback=use_runtime_fallback, scfg=scfg)
    if route == ROUTE_SENTINEL:
        return (
            _resolve_codex_config(cfg, use_runtime_fallback=use_runtime_fallback, scfg=scfg)
            or _resolve_openai_config(cfg)
            or _resolve_gemini_config(cfg, use_runtime_fallback=use_runtime_fallback, scfg=scfg)
        )

    return (
        _resolve_openai_config(cfg)
        or _resolve_vertex_config(cfg, use_runtime_fallback=use_runtime_fallback)
        or _resolve_gemini_config(cfg, use_runtime_fallback=use_runtime_fallback, scfg=scfg)
        or _resolve_codex_config(cfg, use_runtime_fallback=use_runtime_fallback, scfg=scfg)
    )


def _native_gemini_proxy() -> str | None:
    for env_key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = (os.getenv(env_key) or "").strip()
        if value:
            return value
    proxies = urllib.request.getproxies()
    return (proxies.get("https") or proxies.get("http") or "").strip() or None


def _build_gemini_payload(user_payload: str) -> dict:
    return {
        "systemInstruction": {"parts": [{"text": DIRECTOR_SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": user_payload}]}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 256},
        "safetySettings": [
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
        ],
    }


def _extract_gemini_text(data: dict) -> str:
    candidates = data.get("candidates") or []
    if not candidates:
        return ""
    parts = (candidates[0].get("content") or {}).get("parts") or []
    visible = [p.get("text", "") for p in parts if p.get("text") and not p.get("thought")]
    if not visible:
        visible = [p.get("text", "") for p in parts if p.get("text")]
    return "\n".join(t.strip() for t in visible if t.strip()).strip()


def _build_batch_user_payload(items: list[tuple[int, str]]) -> str:
    payload = {"items": [{"id": idx, "tag": tag} for idx, tag in items]}
    return json.dumps(payload, ensure_ascii=False)


def _build_director_messages(items: list[tuple[int, str]]) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": DIRECTOR_SYSTEM_PROMPT},
        {"role": "user", "content": _build_batch_user_payload(items)},
    ]


def _parse_batch_response(raw: str | None, expected_ids: list[int]) -> dict[int, Any]:
    parsed = extract_json_object(str(raw or ""))
    if not isinstance(parsed, dict):
        return {}
    result: dict[int, Any] = {}
    items = parsed.get("items")
    if isinstance(items, list):
        for entry in items:
            if not isinstance(entry, dict):
                continue
            item_id = entry.get("id")
            if isinstance(item_id, bool):
                continue
            try:
                idx = int(item_id)
            except (TypeError, ValueError):
                continue
            if idx in expected_ids and "tag" in entry:
                result[idx] = entry["tag"]
        return result
    tags = parsed.get("tags")
    if isinstance(tags, list) and len(tags) == len(expected_ids):
        for idx, tag in zip(expected_ids, tags):
            result[idx] = tag
    return result


@logged_ai_call("tts_director")
async def _call_director_llm(
    model_cfg: dict,
    items: list[tuple[int, str]],
    *,
    messages: list[dict[str, str]] | None = None,
) -> str:
    """批量调用轻量模型精简待处理标签；独立超时与参数，不占主聊天槽位。"""
    director_messages = messages if messages is not None else _build_director_messages(items)
    user_payload = director_messages[-1]["content"] if director_messages else _build_batch_user_payload(items)
    provider = model_cfg.get("provider")
    timeout = float(model_cfg.get("timeout") or HTTP_TIMEOUT_SECONDS)

    if provider == "openai_compatible":
        url = f"{model_cfg['base_url']}/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {model_cfg['api_key']}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model_cfg["model"],
            "messages": director_messages,
            "temperature": 0.1,
            "max_tokens": 256,
            "enable_thinking": False,
        }
        record_runtime_info(
            provider="tts_director_openai",
            model_id=model_cfg["model"],
            endpoint=url,
            api_interface="openai_chat_completions",
        )
        record_generation_params(
            actual_sent={
                "temperature": 0.1,
                "max_tokens": 256,
                "enable_thinking": False,
                "stream": False,
            },
            unsupported=("reasoning_effort",),
        )
        async with acquire_http_client(httpx, timeout=timeout) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code != 200:
                raise RuntimeError(f"副导演接口返回 HTTP {resp.status_code}")
            data = resp.json()
            update_runtime_info({
                "response_model": data.get("model"),
                "response_id": data.get("id"),
            })
            return str(data["choices"][0]["message"]["content"] or "").strip()

    if provider == "vertex":
        model = model_cfg["model"]
        url, auth_headers = await asyncio.to_thread(
            vertex_endpoint,
            model,
            model_cfg.get("api_key") or "",
            lambda: load_vertex_credentials(VERTEX_CREDENTIALS_PATH),
            stream=False,
        )
        headers = {**auth_headers, "Content-Type": "application/json"}
        payload = _build_gemini_payload(user_payload)
        record_runtime_info(
            provider="tts_director_vertex",
            model_id=model,
            endpoint=url,
            api_interface="vertex_generateContent",
        )
        record_generation_params(
            actual_sent={"temperature": 0.1, "max_tokens": 256},
            unsupported=("reasoning_effort",),
        )
        async with acquire_http_client(httpx, timeout=timeout, proxy=_native_gemini_proxy()) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            update_runtime_info({
                "model_version": data.get("modelVersion"),
                "response_id": data.get("responseId"),
            })
            return _extract_gemini_text(data)

    if provider == "gemini":
        model = model_cfg["model"]
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        headers = {
            "x-goog-api-key": model_cfg["api_key"],
            "Content-Type": "application/json",
        }
        payload = _build_gemini_payload(user_payload)
        record_runtime_info(
            provider="tts_director_gemini",
            model_id=model,
            endpoint=url,
            api_interface="gemini_generateContent",
        )
        record_generation_params(
            actual_sent={"temperature": 0.1, "max_tokens": 256},
            unsupported=("reasoning_effort",),
        )
        async with acquire_http_client(httpx, timeout=timeout, proxy=_native_gemini_proxy()) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            update_runtime_info({
                "model_version": data.get("modelVersion"),
                "response_id": data.get("responseId"),
            })
            return _extract_gemini_text(data)

    if provider == "codex":
        from ai_providers import call_codex_sentinel
        combined_prompt = f"{DIRECTOR_SYSTEM_PROMPT}\n\n待处理标签 JSON：\n{user_payload}"
        return await call_codex_sentinel(
            combined_prompt,
            model=model_cfg.get("model") or "gpt-5.6-luna",
            timeout=int(max(1, round(timeout))),
            use_chat_slot=False,
        )

    raise RuntimeError(f"不支持的副导演线路：{provider}")


async def adapt_elevenlabs_script(
    script: str,
    *,
    mode: str | None = None,
    settings: dict | None = None,
) -> AdaptResult:
    """按所选模式适配 ElevenLabs 非实时表演脚本，保证台词正文不变。"""
    started = time.perf_counter()
    normalized = str(script or "").translate(BRACKETS).strip()
    active_mode = (mode or "").strip().lower()
    if active_mode not in MODES:
        active_mode = directive_mode(settings=settings)

    matches = list(_TAG_RE.finditer(normalized))
    if not matches or active_mode == MODE_ORIGINAL:
        return AdaptResult(
            original_text=normalized,
            adapted_text=normalized,
            mode=active_mode,
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
        )

    spans = [(m.start(), m.end()) for m in matches]
    raw_inners = [m.group(1) for m in matches]

    if active_mode == MODE_CLEAN:
        cleaned = _splice_text(normalized, spans, [""] * len(spans))
        decisions = tuple(
            TagDecision(raw=inner, replacement="", action="removed", reason="clean_mode")
            for inner in raw_inners
        )
        return AdaptResult(
            original_text=normalized,
            adapted_text=cleaned,
            mode=active_mode,
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            decisions=decisions,
        )

    # MODE_SMART：快车道直通 + 缓存命中 + 复杂标签批量调副导演 + 确定性降级
    replacements: list[str | None] = [None] * len(raw_inners)
    decisions_list: list[TagDecision | None] = [None] * len(raw_inners)
    pending_unique: dict[str, int] = {}
    pending_items: list[tuple[int, str]] = []
    pending_positions: list[tuple[int, str, str]] = []  # (slot_idx, norm_inner, reason)
    cache_hits = 0

    for idx, raw_inner in enumerate(raw_inners):
        norm_inner = _normalize_inner(raw_inner)
        needs_adapt, reason = classify_tag(norm_inner)
        if reason == "empty":
            replacements[idx] = ""
            decisions_list[idx] = TagDecision(raw=raw_inner, replacement="", action="removed", reason=reason)
            continue
        if not needs_adapt:
            rep = f"[{norm_inner}]"
            replacements[idx] = rep
            decisions_list[idx] = TagDecision(raw=raw_inner, replacement=rep, action="passed", reason=reason)
            continue
        cached = _cache_get(norm_inner)
        if cached is not None:
            cache_hits += 1
            replacements[idx] = cached
            decisions_list[idx] = TagDecision(raw=raw_inner, replacement=cached, action="cached", reason=reason)
            continue
        if norm_inner not in pending_unique:
            uid = len(pending_items)
            pending_unique[norm_inner] = uid
            pending_items.append((uid, norm_inner))
        pending_positions.append((idx, norm_inner, reason))

    used_llm = False
    fallback_used = False
    llm_outputs: dict[int, Any] = {}
    llm_error_reason = ""

    if pending_items:
        llm_cfg = resolve_director_llm_config(settings=settings)
        if llm_cfg is None:
            llm_error_reason = "no_llm_config"
        else:
            used_llm = True
            try:
                raw_reply = await _call_director_llm(
                    llm_cfg,
                    pending_items,
                    messages=_build_director_messages(pending_items),
                )
                llm_outputs = _parse_batch_response(raw_reply, [uid for uid, _ in pending_items])
                if not llm_outputs:
                    llm_error_reason = "invalid_json"
            except Exception as exc:
                llm_error_reason = f"llm_error:{type(exc).__name__}"
                log.warning("TTS 副导演调用失败，启用确定性安全降级: %s", exc)

        resolved_by_key: dict[str, tuple[str, str, str]] = {}
        for uid, norm_inner in pending_items:
            if uid in llm_outputs:
                ok, formatted = validate_adapted_tag(llm_outputs[uid])
                if ok:
                    _cache_put(norm_inner, formatted)
                    resolved_by_key[norm_inner] = (formatted, "adapted", "")
                    continue
            fallback_used = True
            fb = deterministic_fallback_tag(norm_inner)
            resolved_by_key[norm_inner] = (fb, "fallback", llm_error_reason or "invalid_tag")

        for slot_idx, norm_inner, trigger_reason in pending_positions:
            rep, action, fb_reason = resolved_by_key[norm_inner]
            replacements[slot_idx] = rep
            detail_reason = f"{trigger_reason}:{fb_reason}" if fb_reason else trigger_reason
            decisions_list[slot_idx] = TagDecision(
                raw=raw_inners[slot_idx],
                replacement=rep,
                action=action,
                reason=detail_reason,
            )

    final_replacements = [r if r is not None else "" for r in replacements]
    adapted_text = _splice_text(normalized, spans, final_replacements)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)

    if used_llm or fallback_used or cache_hits:
        log.info(
            "TTS director adapted: mode=%s tags=%d llm=%s fallback=%s cache_hits=%d changed=%s elapsed_ms=%.1f",
            active_mode,
            len(raw_inners),
            used_llm,
            fallback_used,
            cache_hits,
            adapted_text != normalized,
            elapsed_ms,
        )

    return AdaptResult(
        original_text=normalized,
        adapted_text=adapted_text,
        mode=active_mode,
        used_llm=used_llm,
        fallback_used=fallback_used,
        cache_hits=cache_hits,
        latency_ms=elapsed_ms,
        decisions=tuple(d for d in decisions_list if d is not None),
    )
