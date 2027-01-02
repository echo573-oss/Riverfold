"""
设置、世界书、模型列表、TTS 路由
"""

import residents
import resident_scenes as scenes
import asyncio
import json
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, FileResponse
from pydantic import BaseModel, Field, StrictBool
from typing import Any, Dict, Optional, Literal

import httpx

import expressive_voice

from config import SETTINGS, save_settings, get_key, get_sentinel_config, load_worldbook, save_worldbook, load_chat_status, TTS_CACHE_DIR, TTS_CACHE_MAX_BYTES, THEATER_TTS_CACHE_DIR, normalize_custom_model_routes, normalize_model_transport_modes, normalize_sentinel_route, normalize_steward_sentinel_route, effective_steward_sentinel_route, normalize_codex_verbosity, refresh_custom_models, iter_visible_models, resolve_model_transport_mode, model_supports_safe_live, get_siwc_base_url
from tts import cleanup_tts_cache_dir, _request_tts_audio, list_minimax_system_voices, EDGE_VOICES, MINIMAX_TTS_MODELS, MINIMAX_VOICE_PREFIX, FISH_TTS_MODELS, FISH_VOICE_PREFIX
from config import EXPRESSIVE_VOICE_DIR
from ws import manager
import elevenlabs_tts
import tts_director
import antigravity_cli
from config import ANTIGRAVITY_MODELS, replace_antigravity_models
from asr import ASR_FIELDS, normalize_asr_settings
import worldbook_versions

router = APIRouter()

RELAY_MODEL_PROVIDERS = {"aipro", "custom_openai"}
_antigravity_refresh_task: Optional[asyncio.Task] = None


def _apply_antigravity_catalog(catalog: list[dict]) -> None:
    if not catalog:
        return
    replace_antigravity_models({
        f"AGY · {item['name']}": {
            "provider": "antigravity_cli", "model": item["model"],
            # config 根据官方模型系列补齐 vision / audio 能力。
        }
        for item in catalog
    }, persist=True)


async def _refresh_antigravity_models() -> None:
    try:
        catalog = await antigravity_cli.discover_models()
        _apply_antigravity_catalog(catalog)
    except (antigravity_cli.AntigravityError, OSError, TimeoutError) as error:
        print(f"[AGY models] {error}")


def _schedule_antigravity_refresh() -> None:
    global _antigravity_refresh_task
    if _antigravity_refresh_task is not None and not _antigravity_refresh_task.done():
        return
    task = asyncio.create_task(_refresh_antigravity_models())
    _antigravity_refresh_task = task

    def _clear_task(done_task: asyncio.Task) -> None:
        global _antigravity_refresh_task
        if _antigravity_refresh_task is done_task:
            _antigravity_refresh_task = None
        if not done_task.cancelled():
            done_task.exception()

    task.add_done_callback(_clear_task)


# ── 模型列表 ──────────────────────────────────────
@router.get("/api/models")
async def list_models(refresh: bool = False):
    if refresh or not ANTIGRAVITY_MODELS:
        await _refresh_antigravity_models()
    elif antigravity_cli.catalog_needs_refresh():
        _schedule_antigravity_refresh()
    from resident_runtime import COMPANION_PROVIDERS
    from reasoning_effort import get_model_effort_capability

    rows = [
        {
            "key": k,
            "resident_compatible": v["provider"] in COMPANION_PROVIDERS,
            **({"ai302_effort": SETTINGS.get("ai302_effort", "high")} if v["provider"] == "302.ai" else {}),
            **({"fable_cache": SETTINGS.get("fable_cache", "5m")} if v.get("cache_modes") else {}),
            "provider": v["provider"],
            "custom": v.get("provider") == "custom_openai",
            "route_name": v.get("route_name", ""),
            "transport_mode": resolve_model_transport_mode(k),
            "supports_safe_live": model_supports_safe_live(k),
            "effort_capability": get_model_effort_capability(k, cfg=v),
        }
        for k, v in iter_visible_models()
    ]
    return sorted(rows, key=lambda item: 1 if item["provider"] in RELAY_MODEL_PROVIDERS else 0)

# ── 设置 ──────────────────────────────────────────
class SettingsUpdate(BaseModel):
    fable_cache: Optional[Literal["5m", "1h", "mixed"]] = None
    ai302_effort: Optional[Literal["low", "medium", "high", "xhigh", "max"]] = None
    siwc_base_url: Optional[str] = None
    asr_provider: Optional[str] = None
    asr_base_url: Optional[str] = None
    asr_api_key: Optional[str] = None
    asr_model: Optional[str] = None
    elevenlabs_tts_key: Optional[str] = None
    elevenlabs_tts_model: Optional[str] = None
    elevenlabs_expressive_model: Optional[str] = None
    elevenlabs_aion_voice_id: Optional[str] = None
    elevenlabs_connor_voice_id: Optional[str] = None
    gemini_key: Optional[str] = None
    vertex_key: Optional[str] = None
    siliconflow_key: Optional[str] = None
    deepseek_key: Optional[str] = None
    dtmaas_key: Optional[str] = None
    minimax_tts_key: Optional[str] = None
    minimax_tts_model: Optional[str] = None
    minimax_aion_voice_id: Optional[str] = None
    minimax_connor_voice_id: Optional[str] = None
    fish_tts_key: Optional[str] = None
    fish_tts_model: Optional[str] = None
    fish_aion_voice_id: Optional[str] = None
    fish_connor_voice_id: Optional[str] = None
    expressive_voice_provider: Optional[str] = None
    elevenlabs_directive_mode: Optional[str] = None
    elevenlabs_director_route: Optional[str] = None
    gemini_free_key: Optional[str] = None
    aipro_key: Optional[str] = None
    tavily_api_key: Optional[str] = None
    netease_music_u: Optional[str] = None
    sentinel_route: Optional[str] = None
    steward_sentinel_route: Optional[str] = None
    sentinel_base_url: Optional[str] = None
    sentinel_api_key: Optional[str] = None
    sentinel_model: Optional[str] = None
    window_toc_model: Optional[str] = None
    embedding_base_url: Optional[str] = None
    embedding_api_key: Optional[str] = None
    embedding_model: Optional[str] = None
    image_gen_provider: Optional[Literal['existing', 'codex', 'flowai']] = None
    flowai_image_model: Optional[Literal['gpt_image2_5_flare', 'seedream_5_0_flash', 'grok_imagine_image_2_0']] = None
    image_gen_base_url: Optional[str] = None
    image_gen_api_key: Optional[str] = None
    image_gen_model: Optional[str] = None
    luckin_mcp_enabled: Optional[bool] = None
    luckin_mcp_token: Optional[str] = None
    luckin_default_longitude: Optional[str] = None
    luckin_default_latitude: Optional[str] = None
    luckin_default_shop_keyword: Optional[str] = None
    custom_model_routes: Optional[list[Dict[str, Any]]] = None
    model_transport_modes: Optional[Dict[str, str]] = None
    codex_instructions_enabled: Optional[bool] = None
    codex_instructions_path: Optional[str] = None
    codex_verbosity: Optional[str] = None

class HomeLayoutUpdate(BaseModel):
    version: Optional[int] = 2
    positions: Dict[str, Any] = Field(default_factory=dict)

def _normalize_home_layout(payload: Any) -> Dict[str, Any]:
    positions = payload.get("positions", {}) if isinstance(payload, dict) else {}
    normalized: Dict[str, int] = {}
    if isinstance(positions, dict):
        for app_id, cell in positions.items():
            if not isinstance(app_id, str):
                continue
            try:
                cell_index = int(cell)
            except (TypeError, ValueError):
                continue
            if 0 <= cell_index <= 4095:
                normalized[app_id] = cell_index
    return {"version": 2, "positions": normalized}

@router.get("/api/home/layout")
async def get_home_layout():
    return _normalize_home_layout(SETTINGS.get("home_layout", {}))

@router.put("/api/home/layout")
async def update_home_layout(body: HomeLayoutUpdate):
    payload = body.model_dump() if hasattr(body, "model_dump") else body.dict()
    layout = _normalize_home_layout(payload)
    SETTINGS["home_layout"] = layout
    save_settings(SETTINGS)
    return {"ok": True, "layout": layout}


_HOME_APP_ID = r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$"
_HOME_HIDDEN_KEY = "home_hidden_app_states"


class HomeHiddenAppUpdate(BaseModel):
    app_id: str = Field(pattern=_HOME_APP_ID)
    hidden: StrictBool


def _home_hidden_response(states: dict) -> dict:
    return {"hidden": sorted(app_id for app_id, hidden in states.items() if hidden is True)}


def _save_home_hidden_states(states: dict) -> dict:
    if states != SETTINGS.get(_HOME_HIDDEN_KEY, {}):
        if len(states) > 256:
            raise HTTPException(status_code=400, detail="收纳记录过多")
        save_settings({**SETTINGS, _HOME_HIDDEN_KEY: states})
        SETTINGS[_HOME_HIDDEN_KEY] = states
    return _home_hidden_response(states)


@router.get("/api/home/hidden-apps")
async def get_home_hidden_apps():
    return _home_hidden_response(SETTINGS.get(_HOME_HIDDEN_KEY, {}))


@router.put("/api/home/hidden-apps")
async def update_home_hidden_app(body: HomeHiddenAppUpdate):
    # 只改一项，手机和电脑同时整理不同图标时不会互相覆盖。
    states = {**SETTINGS.get(_HOME_HIDDEN_KEY, {}), body.app_id: body.hidden}
    return _save_home_hidden_states(states)


class HomeHiddenAppsMigration(BaseModel):
    hidden: list[str] = Field(max_length=128)


@router.post("/api/home/hidden-apps/migrate")
async def migrate_home_hidden_apps(body: HomeHiddenAppsMigration):
    states = dict(SETTINGS.get(_HOME_HIDDEN_KEY, {}))
    for app_id in body.hidden:
        if not re.fullmatch(_HOME_APP_ID, app_id):
            raise HTTPException(status_code=400, detail="无效的图标编号")
        # 已手动放回的图标也有记录，旧浏览器不能再次把它收起来。
        states.setdefault(app_id, True)
    return _save_home_hidden_states(states)


@router.get("/api/settings")
async def get_settings():
    def mask(k):
        if not k or len(k) < 8:
            return k
        return k[:4] + "*" * (len(k) - 8) + k[-4:]
    try:
        from chatroom import get_chatroom_names
        _user_name, minimax_aion_name, minimax_connor_name = get_chatroom_names()
    except Exception:
        minimax_aion_name, minimax_connor_name = "AI", "第二AI"
    return {
        "gemini_key": SETTINGS.get("gemini_key", ""),
        "vertex_key": SETTINGS.get("vertex_key", ""),
        **{field: SETTINGS.get(field, "openai" if field == "asr_provider" else "") for field in ASR_FIELDS},
        "siliconflow_key": SETTINGS.get("siliconflow_key", ""),
        "deepseek_key": SETTINGS.get("deepseek_key", ""),
        "dtmaas_key": SETTINGS.get("dtmaas_key", ""),
        "minimax_tts_key": SETTINGS.get("minimax_tts_key", ""),
        "elevenlabs_tts_key": SETTINGS.get("elevenlabs_tts_key", ""),
        "elevenlabs_tts_model": elevenlabs_tts.model_for(settings=SETTINGS),
        "elevenlabs_expressive_model": elevenlabs_tts.model_for(expressive=True, settings=SETTINGS),
        "elevenlabs_aion_voice_id": SETTINGS.get("elevenlabs_aion_voice_id", ""),
        "elevenlabs_connor_voice_id": SETTINGS.get("elevenlabs_connor_voice_id", ""),
        "minimax_tts_model": SETTINGS.get("minimax_tts_model", "speech-2.8-hd"),
        "minimax_aion_voice_id": SETTINGS.get("minimax_aion_voice_id", ""),
        "minimax_connor_voice_id": SETTINGS.get("minimax_connor_voice_id", ""),
        "fish_tts_key": SETTINGS.get("fish_tts_key", ""),
        "fish_tts_model": SETTINGS.get("fish_tts_model", "s3-pro-free"),
        "fish_aion_voice_id": SETTINGS.get("fish_aion_voice_id", ""),
        "fish_connor_voice_id": SETTINGS.get("fish_connor_voice_id", ""),
        "minimax_aion_name": minimax_aion_name,
        "minimax_connor_name": minimax_connor_name,
        "expressive_voice_provider": SETTINGS.get("expressive_voice_provider", "elevenlabs"),
        "elevenlabs_directive_mode": tts_director.directive_mode(settings=SETTINGS),
        "elevenlabs_director_route": tts_director.director_route(settings=SETTINGS),
        "gemini_free_key": SETTINGS.get("gemini_free_key", ""),
        "aipro_key": SETTINGS.get("aipro_key", ""),
        "tavily_api_key": SETTINGS.get("tavily_api_key", ""),
        "netease_music_u": SETTINGS.get("netease_music_u", ""),
        "sentinel_route": normalize_sentinel_route(SETTINGS.get("sentinel_route")),
        "steward_sentinel_route": effective_steward_sentinel_route(),
        "sentinel_base_url": SETTINGS.get("sentinel_base_url", ""),
        "sentinel_api_key": SETTINGS.get("sentinel_api_key", ""),
        "sentinel_model": SETTINGS.get("sentinel_model", ""),
        "window_toc_model": SETTINGS.get("window_toc_model", ""),
        "embedding_base_url": SETTINGS.get("embedding_base_url", ""),
        "embedding_api_key": SETTINGS.get("embedding_api_key", ""),
        "embedding_model": SETTINGS.get("embedding_model", ""),
        "image_gen_provider": SETTINGS.get("image_gen_provider", "existing"),
        "flowai_image_model": SETTINGS.get("flowai_image_model", "gpt_image2_5_flare"),
        "image_gen_base_url": SETTINGS.get("image_gen_base_url", ""),
        "image_gen_api_key": SETTINGS.get("image_gen_api_key", ""),
        "image_gen_model": SETTINGS.get("image_gen_model", ""),
        "luckin_mcp_enabled": SETTINGS.get("luckin_mcp_enabled", False),
        "luckin_mcp_token": SETTINGS.get("luckin_mcp_token", ""),
        "luckin_default_longitude": SETTINGS.get("luckin_default_longitude", ""),
        "luckin_default_latitude": SETTINGS.get("luckin_default_latitude", ""),
        "luckin_default_shop_keyword": SETTINGS.get("luckin_default_shop_keyword", ""),
        "custom_model_routes": normalize_custom_model_routes(SETTINGS.get("custom_model_routes")),
        "model_transport_modes": normalize_model_transport_modes(SETTINGS.get("model_transport_modes")),
        "siwc_base_url": get_siwc_base_url(),
        "siwc_usage_url": "https://chatgpt.com/settings/usage",
        "siwc_reasoning_effort": SETTINGS.get("siwc_reasoning_effort", "medium"),
        "codex_verbosity": normalize_codex_verbosity(SETTINGS.get("codex_verbosity")),
        "gemini_key_masked": mask(SETTINGS.get("gemini_key", "")),
        "vertex_key_masked": mask(SETTINGS.get("vertex_key", "")),
        "siliconflow_key_masked": mask(SETTINGS.get("siliconflow_key", "")),
        "deepseek_key_masked": mask(SETTINGS.get("deepseek_key", "")),
        "dtmaas_key_masked": mask(SETTINGS.get("dtmaas_key", "")),
        "minimax_tts_key_masked": mask(SETTINGS.get("minimax_tts_key", "")),
        "fish_tts_key_masked": mask(SETTINGS.get("fish_tts_key", "")),
        "gemini_free_key_masked": mask(SETTINGS.get("gemini_free_key", "")),
        "aipro_key_masked": mask(SETTINGS.get("aipro_key", "")),
        "tavily_api_key_masked": mask(SETTINGS.get("tavily_api_key", "")),
        "netease_music_u_masked": mask(SETTINGS.get("netease_music_u", "")),
        "sentinel_api_key_masked": mask(SETTINGS.get("sentinel_api_key", "")),
        "embedding_api_key_masked": mask(SETTINGS.get("embedding_api_key", "")),
        "codex_instructions_enabled": bool(SETTINGS.get("codex_instructions_enabled", True)),
        "codex_instructions_path": str(SETTINGS.get("codex_instructions_path", "") or ""),
    }

@router.put("/api/settings")
async def update_settings(body: SettingsUpdate):
    asr_config = {}
    if any(getattr(body, field) is not None for field in ASR_FIELDS):
        proposed = {field: getattr(body, field) if getattr(body, field) is not None else SETTINGS.get(field) for field in ASR_FIELDS}
        try:
            asr_config = normalize_asr_settings(proposed)
        except (ValueError, httpx.InvalidURL) as error:
            raise HTTPException(status_code=400, detail=str(error))
    image_fields = ("image_gen_base_url", "image_gen_api_key", "image_gen_model")
    image_config = {}
    if any(getattr(body, key) is not None for key in image_fields):
        image_config = {
            key: (getattr(body, key) if getattr(body, key) is not None else SETTINGS.get(key) or "").strip()
            for key in image_fields
        }
        if any(image_config.values()) and not all(image_config.values()):
            raise HTTPException(status_code=400, detail="请完整填写生图 API 地址、Key 和模型名，或全部清空以使用 Gemini")
        base_url = image_config["image_gen_base_url"]
        if base_url:
            try:
                parsed_url = httpx.URL(base_url)
                if parsed_url.scheme not in ("http", "https") or not parsed_url.host or parsed_url.query or parsed_url.fragment or parsed_url.userinfo:
                    raise ValueError("invalid base URL")
            except (httpx.InvalidURL, ValueError):
                raise HTTPException(status_code=400, detail="生图 API 地址须为 HTTP(S) 地址，不能包含账号、查询参数或片段")
    for field in (elevenlabs_tts.READ_MODEL_FIELD, elevenlabs_tts.EXPRESSIVE_MODEL_FIELD):
        value = getattr(body, field)
        if value is not None and value not in elevenlabs_tts.MODELS:
            raise HTTPException(400, "ElevenLabs 模型无效")
    for field in ("elevenlabs_aion_voice_id", "elevenlabs_connor_voice_id"):
        value = getattr(body, field)
        if value is not None and value.strip() and not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value.strip()):
            raise HTTPException(400, "ElevenLabs 音色 ID 格式不正确")
    if body.elevenlabs_tts_model is not None and not SETTINGS.get(elevenlabs_tts.EXPRESSIVE_MODEL_FIELD):
        # 旧客户端只写朗读模型时，先保存旧的主动语音选择，不能跟着变。
        SETTINGS[elevenlabs_tts.EXPRESSIVE_MODEL_FIELD] = elevenlabs_tts.model_for(expressive=True, settings=SETTINGS)
    for field in ("elevenlabs_tts_key", elevenlabs_tts.READ_MODEL_FIELD, elevenlabs_tts.EXPRESSIVE_MODEL_FIELD,
                  "elevenlabs_aion_voice_id", "elevenlabs_connor_voice_id"):
        value = getattr(body, field)
        if value is not None:
            SETTINGS[field] = value.strip()
    SETTINGS.update(image_config)
    if body.image_gen_provider is not None:
        SETTINGS['image_gen_provider'] = body.image_gen_provider
    if body.flowai_image_model is not None:
        SETTINGS['flowai_image_model'] = body.flowai_image_model
    if body.minimax_tts_model is not None and body.minimax_tts_model not in MINIMAX_TTS_MODELS:
        raise HTTPException(status_code=400, detail="MiniMax 语音模型无效")
    # 官方音色 ID 形如 `male-qn-qingse`、`Chinese (Mandarin)_Gentleman`、
    # `Cantonese_ProfessionalHost（M)`，含空格、圆括号和连字符。
    minimax_voice_pattern = re.compile(r"^[A-Za-z][A-Za-z0-9 _.()（）\-]{7,255}$")
    for field, label in (
        ("minimax_aion_voice_id", "第一个 MiniMax 音色 ID"),
        ("minimax_connor_voice_id", "第二个 MiniMax 音色 ID"),
    ):
        value = getattr(body, field)
        if value is not None and value.strip() and not minimax_voice_pattern.fullmatch(value.strip()):
            raise HTTPException(status_code=400, detail=f"{label}格式不正确")
    if body.expressive_voice_provider is not None:
        expressive_provider = body.expressive_voice_provider.strip().lower()
        if expressive_provider not in expressive_voice.PROVIDERS:
            raise HTTPException(status_code=400, detail="主动语音线路无效")
        SETTINGS["expressive_voice_provider"] = expressive_provider
    if body.elevenlabs_directive_mode is not None:
        directive_mode_value = body.elevenlabs_directive_mode.strip().lower()
        if directive_mode_value not in tts_director.MODES:
            raise HTTPException(status_code=400, detail="表演指导处理模式无效")
        SETTINGS[tts_director.MODE_FIELD] = directive_mode_value
    if body.elevenlabs_director_route is not None:
        director_route_value = body.elevenlabs_director_route.strip().lower()
        if director_route_value not in tts_director.ROUTES:
            raise HTTPException(status_code=400, detail="副导演模型线路无效")
        SETTINGS[tts_director.ROUTE_FIELD] = director_route_value
    luckin_changed = False
    if body.gemini_key is not None:
        SETTINGS["gemini_key"] = body.gemini_key
    if body.vertex_key is not None:
        SETTINGS["vertex_key"] = body.vertex_key.strip()
        refresh_custom_models()
    if body.siliconflow_key is not None:
        SETTINGS["siliconflow_key"] = body.siliconflow_key
    if body.deepseek_key is not None:
        SETTINGS["deepseek_key"] = body.deepseek_key.strip()
    if body.dtmaas_key is not None:
        SETTINGS["dtmaas_key"] = body.dtmaas_key.strip()
    if body.fable_cache is not None:
        SETTINGS["fable_cache"] = body.fable_cache
    if body.ai302_effort is not None:
        SETTINGS["ai302_effort"] = body.ai302_effort
    if body.siwc_base_url is not None:
        SETTINGS["siwc_base_url"] = (body.siwc_base_url or "").strip() or "http://127.0.0.1:18765"
    if body.minimax_tts_key is not None:
        SETTINGS["minimax_tts_key"] = body.minimax_tts_key.strip()
    if body.minimax_tts_model is not None:
        SETTINGS["minimax_tts_model"] = body.minimax_tts_model
    if body.minimax_aion_voice_id is not None:
        SETTINGS["minimax_aion_voice_id"] = body.minimax_aion_voice_id.strip()
    if body.minimax_connor_voice_id is not None:
        SETTINGS["minimax_connor_voice_id"] = body.minimax_connor_voice_id.strip()
    if body.fish_tts_model is not None and body.fish_tts_model not in FISH_TTS_MODELS:
        raise HTTPException(status_code=400, detail="Fish Audio 语音模型无效")
    # Fish Audio 的 reference_id 是 32 位十六进制的声音模型 ID。
    for field, label in (
        ("fish_aion_voice_id", "第一个 Fish Audio 音色 ID"),
        ("fish_connor_voice_id", "第二个 Fish Audio 音色 ID"),
    ):
        value = getattr(body, field)
        if value is not None and value.strip() and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value.strip()):
            raise HTTPException(status_code=400, detail=f"{label}格式不正确")
    for field in ("fish_tts_key", "fish_tts_model", "fish_aion_voice_id", "fish_connor_voice_id"):
        value = getattr(body, field)
        if value is not None:
            SETTINGS[field] = value.strip()
    if body.gemini_free_key is not None:
        SETTINGS["gemini_free_key"] = body.gemini_free_key
    if body.aipro_key is not None:
        SETTINGS["aipro_key"] = body.aipro_key
    if body.tavily_api_key is not None:
        SETTINGS["tavily_api_key"] = body.tavily_api_key
    if body.sentinel_route is not None:
        SETTINGS["sentinel_route"] = normalize_sentinel_route(body.sentinel_route)
    if body.steward_sentinel_route is not None:
        SETTINGS["steward_sentinel_route"] = normalize_steward_sentinel_route(body.steward_sentinel_route)
    if body.sentinel_base_url is not None:
        SETTINGS["sentinel_base_url"] = body.sentinel_base_url
    if body.sentinel_api_key is not None:
        SETTINGS["sentinel_api_key"] = body.sentinel_api_key
    if body.sentinel_model is not None:
        SETTINGS["sentinel_model"] = body.sentinel_model
    if body.window_toc_model is not None:
        SETTINGS["window_toc_model"] = body.window_toc_model.strip()
    if body.embedding_base_url is not None:
        SETTINGS["embedding_base_url"] = body.embedding_base_url
    if body.embedding_api_key is not None:
        SETTINGS["embedding_api_key"] = body.embedding_api_key
    if body.embedding_model is not None:
        SETTINGS["embedding_model"] = body.embedding_model
    if body.luckin_mcp_enabled is not None:
        luckin_changed = luckin_changed or SETTINGS.get("luckin_mcp_enabled") != body.luckin_mcp_enabled
        SETTINGS["luckin_mcp_enabled"] = body.luckin_mcp_enabled
    if body.luckin_mcp_token is not None:
        luckin_changed = luckin_changed or SETTINGS.get("luckin_mcp_token", "") != body.luckin_mcp_token
        SETTINGS["luckin_mcp_token"] = body.luckin_mcp_token
    if body.luckin_default_longitude is not None:
        SETTINGS["luckin_default_longitude"] = body.luckin_default_longitude
    if body.luckin_default_latitude is not None:
        SETTINGS["luckin_default_latitude"] = body.luckin_default_latitude
    if body.luckin_default_shop_keyword is not None:
        SETTINGS["luckin_default_shop_keyword"] = body.luckin_default_shop_keyword
    if body.custom_model_routes is not None:
        SETTINGS["custom_model_routes"] = normalize_custom_model_routes(body.custom_model_routes)
        refresh_custom_models()
    if body.codex_instructions_enabled is not None:
        SETTINGS["codex_instructions_enabled"] = bool(body.codex_instructions_enabled)
    if body.codex_instructions_path is not None:
        SETTINGS["codex_instructions_path"] = body.codex_instructions_path.strip()
    if body.codex_verbosity is not None:
        SETTINGS["codex_verbosity"] = normalize_codex_verbosity(body.codex_verbosity)
    if body.model_transport_modes is not None:
        SETTINGS["model_transport_modes"] = normalize_model_transport_modes(body.model_transport_modes)
    if body.netease_music_u is not None:
        old_mu = SETTINGS.get("netease_music_u", "")
        SETTINGS["netease_music_u"] = body.netease_music_u
        if body.netease_music_u != old_mu:
            # MUSIC_U 变更，重新登录 pyncm
            try:
                from music import reload_login
                reload_login()
            except Exception:
                pass
    SETTINGS.update(asr_config)
    save_settings(SETTINGS)
    if luckin_changed:
        try:
            from luckin import LUCKIN_SERVER_NAME
            from mcp_client import mcp_manager
            await mcp_manager.disconnect(LUCKIN_SERVER_NAME)
        except Exception:
            pass
    return {"ok": True}

# ── 温度设置 ──────────────────────────────────────
class TempUpdate(BaseModel):
    temperature: float

class SiwcEffortUpdate(BaseModel):
    native: bool = False
    scope: Literal["private", "room"] | None = None
    window_id: str | None = Field(None, min_length=1, max_length=200)
    reasoning_effort: str | None = None
    model_key: str | None = None

class CodexVerbosityUpdate(BaseModel):
    codex_verbosity: str = "high"

@router.put("/api/settings/temperature")
async def update_temperature(body: TempUpdate):
    SETTINGS["temperature"] = body.temperature
    save_settings(SETTINGS)
    return {"ok": True}



@router.put("/api/settings/siwc_reasoning_effort")
async def update_siwc_reasoning_effort(body: SiwcEffortUpdate):
    from reasoning_effort import KNOWN_EFFORT_TOKENS, normalize_effort_token, validate_effort_for_model

    effort = normalize_effort_token(body.reasoning_effort)
    if effort is not None:
        if body.model_key:
            check = validate_effort_for_model(body.model_key, effort, explicit=True)
            if check["error"]:
                raise HTTPException(400, check["error"])
            if check["capability"]["state"] == "unsupported":
                raise HTTPException(400, check["capability"].get("note") or f"模型「{body.model_key}」不支持推理强度设置")
        elif effort not in KNOWN_EFFORT_TOKENS:
            raise HTTPException(400, f"不支持的推理档位：{effort}")

    if body.scope is None and body.window_id is None and not body.native:
        changes = {"siwc_reasoning_effort": effort or ""}
    else:
        if not body.scope or not body.window_id:
            raise HTTPException(400, "缺少聊天窗口")
        from database import get_db
        table = "conversations" if body.scope == "private" else "chatroom_rooms"
        async with get_db() as db:
            if not await (await db.execute(f"SELECT 1 FROM {table} WHERE id=?", (body.window_id,))).fetchone():
                raise HTTPException(404, "聊天窗口不存在")
        saved = dict(SETTINGS.get("window_reasoning_efforts") or {})
        prefix = "302:" if body.native else ""
        key = f"{prefix}{body.scope}:{body.window_id}"
        if body.reasoning_effort is None:
            saved.pop(key, None)
        else:
            saved[key] = effort or ""
        changes = {"window_reasoning_efforts": saved}
    save_settings({**SETTINGS, **changes})
    SETTINGS.update(changes)
    return {"ok": True, "siwc_reasoning_effort": effort or ""}


@router.put("/api/settings/codex_verbosity")
async def update_codex_verbosity(body: CodexVerbosityUpdate):
    verbosity = normalize_codex_verbosity(body.codex_verbosity)
    SETTINGS["codex_verbosity"] = verbosity
    save_settings(SETTINGS)
    return {"ok": True, "codex_verbosity": verbosity}
# ── 视频通话开关 ──────────────────────────────────
@router.get("/api/settings/video-call")
async def get_video_call_setting():
    return {"video_call_enabled": SETTINGS.get("video_call_enabled", True)}

class VideoCallToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/video-call")
async def update_video_call_setting(body: VideoCallToggle):
    SETTINGS["video_call_enabled"] = body.enabled
    save_settings(SETTINGS)
    return {"ok": True, "video_call_enabled": body.enabled}

# ── AI 生图开关 ───────────────────────────────────
@router.get("/api/settings/image-gen")
async def get_image_gen_setting():
    return {"image_gen_enabled": SETTINGS.get("image_gen_enabled", False)}

class ImageGenToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/image-gen")
async def update_image_gen_setting(body: ImageGenToggle):
    SETTINGS["image_gen_enabled"] = body.enabled
    save_settings(SETTINGS)
    return {"ok": True, "image_gen_enabled": body.enabled}

# ── CLI 工具调用开关（Gemini CLI / Antigravity CLI） ─────────────────
# ── AI song generation toggle ─────────────────────────────────
@router.get("/api/settings/song-gen")
async def get_song_gen_setting():
    return {"song_gen_enabled": SETTINGS.get("song_gen_enabled", False)}

class SongGenToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/song-gen")
async def update_song_gen_setting(body: SongGenToggle):
    SETTINGS["song_gen_enabled"] = body.enabled
    save_settings(SETTINGS)
    return {"ok": True, "song_gen_enabled": body.enabled}

# ── 微信桥接设置 ─────────────────────────────────
class WeChatBridgeSettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    transport: Optional[str] = None
    webhook_url: Optional[str] = None
    webhook_token: Optional[str] = None
    inbound_token: Optional[str] = None
    openclaw_home: Optional[str] = None
    context_stale_seconds: Optional[int] = None


class WeChatBridgeBindingCreate(BaseModel):
    source_type: Optional[str] = None
    source_id: Optional[str] = None
    ttl_seconds: Optional[int] = None


@router.get("/api/settings/wechat-bridge")
async def get_wechat_bridge_setting():
    from wechat_bridge import public_wechat_bindings
    from wechat_mode import public_wechat_modes

    openclaw_accounts = []
    openclaw_status_error = ""
    try:
        from openclaw_weixin import summarize_accounts

        openclaw_accounts = summarize_accounts(SETTINGS.get("wechat_bridge_openclaw_home") or None)
    except Exception as exc:
        openclaw_status_error = str(exc)

    pending = SETTINGS.get("wechat_bridge_pending_bindings")
    if not isinstance(pending, dict):
        pending = {}
    return {
        "wechat_bridge_enabled": SETTINGS.get("wechat_bridge_enabled", False),
        "wechat_bridge_transport": SETTINGS.get("wechat_bridge_transport", "webhook"),
        "wechat_bridge_webhook_url": SETTINGS.get("wechat_bridge_webhook_url", ""),
        "wechat_bridge_webhook_token": SETTINGS.get("wechat_bridge_webhook_token", ""),
        "wechat_bridge_inbound_token": SETTINGS.get("wechat_bridge_inbound_token", ""),
        "wechat_bridge_openclaw_home": SETTINGS.get("wechat_bridge_openclaw_home", ""),
        "wechat_bridge_context_stale_seconds": SETTINGS.get("wechat_bridge_context_stale_seconds", 15 * 60),
        "wechat_bridge_last_send": SETTINGS.get("wechat_bridge_last_send"),
        "openclaw_accounts": openclaw_accounts,
        "openclaw_status_error": openclaw_status_error,
        "bindings": public_wechat_bindings(settings=SETTINGS),
        "modes": public_wechat_modes(SETTINGS),
        "pending_bindings": list(pending.values()),
    }


@router.put("/api/settings/wechat-bridge")
async def update_wechat_bridge_setting(body: WeChatBridgeSettingsUpdate):
    if body.enabled is not None:
        SETTINGS["wechat_bridge_enabled"] = bool(body.enabled)
    if body.transport is not None:
        transport = body.transport.strip().lower()
        if transport not in ("webhook", "openclaw"):
            raise HTTPException(status_code=400, detail="transport must be webhook or openclaw")
        SETTINGS["wechat_bridge_transport"] = transport
    if body.webhook_url is not None:
        SETTINGS["wechat_bridge_webhook_url"] = body.webhook_url.strip()
    if body.webhook_token is not None:
        SETTINGS["wechat_bridge_webhook_token"] = body.webhook_token.strip()
    if body.inbound_token is not None:
        SETTINGS["wechat_bridge_inbound_token"] = body.inbound_token.strip()
    if body.openclaw_home is not None:
        SETTINGS["wechat_bridge_openclaw_home"] = body.openclaw_home.strip()
    if body.context_stale_seconds is not None:
        SETTINGS["wechat_bridge_context_stale_seconds"] = max(60, int(body.context_stale_seconds))
    save_settings(SETTINGS)
    return {
        "ok": True,
        "wechat_bridge_enabled": SETTINGS.get("wechat_bridge_enabled", False),
        "wechat_bridge_transport": SETTINGS.get("wechat_bridge_transport", "webhook"),
        "wechat_bridge_webhook_url": SETTINGS.get("wechat_bridge_webhook_url", ""),
    }


@router.post("/api/settings/wechat-bridge/bindings")
async def create_wechat_bridge_binding(body: WeChatBridgeBindingCreate):
    from wechat_bridge import create_wechat_pending_binding, get_recorded_wechat_route

    route = get_recorded_wechat_route()
    source_type = (body.source_type or route.get("source_type") or "").strip()
    source_id = (body.source_id or route.get("source_id") or "").strip()
    if not source_type or not source_id:
        raise HTTPException(status_code=400, detail="source_type and source_id are required when no recent WeChat route exists")

    SETTINGS["wechat_bridge_enabled"] = True
    SETTINGS["wechat_bridge_transport"] = "openclaw"
    pending = create_wechat_pending_binding(
        source_type=source_type,
        source_id=source_id,
        ttl_seconds=body.ttl_seconds or 10 * 60,
        settings=SETTINGS,
    )
    save_settings(SETTINGS)
    return {
        "ok": True,
        "code": pending["code"],
        "source_type": pending["source_type"],
        "source_id": pending["source_id"],
        "expires_at": pending["expires_at"],
        "instruction": f"Send this in WeChat: bind {pending['code']}",
    }

@router.get("/api/settings/gemini-cli-tools")
async def get_gemini_cli_tools_setting():
    return {"gemini_cli_tools_enabled": SETTINGS.get("gemini_cli_tools_enabled", False)}

class GeminiCliToolsToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/gemini-cli-tools")
async def update_gemini_cli_tools_setting(body: GeminiCliToolsToggle):
    SETTINGS["gemini_cli_tools_enabled"] = body.enabled
    save_settings(SETTINGS)
    return {"ok": True, "gemini_cli_tools_enabled": body.enabled}

# ── 桌宠开关 ──────────────────────────────────────
@router.get("/api/settings/pet")
async def get_pet_setting():
    return {"pet_enabled": SETTINGS.get("pet_enabled", False)}

class PetToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/pet")
async def update_pet_setting(body: PetToggle):
    SETTINGS["pet_enabled"] = body.enabled
    save_settings(SETTINGS)
    return {"ok": True, "pet_enabled": body.enabled}

# ── 健康数据分享开关 ──────────────────────────────
@router.get("/api/settings/health-share")
async def get_health_share_setting():
    return {"health_share_enabled": SETTINGS.get("health_share_enabled", False)}

class HealthShareToggle(BaseModel):
    enabled: bool

@router.put("/api/settings/health-share")
async def update_health_share_setting(body: HealthShareToggle):
    SETTINGS["health_share_enabled"] = body.enabled
    save_settings(SETTINGS)
    await manager.broadcast({
        "type": "health_share_changed",
        "data": {"health_share_enabled": body.enabled},
    })
    await manager.broadcast({
        "type": "capability_config_changed",
        "data": {"key": "health_context", "enabled": body.enabled},
    })
    return {"ok": True, "health_share_enabled": body.enabled}

# ── 世界书 ────────────────────────────────────────
class WorldBookUpdate(BaseModel):
    ai_persona: str = ""
    user_persona: str = ""
    system_prompt: str = ""
    system_prompt_enabled: bool = True
    ai_name: str = "AI"
    user_name: str = "你"
    persona_schema_version: int = 1
    ai_persona_sections: Dict[str, str] = Field(default_factory=dict)
    user_persona_sections: Dict[str, str] = Field(default_factory=dict)
    creative_rules: str = ""
    persona_section_locks: Dict[str, Any] = Field(default_factory=dict)
    persona_evolution_enabled: bool = False
    persona_micro_anchor_enabled: Optional[bool] = None

class WorldBookVersionCreate(BaseModel):
    name: str
    snapshot: Optional[Dict[str, Any]] = None
    activate: bool = True

class WorldBookVersionActivate(BaseModel):
    auto_backup: bool = True

class WorldBookVersionRename(BaseModel):
    name: str

@router.get("/api/worldbook")
async def get_worldbook():
    return load_worldbook()

@router.put("/api/worldbook")
async def update_worldbook(body: WorldBookUpdate):
    current = load_worldbook()
    payload = body.model_dump() if hasattr(body, "model_dump") else body.dict()
    if payload.get("persona_micro_anchor_enabled") is None:
        payload.pop("persona_micro_anchor_enabled", None)
    current.update(payload)
    save_worldbook(current)
    versions_state = worldbook_versions.sync_active_version_if_exists(current)
    res: Dict[str, Any] = {"ok": True}
    if versions_state is not None:
        res["versions_state"] = versions_state
    return res

@router.get("/api/worldbook/versions")
async def list_worldbook_versions():
    return worldbook_versions.list_versions_state()

@router.post("/api/worldbook/versions")
async def create_worldbook_version(body: WorldBookVersionCreate):
    try:
        version, state, wb = worldbook_versions.create_version(
            body.name,
            snapshot_source=body.snapshot,
            activate=body.activate,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "version": version, "state": state, "worldbook": wb}

@router.post("/api/worldbook/versions/{version_id}/activate")
async def activate_worldbook_version(version_id: str, body: Optional[WorldBookVersionActivate] = None):
    auto_backup = True if body is None else bool(body.auto_backup)
    try:
        wb, state, backup_version = worldbook_versions.activate_version(
            version_id,
            auto_backup=auto_backup,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0]) if exc.args else "世界书版本不存在")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "worldbook": wb, "state": state, "backup_version": backup_version}

@router.patch("/api/worldbook/versions/{version_id}")
async def rename_worldbook_version(version_id: str, body: WorldBookVersionRename):
    try:
        version, state = worldbook_versions.rename_version(version_id, body.name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0]) if exc.args else "世界书版本不存在")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "version": version, "state": state}

@router.delete("/api/worldbook/versions/{version_id}")
async def delete_worldbook_version(version_id: str):
    try:
        state = worldbook_versions.delete_version(version_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc.args[0]) if exc.args else "世界书版本不存在")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "state": state}

# ── 聊天状态 ──────────────────────────────────────
@router.get("/api/chat_status")
async def get_chat_status_api():
    return load_chat_status()

# ── TTS 语音合成 ──────────────────────────────────
class TTSRequest(BaseModel):
    text: str
    voice: str = ""
    msg_id: Optional[str] = None


class TTSEnsureRequest(BaseModel):
    msg_id: str
    text: Optional[str] = None
    voice: Optional[str] = None
    sender: Optional[str] = None


def _safe_tts_msg_id(msg_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_\-]", "", msg_id or "")


def _ondemand_tts_cache_exists(msg_id: str) -> bool:
    safe_id = _safe_tts_msg_id(msg_id)
    if not safe_id:
        return False
    return (TTS_CACHE_DIR / f"{safe_id}_s0.mp3").exists()


def _normalize_ondemand_tts_sender(sender: Optional[str]) -> str:
    try:
        return residents.voice_actor(sender)
    except residents.IdentityError as exc:
        raise HTTPException(400, "不支持的发言者") from exc


def _resolve_ondemand_tts_voice(sender: Optional[str], voice: Optional[str]) -> str:
    role = _normalize_ondemand_tts_sender(sender)
    if voice and str(voice).strip():
        return str(voice).strip()
    try:
        from chatroom import load_chatroom_config
        cfg = load_chatroom_config()
        key = "tts_aion_voice" if role == "aion" else "tts_connor_voice"
        configured = (cfg.get(key) or "").strip()
        if configured:
            return configured
    except Exception:
        pass
    el_id = str(SETTINGS.get(f"elevenlabs_{role}_voice_id") or "").strip()
    if el_id:
        return f"elevenlabs:{el_id}"
    if role == "connor":
        el_id = str(SETTINGS.get("elevenlabs_aion_voice_id") or "").strip()
        if el_id:
            return f"elevenlabs:{el_id}"
    return ""


async def _lookup_message_for_ondemand_tts(msg_id: str):
    import aiosqlite
    from database import get_db

    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT content, role FROM messages WHERE id=?", (msg_id,))
        row = await cur.fetchone()
        if row:
            if row["role"] != "assistant":
                raise HTTPException(400, "该消息不是居民回复")
            return (row["content"] or ""), residents.private_author(row["role"])
        cur = await db.execute(
            "SELECT content, sender, room_id FROM chatroom_messages WHERE id=?",
            (msg_id,),
        )
        row = await cur.fetchone()
        if row:
            actor = residents.require_actor(row["sender"])
            await scenes.check_room(db, row["room_id"], actor)
            return (row["content"] or ""), actor
    return None, None


@router.post("/api/tts/ensure")
async def tts_ensure(body: TTSEnsureRequest):
    """Synthesize segmented TTS cache on demand when replay has no _s0 yet.

    Works even when chatroom/private auto TTS (tts_enabled) is off.
    """
    msg_id = _safe_tts_msg_id(body.msg_id)
    if not msg_id:
        return Response(
            content=json.dumps({"ok": False, "error": "msg_id 无效"}),
            status_code=400,
            media_type="application/json",
        )
    # 两个客户端都会同时附带正文和发言者，不能拿它们替代消息归属校验。
    db_text, sender = await _lookup_message_for_ondemand_tts(msg_id)
    if db_text is None:
        return Response(
            content=json.dumps({"ok": False, "error": "找不到该消息"}),
            status_code=404,
            media_type="application/json",
        )
    if body.sender is not None and _normalize_ondemand_tts_sender(body.sender) != sender:
        raise HTTPException(400, "发言者不匹配")
    if _ondemand_tts_cache_exists(msg_id):
        return {"ok": True, "cached": True}

    text = re.sub(r"<meta>.*?</meta>", "", db_text, flags=re.S).strip()
    if not text:
        return Response(
            content=json.dumps({"ok": False, "error": "消息文本为空"}),
            status_code=400,
            media_type="application/json",
        )

    voice = _resolve_ondemand_tts_voice(sender, body.voice)
    if not voice:
        return Response(
            content=json.dumps({"ok": False, "error": "未配置可用音色"}),
            status_code=400,
            media_type="application/json",
        )

    if voice.startswith("elevenlabs:") and not get_key("elevenlabs"):
        raise HTTPException(400, "未配置 ElevenLabs API Key")
    if voice.startswith(MINIMAX_VOICE_PREFIX) and not get_key("minimax"):
        return Response(
            content=json.dumps({"ok": False, "error": "未配置 MiniMax 订阅 Key"}),
            status_code=400,
            media_type="application/json",
        )
    if voice.startswith(FISH_VOICE_PREFIX) and not get_key("fish"):
        return Response(
            content=json.dumps({"ok": False, "error": "未配置 Fish Audio API Key"}),
            status_code=400,
            media_type="application/json",
        )
    if not voice.startswith(("edge:", MINIMAX_VOICE_PREFIX, FISH_VOICE_PREFIX, "elevenlabs:")) and not get_key("siliconflow"):
        return Response(
            content=json.dumps({"ok": False, "error": "未配置硅基流动 API Key"}),
            status_code=400,
            media_type="application/json",
        )

    try:
        from tts import synthesize_message_tts

        await synthesize_message_tts(msg_id, text, voice, manager)
        if not _ondemand_tts_cache_exists(msg_id):
            return Response(
                content=json.dumps({"ok": False, "error": "语音合成失败，未生成缓存"}),
                status_code=502,
                media_type="application/json",
            )
        return {"ok": True, "cached": False}
    except HTTPException:
        raise
    except Exception as e:
        return Response(
            content=json.dumps({"ok": False, "error": str(e)}),
            status_code=500,
            media_type="application/json",
        )


@router.post("/api/tts")
async def tts_synthesize(body: TTSRequest):
    if body.voice.startswith("elevenlabs:") and not get_key("elevenlabs"):
        raise HTTPException(400, "未配置 ElevenLabs API Key")
    if body.voice.startswith(MINIMAX_VOICE_PREFIX) and not get_key("minimax"):
        return Response(content=json.dumps({"error": "未配置 MiniMax 订阅 Key"}), status_code=400, media_type="application/json")
    if body.voice.startswith(FISH_VOICE_PREFIX) and not get_key("fish"):
        return Response(content=json.dumps({"error": "未配置 Fish Audio API Key"}), status_code=400, media_type="application/json")
    if not body.voice.startswith(("edge:", MINIMAX_VOICE_PREFIX, FISH_VOICE_PREFIX, "elevenlabs:")) and not get_key("siliconflow"):
        return Response(content=json.dumps({"error": "未配置硅基流动 API Key"}), status_code=400, media_type="application/json")
    if not body.text.strip():
        return Response(content=json.dumps({"error": "文本不能为空"}), status_code=400, media_type="application/json")
    if not body.voice:
        return Response(content=json.dumps({"error": "未选择语音"}), status_code=400, media_type="application/json")
    try:
        audio_data = await _request_tts_audio(body.text.strip(), body.voice)
        if not audio_data:
            return Response(content=json.dumps({"error": "语音合成失败，请稍后重试"}), status_code=502, media_type="application/json")
        # 如果提供了 msg_id，将音频缓存到服务器
        if body.msg_id:
            import re
            safe_id = re.sub(r'[^a-zA-Z0-9_\-]', '', body.msg_id)
            if safe_id:
                cache_path = TTS_CACHE_DIR / f"{safe_id}.mp3"
                cache_path.write_bytes(audio_data)
                cleanup_tts_cache_dir(TTS_CACHE_DIR, TTS_CACHE_MAX_BYTES, skip={cache_path})
        return Response(content=audio_data, media_type="audio/mpeg")
    except Exception as e:
        return Response(content=json.dumps({"error": str(e)}), status_code=500, media_type="application/json")

@router.get("/api/tts/segments/{msg_id}")
async def tts_segments(msg_id: str):
    from theater_tts_cache import list_message_audio_segments
    if not re.fullmatch(r"[A-Za-z0-9_-]+", msg_id):
        raise HTTPException(400, "Invalid message id")
    return {"urls": [f"/api/tts/audio/{path.stem}"
                     for _, path in list_message_audio_segments(msg_id, TTS_CACHE_DIR)]}


class ExpressiveVoiceRetryRequest(BaseModel):
    msg_id: str
    scope: Optional[Literal["private", "chatroom"]] = None


@router.post("/api/tts/expressive-retry")
async def retry_expressive_voice(body: ExpressiveVoiceRetryRequest):
    try:
        message = await expressive_voice.retry_message(body.msg_id, manager, scope=body.scope)
    except expressive_voice.ExpressiveVoiceNotFoundError as exc:
        raise HTTPException(404, str(exc)) from None
    except expressive_voice.ExpressiveVoiceConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True, "message": message}


@router.head("/api/tts/audio/{msg_id}")
@router.get("/api/tts/audio/{msg_id}")
async def tts_audio(msg_id: str, request: Request):
    import re
    safe_id = re.sub(r'[^a-zA-Z0-9_\-]', '', msg_id)
    if not safe_id:
        return Response(status_code=404)
    if request.method == "GET" and safe_id == msg_id:
        from tts_live_audio import live_response
        live = live_response(safe_id)
        if live is not None:
            return live
    cache_path = TTS_CACHE_DIR / f"{safe_id}.mp3"
    is_expressive = safe_id.endswith('_expressive')
    if is_expressive:
        saved_path = EXPRESSIVE_VOICE_DIR / f"{safe_id}.mp3"
        if saved_path.exists():
            cache_path = saved_path
    if not cache_path.exists():
        return Response(status_code=404)
    # 主动语音是私有录音，代理既不共享缓存，也不要改写 Range 正文。
    headers = {"Cache-Control": "private, no-store, no-transform"} if is_expressive else None
    return FileResponse(cache_path, media_type="audio/mpeg", filename=f"{safe_id}.mp3", headers=headers)

@router.head("/api/theater/tts/audio/{msg_id}")
@router.get("/api/theater/tts/audio/{msg_id}")
async def theater_tts_audio(msg_id: str):
    import re
    safe_id = re.sub(r'[^a-zA-Z0-9_\-]', '', msg_id)
    if not safe_id:
        return Response(status_code=404)
    cache_path = THEATER_TTS_CACHE_DIR / f"{safe_id}.mp3"
    if not cache_path.exists():
        return Response(status_code=404)
    return FileResponse(cache_path, media_type="audio/mpeg", filename=f"{safe_id}.mp3")

@router.get("/api/tts/voices")
async def tts_voice_list():
    eleven_voices = []
    eleven_error = ""
    selected_eleven_ids = list(dict.fromkeys(
        voice_id for sender in ("aion", "connor")
        if (voice_id := str(SETTINGS.get(f"elevenlabs_{sender}_voice_id") or "").strip())
    ))
    if SETTINGS.get("elevenlabs_tts_key") and selected_eleven_ids:
        catalog = {}
        try:
            catalog = {v["uri"]: v for v in await elevenlabs_tts.list_voices()}
        except RuntimeError as exc:
            eleven_error = str(exc)
        for voice_id in selected_eleven_ids:
            uri = elevenlabs_tts.VOICE_PREFIX + voice_id
            eleven_voices.append(catalog.get(uri) or {"uri": uri, "customName": voice_id, "provider": "elevenlabs"})
    edge_voices = [v for v in EDGE_VOICES if v["uri"] in SETTINGS.get("edge_tts_favorites", [])]
    try:
        from chatroom import get_chatroom_names
        _user_name, aion_name, connor_name = get_chatroom_names()
    except Exception:
        aion_name, connor_name = "AI", "第二AI"
    minimax_voices = []
    if get_key("minimax"):
        for voice_id, name in (
            (str(SETTINGS.get("minimax_aion_voice_id") or "").strip(), aion_name),
            (str(SETTINGS.get("minimax_connor_voice_id") or "").strip(), connor_name),
        ):
            if voice_id:
                minimax_voices.append({
                    "uri": f"{MINIMAX_VOICE_PREFIX}{voice_id}",
                    "customName": f"{name} · 克隆音色",
                    "provider": "minimax",
                })
    fish_voices = []
    if get_key("fish"):
        for voice_id, name in (
            (str(SETTINGS.get("fish_aion_voice_id") or "").strip(), aion_name),
            (str(SETTINGS.get("fish_connor_voice_id") or "").strip(), connor_name),
        ):
            if voice_id:
                fish_voices.append({
                    "uri": f"{FISH_VOICE_PREFIX}{voice_id}",
                    "customName": f"{name} · Fish Audio",
                    "provider": "fish",
                })
    paid_voices = minimax_voices + fish_voices + eleven_voices + edge_voices
    key = get_key("siliconflow")
    if not key:
        return {"voices": paid_voices, "error": eleven_error}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                "https://api.siliconflow.cn/v1/audio/voice/list",
                headers={"Authorization": f"Bearer {key}"}
            )
        if resp.status_code != 200:
            return {"voices": paid_voices, "error": "硅基流动音色暂时不可用。" + eleven_error}
        data = resp.json()
        voices = data.get("result") or data.get("voices") or data.get("data") or []
        return {"voices": [{**v, "provider": "siliconflow"} for v in voices] + paid_voices, "error": eleven_error}
    except Exception as e:
        return {"voices": paid_voices, "error": "硅基流动音色暂时不可用。" + eleven_error}


@router.get("/api/tts/elevenlabs-voices")
async def elevenlabs_voice_catalog():
    try:
        return {"voices": await elevenlabs_tts.list_voices()}
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from None


@router.get("/api/tts/minimax-voices")
async def minimax_voice_catalog():
    """MiniMax 预置系统音色清单；未配置 Key 时返回空列表。"""
    if not get_key("minimax"):
        return {"voices": [], "error": "未配置 MiniMax Key"}
    voices = await list_minimax_system_voices()
    return {"voices": voices, "error": "" if voices else "MiniMax 音色列表暂时不可用，请稍后重试"}


@router.get("/api/tts/edge-voices")
async def edge_voice_catalog():
    favorites = SETTINGS.get("edge_tts_favorites", [])
    return {"voices": [{**v, "favorite": v["uri"] in favorites} for v in EDGE_VOICES]}


class EdgeVoiceFavorite(BaseModel):
    voice: str
    favorite: bool


@router.put("/api/tts/edge-voices")
async def set_edge_voice_favorite(body: EdgeVoiceFavorite):
    if body.voice not in {v["uri"] for v in EDGE_VOICES}:
        raise HTTPException(400, "请选择列表中的 Edge 音色")
    favorites = set(SETTINGS.get("edge_tts_favorites", []))
    if body.favorite:
        favorites.add(body.voice)
    else:
        favorites.discard(body.voice)
    updated = {**SETTINGS, "edge_tts_favorites": [v["uri"] for v in EDGE_VOICES if v["uri"] in favorites]}
    save_settings(updated)
    SETTINGS["edge_tts_favorites"] = updated["edge_tts_favorites"]
    return await edge_voice_catalog()


# ── SIWC sidecar (ChatGPT plan usage) ──────────────
@router.get("/api/siwc/health")
async def siwc_health():
    base = get_siwc_base_url()
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{base}/health")
            data = resp.json() if resp.status_code == 200 else {"ok": False, "status": resp.status_code, "body": resp.text[:500]}
            return {"ok": resp.status_code == 200, "base_url": base, "sidecar": data}
    except Exception as exc:
        return {"ok": False, "base_url": base, "error": str(exc), "hint": "请先启动 D:\\AionsHome-siwc-sidecar 的 npm run serve"}


@router.get("/api/siwc/session")
async def siwc_session():
    base = get_siwc_base_url()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{base}/session")
            if resp.status_code != 200:
                raise HTTPException(resp.status_code, resp.text[:500] or "sidecar session failed")
            data = resp.json()
            data["base_url"] = base
            data.setdefault("usageUrl", "https://chatgpt.com/settings/usage")
            return data
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, f"无法连接 SIWC sidecar ({base}): {exc}")


@router.post("/api/siwc/signin")
async def siwc_signin():
    """Trigger Continue with ChatGPT on the sidecar (opens system browser)."""
    base = get_siwc_base_url()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{base}/signin")
            body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {"raw": resp.text[:500]}
            return {"ok": resp.status_code in (200, 202), "status_code": resp.status_code, "base_url": base, "sidecar": body,
                    "usageUrl": "https://chatgpt.com/settings/usage"}
    except Exception as exc:
        raise HTTPException(503, f"无法连接 SIWC sidecar ({base}): {exc}")


@router.get("/api/siwc/models")
async def siwc_models():
    base = get_siwc_base_url()
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{base}/models")
            if resp.status_code != 200:
                raise HTTPException(resp.status_code, resp.text[:500] or "sidecar models failed")
            return resp.json()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, f"无法连接 SIWC sidecar ({base}): {exc}")

