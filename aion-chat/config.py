"""
全局配置：路径、常量、settings / worldbook / chat_status 读写
"""

import atexit, json, math, os, re, shutil, sys, tempfile, threading, time
from pathlib import Path
from vertex_route import VERTEX_CREDENTIALS_PATH, VERTEX_MODELS, VERTEX_US_ADC_PATH, vertex_us_project

# ── 路径 ─────────────────────────────────────────
BASE_DIR = Path(__file__).parent
PUBLIC_DIR = BASE_DIR.parent / "public"
LIVE_DATA_DIR = BASE_DIR / "data"
RESTORE_PENDING_DIR = ".restore-pending"
_env_data_dir = os.environ.get("AIONSHOME_DATA_DIR", "").strip()


def _is_test_process() -> bool:
    entrypoint = Path(str(sys.argv[0] or "")).name.lower()
    return (
        "unittest" in sys.modules
        or "pytest" in sys.modules
        or entrypoint.startswith("test_")
        or "pytest" in entrypoint
        or "unittest" in entrypoint
    )


def _preferred_test_temp_dir() -> str | None:
    """优先将测试临时目录放在仓库所在非系统盘（如 D:\\Temp），避免占满 C 盘空间。"""
    drive = BASE_DIR.drive
    if not drive or drive.upper() == "C:":
        return None
    candidate = Path(f"{drive}\\Temp")
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        return str(candidate)
    except OSError:
        return None


if _env_data_dir and (not _is_test_process() or Path(_env_data_dir).resolve() != LIVE_DATA_DIR.resolve()): DATA_DIR = Path(_env_data_dir).resolve(); DB_PATH = DATA_DIR / "chat.db"
elif _is_test_process():
    _TEST_DB_DIR = Path(tempfile.mkdtemp(prefix=f"aionshome-tests-{os.getpid()}-", dir=_preferred_test_temp_dir()))
    atexit.register(shutil.rmtree, _TEST_DB_DIR, ignore_errors=True)
    os.environ["AIONSHOME_DATA_DIR"] = str(_TEST_DB_DIR); DATA_DIR = _TEST_DB_DIR; DB_PATH = DATA_DIR / "chat.db"
else:
    DATA_DIR = LIVE_DATA_DIR; DB_PATH = DATA_DIR / "chat.db"
DATA_DIR.mkdir(parents=True, exist_ok=True)
_IS_ISOLATED_DATA_DIR = _is_test_process() or (DATA_DIR.resolve() != LIVE_DATA_DIR.resolve())
UPLOADS_DIR = DATA_DIR / "uploads"
UPLOADS_DIR.mkdir(exist_ok=True)
IMAGE_ANCHORS_DIR = DATA_DIR / "image_anchors"
IMAGE_ANCHORS_DIR.mkdir(exist_ok=True)
ALBUM_DIR = DATA_DIR / "album"
ALBUM_IMAGES_DIR = ALBUM_DIR / "images"
ALBUM_IMAGES_DIR.mkdir(parents=True, exist_ok=True)
SONGS_DIR = DATA_DIR / "songs"
SONGS_DIR.mkdir(exist_ok=True)
CODEX_UPLOADS_DIR = (DATA_DIR / "connor_uploads") if _IS_ISOLATED_DATA_DIR else (BASE_DIR.parent / "Connor-Codex" / "uploads")
CODEX_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
CHATS_DIR = DATA_DIR / "chats"
CHATS_DIR.mkdir(exist_ok=True)
SCREENSHOTS_DIR = DATA_DIR / "screenshots"
SCREENSHOTS_DIR.mkdir(exist_ok=True)
MONITOR_LOGS_DIR = DATA_DIR / "monitor_logs"
MONITOR_LOGS_DIR.mkdir(exist_ok=True)
TTS_CACHE_DIR = DATA_DIR / "tts_cache"
TTS_CACHE_DIR.mkdir(exist_ok=True)
TTS_CACHE_MAX_BYTES = 500 * 1024 * 1024
# Directed speech is a keepsake, not an evictable playback cache.
EXPRESSIVE_VOICE_DIR = DATA_DIR / "voice_keepsakes"
EXPRESSIVE_VOICE_DIR.mkdir(exist_ok=True)
THEATER_TTS_CACHE_DIR = DATA_DIR / "theater_tts_cache"
THEATER_TTS_CACHE_DIR.mkdir(exist_ok=True)
THEATER_TTS_SEGMENT_DELETE_DELAY_SECONDS = 2 * 60 * 60
DIARY_TTS_CACHE_DIR = DATA_DIR / "diary_tts_cache"
DIARY_TTS_CACHE_DIR.mkdir(exist_ok=True)

SETTINGS_PATH = DATA_DIR / "settings.json"
WORLDBOOK_PATH = DATA_DIR / "worldbook.json"
CHAT_STATUS_PATH = DATA_DIR / "chat_status.json"
CAM_CONFIG_PATH = DATA_DIR / "cam_config.json"
DIGEST_ANCHOR_PATH = DATA_DIR / "digest_anchor.json"
INDEX_PATH = CHATS_DIR / "_index.json"


def atomic_write_json(
    path: Path | str,
    data,
    *,
    indent: int | None = 2,
    default=None,
) -> None:
    """以同目录唯一临时文件 + fsync + os.replace 原子写入 JSON，避免断电或强杀留下半截文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=indent, default=default)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


# ── Settings ─────────────────────────────────────
def load_settings():
    if SETTINGS_PATH.exists():
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            settings = json.load(f)
        if settings.get('flowai_image_model') == 'jimeng_imgref_v4.5':
            settings['flowai_image_model'] = 'seedream_5_0_flash'
        return settings
    keys = {"gemini_key": "", "siliconflow_key": "", "gemini_free_key": "", "aipro_key": ""}
    txt = BASE_DIR.parent / "所需要的API.txt"
    if not _IS_ISOLATED_DATA_DIR and txt.exists():
        with open(txt, "r", encoding="utf-8") as f:
            for line in f:
                if "gemini-api" in line.lower():
                    keys["gemini_key"] = line.split("：")[-1].strip()
                elif "硅基流动" in line.lower() and "api" in line.lower():
                    keys["siliconflow_key"] = line.split("：")[-1].strip()
    save_settings(keys)
    return keys

def save_settings(data: dict):
    atomic_write_json(SETTINGS_PATH, data)

SETTINGS = load_settings()


def window_effort_explicit(kind, window_id, *, native=False) -> str | None:
    """仅返回该窗口显式保存过的推理档位；未单独设置时返回 None。"""
    saved = SETTINGS.get("window_reasoning_efforts") or {}
    prefix = "302:" if native else ""
    val = saved.get(f"{prefix}{kind}:{window_id}")
    if val is None:
        return None
    clean = str(val).strip().lower()
    return clean or None


def window_effort(kind, window_id, *, native=False):
    """未设置的窗口继承原全局默认值，私聊和聊天室的同名 ID 不互通。"""
    explicit = window_effort_explicit(kind, window_id, native=native)
    if explicit is not None:
        return explicit
    return SETTINGS.get("ai302_effort", "high") if native else SETTINGS.get("siwc_reasoning_effort", "medium")


def qq_social_autostart_enabled() -> bool:
    """QQ 群聊是否随小家自动启动。

    关闭后小家不再守护 QQ worker（不拉起、不保活）；
    用户在「QQ 群聊」页手动点连接时仍会按需启动。
    """
    return bool(SETTINGS.get("qq_social_autostart", True))


def siwc_autostart_enabled() -> bool:
    """SIWC sidecar 是否随小家自动启动。

    现在主线走 Codex app server，SIWC 用不上；关掉后重启脚本不再拉起 sidecar，
    功能本身保留（设置改回 true，或手动跑 scripts/start-siwc-sidecar.ps1）。
    """
    return bool(SETTINGS.get("siwc_autostart", True))


SENTINEL_ROUTES = {"original", "codex_luna", "codex_luna_6", "dtmaas_ds_flash"}
STEWARD_SENTINEL_ROUTES = {"", "follow_global", "dtmaas_ds_flash", "codex_luna_6", "codex_luna", "original"}
CODEX_VERBOSITY_LEVELS = ("low", "medium", "high")


def normalize_sentinel_route(value) -> str:
    route = str(value or "original").strip().lower()
    return route if route in SENTINEL_ROUTES else "original"


def normalize_steward_sentinel_route(value) -> str:
    route = str(value or "").strip().lower()
    return route if route in STEWARD_SENTINEL_ROUTES else ""


def normalize_codex_verbosity(value, default: str = "high") -> str:
    """将 Codex 输出详略度归一化为 low/medium/high，默认保持 high。"""
    fallback = str(default or "high").strip().lower()
    if fallback not in CODEX_VERBOSITY_LEVELS:
        fallback = "high"
    verbosity = str(value or "").strip().lower()
    return verbosity if verbosity in CODEX_VERBOSITY_LEVELS else fallback

def get_key(provider: str) -> str:
    if provider == "302.ai":
        return (os.getenv("AIONSHOME_302_API_KEY") or "").strip()
    if provider == "elevenlabs":
        return SETTINGS.get("elevenlabs_tts_key", "")
    if provider == "gemini":
        return SETTINGS.get("gemini_key", "")
    if provider == "vertex":
        return _clean_text(SETTINGS.get("vertex_key", ""))
    if provider == "gemini_free":
        return SETTINGS.get("gemini_free_key", "") or SETTINGS.get("gemini_key", "")
    if provider == "aipro":
        return SETTINGS.get("aipro_key", "")
    if provider == "deepseek":
        return _clean_text(SETTINGS.get("deepseek_key", "")) or _clean_text(os.getenv("DEEPSEEK_API_KEY", ""))
    if provider == "minimax":
        return _clean_text(SETTINGS.get("minimax_tts_key", "")) or _clean_text(os.getenv("MINIMAX_API_KEY", ""))
    if provider == "dtmaas":
        return (
            _clean_text(SETTINGS.get("dtmaas_key", ""))
            or _clean_text(os.getenv("AIONSHOME_DTMAAS_API_KEY", ""))
            or _clean_text(os.getenv("DTMAAS_API_KEY", ""))
        )
    if provider == "fish":
        return SETTINGS.get("fish_tts_key", "")
    return SETTINGS.get("siliconflow_key", "")

def get_sentinel_config(route_override: str | None = None) -> dict:
    """
    返回哨兵模型配置。支持 Luna（Codex 登录态）、DTMaaS DeepSeek V4.1 Flash（low）及原线路。
    """
    route = normalize_sentinel_route(
        route_override if route_override is not None else SETTINGS.get("sentinel_route")
    )
    if route in ("codex_luna", "codex_luna_6"):
        return {
            "route": route,
            "provider": "codex",
            "base_url": "",
            "api_key": "",
            "model": "gpt-6-luna" if route == "codex_luna_6" else "gpt-5.6-luna",
            "reasoning_effort": "none",
            "use_openai": False,
            "ready": True,
        }
    if route == "dtmaas_ds_flash":
        base_url = (os.getenv("AIONSHOME_DTMAAS_BASE_URL") or "https://maas-api.antdigital.com/v1").strip().rstrip("/")
        api_key = get_key("dtmaas")
        return {
            "route": "dtmaas_ds_flash",
            "provider": "dtmaas",
            "base_url": base_url,
            "api_key": api_key,
            "model": "deepseek-v4.1-flash-1214",
            "reasoning_effort": "low",
            "use_openai": True,
            "ready": bool(api_key),
        }

    base_url = SETTINGS.get("sentinel_base_url", "").strip()
    api_key = SETTINGS.get("sentinel_api_key", "").strip()
    model = SETTINGS.get("sentinel_model", "").strip()
    if base_url and api_key:
        # 自定义中转站 / 硅基流动等 OpenAI 兼容
        return {
            "route": "original",
            "provider": "openai_compatible",
            "base_url": base_url.rstrip("/"),
            "api_key": api_key,
            "model": model or "Qwen/Qwen3.6-35B-A3B",
            "use_openai": True,
            "ready": True,
        }
    # 默认走 Gemini 原生
    gemini_key = get_key("gemini_free")
    return {
        "route": "original",
        "provider": "gemini",
        "base_url": "",
        "api_key": gemini_key,
        "model": model or "gemini-3.1-flash-lite",
        "use_openai": False,
        "ready": bool(gemini_key),
    }


def effective_steward_sentinel_route() -> str:
    """事务整理当前生效的模型线路标识：未显式配置时优先 DTMaaS DeepSeek V4.1 Flash（有 Key 时）。"""
    saved = normalize_steward_sentinel_route(SETTINGS.get("steward_sentinel_route"))
    if saved:
        return saved
    return "dtmaas_ds_flash" if get_key("dtmaas") else "follow_global"


def get_steward_sentinel_config() -> dict:
    """返回事务整理模型配置：默认优先 DTMaaS DeepSeek V4.1 Flash（low），缺 Key 时回落全局哨兵。"""
    route = effective_steward_sentinel_route()
    if route == "follow_global":
        return get_sentinel_config()
    cfg = get_sentinel_config(route)
    if cfg.get("ready") or SETTINGS.get("steward_sentinel_route"):
        return cfg
    return get_sentinel_config()

def get_embedding_config() -> dict:
    """
    返回向量模型配置。
    若用户配置了自定义 URL，走 OpenAI 兼容格式；否则走 Gemini 原生 API。
    返回: {"base_url": str, "api_key": str, "model": str, "use_openai": bool}
    """
    base_url = SETTINGS.get("embedding_base_url", "").strip()
    api_key = SETTINGS.get("embedding_api_key", "").strip()
    model = SETTINGS.get("embedding_model", "").strip()
    if base_url and api_key:
        return {
            "base_url": base_url.rstrip("/"),
            "api_key": api_key,
            "model": model or "Qwen/Qwen3-Embedding-8B",
            "use_openai": True,
        }
    # 默认走 Gemini 原生
    return {
        "base_url": "",
        "api_key": get_key("gemini_free"),
        "model": model or "gemini-embedding-001",
        "use_openai": False,
    }

# ── Worldbook ────────────────────────────────────
def _default_worldbook() -> dict:
    return {
        "ai_persona": "",
        "user_persona": "",
        "system_prompt": "",
        "system_prompt_enabled": True,
        "ai_name": "AI",
        "user_name": "你",
        "persona_schema_version": 1,
        "ai_persona_sections": {},
        "user_persona_sections": {},
        "creative_rules": "",
        "persona_section_locks": {},
        "persona_evolution_enabled": False,
        "persona_micro_anchor_enabled": False,
    }

def private_ai_name() -> str:
    try:
        return (load_worldbook().get("ai_name") or "").strip() or "AI"
    except Exception:
        return "AI"


def load_worldbook():
    defaults = _default_worldbook()
    if WORLDBOOK_PATH.exists():
        try:
            data = json.loads(WORLDBOOK_PATH.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                defaults.update(data)
                return defaults
        except:
            pass
    return defaults

def save_worldbook(data: dict):
    atomic_write_json(WORLDBOOK_PATH, data)


# ── Local Codex Custom Instructions ──────────────
CODEX_INSTRUCTIONS_HEADER = "[本地个性化通用指令 / 底色设定]"


def load_codex_custom_instructions(settings: dict | None = None, force_read: bool = False) -> str:
    """读取本地 Codex 个性化通用指令文件（如果已启用）。
    自动读取 ~/.codex/AGENTS.md 以及 config.toml 中的 model_instructions_file（如 base-instructions.md）。
    在测试进程中默认不读取外部实际文件（除非 force_read=True 或显式指定了路径）。
    """
    cfg = settings if settings is not None else SETTINGS
    enabled = cfg.get("codex_instructions_enabled", True)
    if not enabled:
        return ""

    custom_path_str = (cfg.get("codex_instructions_path") or "").strip()
    if custom_path_str:
        target_path = Path(custom_path_str).expanduser()
        if target_path.is_file():
            try:
                content = target_path.read_text(encoding="utf-8", errors="replace").strip()
                if content:
                    return content
            except Exception:
                pass
        return ""

    # 测试进程隔离：如果不强制读取且未显式指定路径，测试进程不读取外部本地文件，确保测试确定性
    if _is_test_process() and not force_read and not os.environ.get("AIONSHOME_LOAD_CODEX_INSTRUCTIONS"):
        return ""

    codex_home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    instructions_parts: list[str] = []
    read_paths: set[Path] = set()

    # 1. 读取 Codex 全局 AGENTS.md（在 Codex 原生开窗口聊天时每次必读的全局指令）
    global_agents_md = Path(codex_home) / "AGENTS.md"
    if global_agents_md.is_file():
        try:
            content = global_agents_md.read_text(encoding="utf-8", errors="replace").strip()
            if content:
                instructions_parts.append(content)
                read_paths.add(global_agents_md.resolve())
        except Exception:
            pass

    # 2. 读取 ~/.codex/config.toml 中指定的 model_instructions_file（如 base-instructions.md）
    config_toml = Path(codex_home) / "config.toml"
    found_mif = False
    if config_toml.is_file():
        try:
            import tomllib
            with open(config_toml, "rb") as f:
                toml_data = tomllib.load(f)
            mif = toml_data.get("model_instructions_file")
            if mif:
                p = Path(mif).expanduser()
                if not p.is_absolute():
                    p = Path(codex_home) / p
                if p.is_file():
                    found_mif = True
                    resolved = p.resolve()
                    if resolved not in read_paths:
                        content = p.read_text(encoding="utf-8", errors="replace").strip()
                        if content:
                            instructions_parts.append(content)
                            read_paths.add(resolved)
        except Exception:
            try:
                raw = config_toml.read_text(encoding="utf-8", errors="replace")
                match = re.search(r"""model_instructions_file\s*=\s*['"]([^'"]+)['"]""", raw)
                if match:
                    p = Path(match.group(1)).expanduser()
                    if not p.is_absolute():
                        p = Path(codex_home) / p
                    if p.is_file():
                        found_mif = True
                        resolved = p.resolve()
                        if resolved not in read_paths:
                            content = p.read_text(encoding="utf-8", errors="replace").strip()
                            if content:
                                instructions_parts.append(content)
                                read_paths.add(resolved)
            except Exception:
                pass

    # 3. 若未通过 config.toml 找到文件，兜底探测 base-instructions.md 或 instructions.md
    if not found_mif:
        for fallback_name in ("base-instructions.md", "instructions.md"):
            candidate = Path(codex_home) / fallback_name
            if candidate.is_file():
                resolved = candidate.resolve()
                if resolved not in read_paths:
                    try:
                        content = candidate.read_text(encoding="utf-8", errors="replace").strip()
                        if content:
                            instructions_parts.append(content)
                            read_paths.add(resolved)
                            break
                    except Exception:
                        pass

    return "\n\n".join(instructions_parts).strip()
# ── Chat Status ──────────────────────────────────
def load_chat_status() -> dict:
    if CHAT_STATUS_PATH.exists():
        try:
            return json.loads(CHAT_STATUS_PATH.read_text(encoding='utf-8'))
        except:
            pass
    return {"status": "", "updated_at": 0}

def save_chat_status(status: str):
    data = {"status": status, "updated_at": time.time()}
    atomic_write_json(CHAT_STATUS_PATH, data)

# ── Digest Anchor ────────────────────────────────
# 锚点文件被写坏过一次：读取失败若当成「从未总结过」，整张 messages 表会重新
# 进入 digest 取数范围，造成大面积重复总结。所以主文件之外再留一份备份值，
# 写入也改成「临时文件 + 原子替换」，避免进程中途被杀留下半截 JSON。
DIGEST_ANCHOR_BACKUP_PATH = DIGEST_ANCHOR_PATH.with_name(DIGEST_ANCHOR_PATH.name + ".bak")


def _read_anchor_value(path) -> float | None:
    """读取锚点文件；文件缺失或内容损坏时返回 None（由调用方决定怎么兜底）。"""
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        value = data["last_digest_ts"]
        if isinstance(value, bool):
            return None
        ts = float(value)
        return ts if math.isfinite(ts) else None
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None


def _write_anchor_atomically(path, ts: float):
    """临时文件 + os.replace 原子写，避免中途被杀留下半截 JSON。"""
    payload = json.dumps({"last_digest_ts": ts, "updated_at": time.time()},
                         ensure_ascii=False, indent=2)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(payload, encoding='utf-8')
    os.replace(tmp, path)


def load_digest_anchor() -> float:
    """返回上次总结的时间戳锚点，0.0 表示从未总结过。

    主文件损坏时回退到上一份备份锚点，而不是当成「从未总结过」。
    """
    value = _read_anchor_value(DIGEST_ANCHOR_PATH)
    if value is not None:
        return value
    backup = _read_anchor_value(DIGEST_ANCHOR_BACKUP_PATH)
    if backup is not None:
        return backup
    return 0.0


def save_digest_anchor(ts: float):
    # 覆盖前先把当前好值留一份备份，主文件万一损坏还能回退。
    previous = _read_anchor_value(DIGEST_ANCHOR_PATH)
    if previous is not None:
        try:
            _write_anchor_atomically(DIGEST_ANCHOR_BACKUP_PATH, previous)
        except OSError:
            pass
    _write_anchor_atomically(DIGEST_ANCHOR_PATH, ts)

# ── 文件索引 ─────────────────────────────────────
def load_file_index():
    if INDEX_PATH.exists():
        try:
            return json.loads(INDEX_PATH.read_text(encoding='utf-8'))
        except:
            return {}
    return {}

def save_file_index(idx):
    atomic_write_json(INDEX_PATH, idx)

def sanitize_filename(name):
    return re.sub(r'[\\/:*?"<>|\n\r]', '_', name).strip().rstrip('.')

# ── 模型配置 ─────────────────────────────────────
CUSTOM_OPENAI_PROVIDER = "custom_openai"
CUSTOM_REASONING_EFFORTS = {"low", "high", "max"}
MODEL_TRANSPORT_MODES = {"legacy", "safe_live"}
DEPRECATED_MODEL_PROVIDERS = {"gemini_cli"}
DEPRECATED_MODEL_KEYS = {"CLI-3.1pro", "AGY-3.1pro"}
# 暂时隐藏、不在下拉框展示的线路（保留 MODELS 注册与调用兼容，便于后续重新放出）
HIDDEN_MODEL_PROVIDERS = {"antigravity_cli", "siwc"}
HIDDEN_MODEL_KEYS = {
    "硅基GLM-5.2",
    "官Gem3.8flash",
    "官4-Argon",
    "ChatGPT-6.1-Sol",
    "ChatGPT-5.6-Sol",
    "ChatGPT-6-Astra",
}
ANTIGRAVITY_MODELS_PATH = DATA_DIR / "antigravity_models.json"

# AGY 模型开关：只展示未注释的基础模型（推理强度由「推理强度」选项单独控制）。
# 取消注释后重启服务器、刷新页面即可；antigravity_models.json 是自动生成的缓存，不要在那里修改开关。
ANTIGRAVITY_ENABLED_MODELS = (
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-argon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    # "gemini-3.7-flash",
    # "gemini-3.6-flash",
    # "gemini-3.1-pro",
    "claude-opus-5-5",
    # "claude-sonnet-5-5",
    # "gpt-oss-120b",
)

def _clean_text(value) -> str:
    return str(value or "").strip()


_AGY_EFFORT_SLUG_RE = re.compile(r"-(low|medium|high|xhigh|max)$", re.IGNORECASE)
_AGY_EFFORT_NAME_RE = re.compile(r"\s*\((Low|Medium|High|XHigh|Max)\)\s*$", re.IGNORECASE)


def normalize_antigravity_base_model(model: str) -> str:
    return _AGY_EFFORT_SLUG_RE.sub("", _clean_text(model))


def normalize_antigravity_display_name(name: str) -> str:
    return _AGY_EFFORT_NAME_RE.sub("", _clean_text(name))


def _is_antigravity_model_enabled(model: str) -> bool:
    slug = _clean_text(model)
    base = normalize_antigravity_base_model(slug)
    return slug in ANTIGRAVITY_ENABLED_MODELS or base in ANTIGRAVITY_ENABLED_MODELS


def _normalize_antigravity_catalog(rows: dict) -> dict:
    normalized = {}
    for key, value in rows.items():
        if not (isinstance(key, str) and key.startswith("AGY · ") and isinstance(value, dict)):
            continue
        if value.get("provider") != "antigravity_cli":
            continue
        raw_model = _clean_text(value.get("model"))
        if not _is_antigravity_model_enabled(raw_model):
            continue
        base_model = normalize_antigravity_base_model(raw_model)
        base_key = normalize_antigravity_display_name(key)
        if base_key in normalized:
            continue
        normalized[base_key] = {
            **value,
            "model": base_model,
            "vision": antigravity_model_supports_vision(base_model),
            "audio": antigravity_model_supports_audio(base_model),
        }
    return normalized


def antigravity_model_supports_vision(model: str) -> bool:
    return model.startswith(("gemini-", "claude-"))


def antigravity_model_supports_audio(model: str) -> bool:
    return model.startswith("gemini-")


def _read_antigravity_models() -> dict:
    try:
        rows = json.loads(ANTIGRAVITY_MODELS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(rows, dict):
        return {}
    return _normalize_antigravity_catalog(rows)


ANTIGRAVITY_MODELS = _read_antigravity_models()


BUILTIN_MODELS = {
    "硅基GLM-5.2":      {"provider": "siliconflow", "model": "zai-org/GLM-5.2", "vision": False},
    "DeepSeek V4.1 Flash": {
        "provider": "deepseek",
        "model": "deepseek-flash",
        "minimax_model": "DeepSeek-Flash",
        "vision": True,
        "audio": False,
        "video": False,
        "working_memory": True,
    },
    "MiniMax M4": {
        "provider": "minimax",
        "model": "MiniMax-M4",
        "vision": False,
        "audio": False,
        "video": False,
        "working_memory": True,
    },
    "DTMaaS · DeepSeek V4 Pro": {
        "provider": "dtmaas",
        "model": "deepseek-v4-pro-0813",
        "vision": False,
        "audio": False,
        "video": False,
        "working_memory": True,
    },
    "DTMaaS · GLM-5.4": {
        "provider": "dtmaas",
        "model": "glm-5.4",
        "vision": False,
        "audio": False,
        "video": False,
        "working_memory": True,
    },
    "DTMaaS · GLM-5.2": {
        "provider": "dtmaas",
        "model": "glm-5.2",
        "vision": False,
        "audio": False,
        "video": False,
        "working_memory": True,
    },
    "DTMaaS · Qwen4-Max": {
        "provider": "dtmaas",
        "model": "qwen4-max",
        "vision": True,
        "audio": False,
        "video": False,
        "working_memory": True,
    },
    "官Gem3.8flash":  {"provider": "gemini", "model": "gemini-3.8-flash", "vision": True, "audio": True},
    "官4-Argon":  {"provider": "gemini", "model": "gemini-4-argon", "vision": True, "audio": True},
    # "官Gem3.1pro":  {"provider": "gemini", "model": "gemini-3.1-pro-preview", "vision": True, "audio": True},
    # "Codex-5.5":            {"provider": "codex_cli",  "model": "gpt-5.5", "vision": True},
    "Codex-5.6-Sol":      {"provider": "codex_cli",  "model": "gpt-5.6-sol", "vision": True, "transport_mode": "safe_live"},
    "Codex-6.3-Astra":   {"provider": "codex_cli",  "model": "gpt-6.3-astra", "vision": True, "audio": True, "transport_mode": "safe_live"},
    "Codex-6.1-Terra": {"provider": "codex_cli", "model": "gpt-6.1-terra","vision": True, "transport_mode": "safe_live",},
    # ChatGPT plan usage via local SIWC sidecar (D:\\AionsHome-siwc-sidecar, :18765)
    "ChatGPT-6.1-Sol": {"provider": "siwc", "model": "gpt-6.1-sol", "vision": False},
    "ChatGPT-5.6-Sol": {"provider": "siwc", "model": "gpt-5.6-sol", "vision": False},
    "ChatGPT-6-Astra": {"provider": "siwc", "model": "gpt-6-astra", "vision": False},

    # "Codex-Luna":     {"provider": "codex_cli",  "model": "gpt-5.6-luna", "vision": True},
    # "AGY（默认）": {"provider": "antigravity_cli", "model": "", "vision": False, "audio": False},
    
    "Claude Fable 5.2": {
        "provider": "302.ai", "model": "sale/claude-fable-5-2", "vision": True,
        "adaptive": True, "cache_modes": ("5m", "1h", "mixed"), "max_tokens": 8192,
        "usd_per_million": {"input_tokens": 6.8, "output_tokens": 34,
                            "cache_creation_input_tokens": 8.5, "ephemeral_1h_input_tokens": 13.6,
                            "cache_read_input_tokens": 0.17},
    },
}

for label, model_id in (
    ("Claude Opus 5.5", "claude-opus-5.5"),
    ("Kimi K3", "kimi-k3"),
    ("GPT-5.6 Sol", "gpt-5.6-sol"),
):
    BUILTIN_MODELS[f"Kiro ACP · {label}"] = {"provider": "kiro_acp", "model": model_id, "vision": True, "audio": False}

SIWC_DEFAULT_BASE_URL = "http://127.0.0.1:18765"


def get_siwc_base_url() -> str:
    """Local Sign-in-with-ChatGPT sidecar base URL (loopback only)."""
    raw = _clean_text(SETTINGS.get("siwc_base_url") or SIWC_DEFAULT_BASE_URL)
    return raw.rstrip("/") or SIWC_DEFAULT_BASE_URL


def normalize_model_transport_modes(value) -> dict[str, str]:
    """Keep only explicit, supported per-model transport overrides."""
    if not isinstance(value, dict):
        return {}
    normalized: dict[str, str] = {}
    for raw_key, raw_mode in value.items():
        key = _clean_text(raw_key)
        mode = _clean_text(raw_mode).lower()
        if key and mode in MODEL_TRANSPORT_MODES:
            normalized[key] = mode
    return normalized


def normalize_custom_model_routes(value) -> list[dict]:
    """把设置页保存的自定义 OpenAI 兼容线路清洗成稳定结构。"""
    if not isinstance(value, list):
        return []
    routes: list[dict] = []
    seen_route_ids: set[str] = set()
    seen_model_keys: set[str] = set()
    for idx, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            continue
        base_url = _clean_text(item.get("base_url")).rstrip("/")
        api_key = _clean_text(item.get("api_key"))
        raw_models = item.get("models")
        if not base_url or not isinstance(raw_models, list):
            continue
        route_id = _clean_text(item.get("id")) or f"custom_route_{idx}"
        route_id = sanitize_filename(route_id).replace(" ", "_") or f"custom_route_{idx}"
        while route_id in seen_route_ids:
            route_id = f"{route_id}_{idx}"
        seen_route_ids.add(route_id)
        route_name = _clean_text(item.get("name")) or f"自定义线路 {idx}"
        models: list[dict] = []
        for raw_model in raw_models:
            if isinstance(raw_model, str):
                model_id = _clean_text(raw_model)
                model_key = model_id
                vision = True
                audio = False
                video = False
                use_default_reasoning_effort = True
                reasoning_effort = "high"
            elif isinstance(raw_model, dict):
                model_id = _clean_text(raw_model.get("model") or raw_model.get("model_id"))
                model_key = _clean_text(raw_model.get("key") or raw_model.get("name") or model_id)
                vision = bool(raw_model.get("vision", True))
                audio = raw_model.get("audio") is True
                video = raw_model.get("video") is True
                use_default_reasoning_effort = raw_model.get("use_default_reasoning_effort") is not False
                reasoning_effort = _clean_text(raw_model.get("reasoning_effort")).lower()
                if reasoning_effort == "medium":
                    reasoning_effort = "high"
                if reasoning_effort not in CUSTOM_REASONING_EFFORTS:
                    reasoning_effort = "high"
            else:
                continue
            if not model_id or not model_key:
                continue
            if model_key in BUILTIN_MODELS or model_key in seen_model_keys:
                continue
            seen_model_keys.add(model_key)
            models.append({
                "key": model_key,
                "model": model_id,
                "vision": vision,
                "audio": audio,
                "video": video,
                "use_default_reasoning_effort": use_default_reasoning_effort,
                "reasoning_effort": reasoning_effort,
            })
        if models:
            routes.append({
                "id": route_id,
                "name": route_name,
                "base_url": base_url,
                "api_key": api_key,
                "models": models,
            })
    return routes


DEFAULT_MODEL = "AGY · Gemini 4 Hydrogen"
AGY_ACP_MODELS = {
    "AGY ACP · Gemini Argon": "gemini-4-argon",
    "AGY ACP · Gemini Neon": "gemini-4-neon",
    "AGY ACP · Gemini Carbon": "gemini-4-carbon",
    "AGY ACP · Claude Opus 5.5": "claude-opus-5-5",
}
AGY_ACP_EXPERIMENT_MODELS = AGY_ACP_MODELS
_LEGACY_MODEL_KEY_ALIASES = {
    "AGY ACP · 实验（Argon）": "AGY ACP · Gemini Argon",
    "AGY ACP · 实验（Neon）": "AGY ACP · Gemini Neon",
    "AGY ACP · 实验（Carbon）": "AGY ACP · Gemini Carbon",
}


def _sync_agy_acp_models() -> None:
    """镜像官方目录中已有的 AGY 模型到 ACP 线路，不改变默认值。"""
    available_slugs = {config["model"] for config in ANTIGRAVITY_MODELS.values()}
    for key, slug in AGY_ACP_MODELS.items():
        MODELS.pop(key, None)
        if slug in available_slugs:
            MODELS[key] = {
                "provider": "antigravity_acp", "model": slug,
                "vision": antigravity_model_supports_vision(slug),
                "audio": antigravity_model_supports_audio(slug),
                "video": False,
            }


def refresh_custom_models() -> None:
    """根据 settings.json 里的自定义线路刷新运行时模型列表。"""
    MODELS.clear()
    MODELS.update(BUILTIN_MODELS)
    legacy_vertex_available = get_key("vertex") or VERTEX_CREDENTIALS_PATH.is_file()
    for label, model_id in VERTEX_MODELS:
        if legacy_vertex_available or (VERTEX_US_ADC_PATH.is_file() and vertex_us_project(model_id)):
            MODELS[label] = {"provider": "vertex", "model": model_id, "vision": True, "audio": True,
                             "working_memory": model_id == "gemini-4-argon"}
    MODELS.update(ANTIGRAVITY_MODELS)
    for route in normalize_custom_model_routes(SETTINGS.get("custom_model_routes")):
        for item in route.get("models", []):
            key = item["key"]
            MODELS[key] = {
                "provider": CUSTOM_OPENAI_PROVIDER,
                "model": item["model"],
                "vision": bool(item.get("vision", True)),
                "audio": item.get("audio") is True,
                "video": item.get("video") is True,
                "use_default_reasoning_effort": item.get("use_default_reasoning_effort") is not False,
                "reasoning_effort": item.get("reasoning_effort", "high"),
                "base_url": route["base_url"],
                "api_key": route.get("api_key", ""),
                "route_id": route["id"],
                "route_name": route["name"],
            }
    _sync_agy_acp_models()


def replace_antigravity_models(models: dict, *, persist: bool = False) -> None:
    """Apply the AGY switches to the official catalog and its saved cache."""
    models = _normalize_antigravity_catalog(models)
    for key in ANTIGRAVITY_MODELS:
        MODELS.pop(key, None)
    ANTIGRAVITY_MODELS.clear()
    ANTIGRAVITY_MODELS.update(models)
    MODELS.update(ANTIGRAVITY_MODELS)
    _sync_agy_acp_models()
    if persist:
        temporary = ANTIGRAVITY_MODELS_PATH.with_suffix(".tmp")
        temporary.write_text(json.dumps(models, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(ANTIGRAVITY_MODELS_PATH)


MODELS = {}
refresh_custom_models()

def model_supports_safe_live(model_key: str | None) -> bool:
    """Every registered route uses the same checked text stream."""
    return _clean_text(model_key) in MODELS


def resolve_model_transport_mode(model_key: str | None) -> str:
    """Ignore historical overrides, including those saved by older clients."""
    return "safe_live"


def is_model_deprecated(model_key: str | dict | None) -> bool:
    if isinstance(model_key, dict):
        return (model_key.get("provider") or "") in DEPRECATED_MODEL_PROVIDERS
    key = _clean_text(model_key)
    if key in DEPRECATED_MODEL_KEYS:
        return True
    return (MODELS.get(key) or {}).get("provider", "") in DEPRECATED_MODEL_PROVIDERS


def is_model_hidden(model_key: str | dict | None) -> bool:
    if isinstance(model_key, dict):
        return (model_key.get("provider") or "") in HIDDEN_MODEL_PROVIDERS
    key = _clean_text(model_key)
    if key in HIDDEN_MODEL_KEYS:
        return True
    return (MODELS.get(key) or {}).get("provider", "") in HIDDEN_MODEL_PROVIDERS


def iter_visible_models():
    for key, cfg in MODELS.items():
        if not is_model_deprecated(key) and not is_model_hidden(key):
            yield key, cfg


def _own_model_key_candidates(model_key: str | None) -> list[str]:
    cleaned = _clean_text(model_key)
    candidates = [cleaned]
    if cleaned in _LEGACY_MODEL_KEY_ALIASES:
        candidates.append(_LEGACY_MODEL_KEY_ALIASES[cleaned])
    if cleaned.startswith("AGY · "):
        stripped = normalize_antigravity_display_name(cleaned)
        if stripped and stripped != cleaned:
            candidates.append(stripped)
    return candidates


def registered_model_key(model_key: str | None) -> str | None:
    """这个键自己能解析到的已登记、未停用线路（键本身、旧别名或去掉推理强度后缀）；解析不到返回 None，不回退。

    与 resolve_model_key 同一套解析：调用方核对它的结果、再拿它去执行，执行时不会换成别的线路。
    """
    for key in _own_model_key_candidates(model_key):
        if key in MODELS and not is_model_deprecated(key):
            return key
    return None


def resolve_model_key(model_key: str | None) -> str:
    found = registered_model_key(model_key)
    if found is not None:
        return found
    default = _clean_text(DEFAULT_MODEL)
    if default in MODELS and not is_model_deprecated(default):
        return default
    for key, _cfg in iter_visible_models():
        return key
    return _own_model_key_candidates(model_key)[0] or default

# ── 摄像头默认配置 ───────────────────────────────
DEFAULT_CAM_CFG = {
    "camera_index": 0,
    "active_source": "local",
    "esp32_cam_url": "",
    "auto_interval_min": 10,
    "auto_interval_max": 20,
    "max_screenshots": 200,
    "include_pc_screen": False,
    # 屏幕关闭/息屏时是否仍要截电脑桌面（默认不截：黑屏没有可读内容）
    "capture_desktop_when_screen_off": False,
    "monitor_enabled": False,
    "quiet_hours_enabled": False,
    "quiet_hours_start": "00:00",
    "quiet_hours_end": "09:00",
    "wake_mode": "aion",
}

CAM_WAKE_MODES = {"aion", "connor", "smart"}


def normalize_camera_wake_mode(value: object) -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in CAM_WAKE_MODES else "aion"

def load_cam_config() -> dict:
    if CAM_CONFIG_PATH.exists():
        with open(CAM_CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        # 兼容旧配置：将 auto_interval（秒）迁移为 min/max（分钟）
        if "auto_interval" in cfg and "auto_interval_min" not in cfg:
            old_minutes = max(1, cfg.pop("auto_interval", 600) // 60)
            cfg["auto_interval_min"] = old_minutes
            cfg["auto_interval_max"] = old_minutes
        elif "auto_interval" in cfg:
            cfg.pop("auto_interval", None)
        for k, v in DEFAULT_CAM_CFG.items():
            cfg.setdefault(k, v)
        cfg["wake_mode"] = normalize_camera_wake_mode(cfg.get("wake_mode"))
        return cfg
    return dict(DEFAULT_CAM_CFG)

def save_cam_config(cfg: dict):
    atomic_write_json(CAM_CONFIG_PATH, cfg)

# ── 允许上传的文件类型 ────────────────────────────
ALLOWED_TYPES = {'image/jpeg', 'image/png', 'image/gif', 'image/webp',
                 'video/mp4', 'video/webm', 'video/quicktime',
                 'audio/webm', 'audio/ogg', 'audio/wav', 'audio/mp4',
                 'audio/mpeg', 'audio/x-wav'}
