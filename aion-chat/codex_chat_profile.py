"""Model tool defaults for companion chat; repair sessions never load this catalog."""

import json
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path


def _client_version_key(raw: object) -> tuple[int, ...]:
    """Parse leading numeric version segments so newer CLI caches win over stale desktop caches."""
    if not isinstance(raw, str):
        return ()
    match = re.match(r"^\s*(\d+(?:\.\d+)*)", raw)
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def build_chat_model_catalog(source: dict) -> dict:
    models = source.get("models")
    if not isinstance(models, list) or not models:
        raise ValueError("Codex 陪伴聊天模型目录为空")
    return {"models": [
        {
            **model,
            # Recent CLI versions let model defaults force code mode and agents
            # even when their feature flags are off. Keep only view_image.
            "tool_mode": "disabled",
            "multi_agent_version": None,
            "experimental_supported_tools": [],
            "apply_patch_tool_type": None,
            "supports_search_tool": False,
        }
        for model in models
    ]}


@lru_cache(maxsize=1)
def _chat_catalog_text(
    node: str,
    script: str,
    caches: tuple[tuple[Path, int], ...],
) -> str:
    if not caches:
        # First launch: use the CLI's bundled catalog without a model/API call.
        result = subprocess.run(
            [node, script, "debug", "models", "--bundled"],
            capture_output=True, check=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        source = json.loads(result.stdout.decode("utf-8"))
    else:
        loaded = []
        for path, mtime_ns in caches:
            data = json.loads(path.read_text(encoding="utf-8"))
            loaded.append((_client_version_key(data.get("client_version")), mtime_ns, data))
        loaded.sort(key=lambda item: (item[0], item[1]), reverse=True)
        merged_models: list[dict] = []
        seen_slugs: set[str] = set()
        for _, _, data in loaded:
            for model in data.get("models") or ():
                if not isinstance(model, dict):
                    continue
                slug = model.get("slug")
                if isinstance(slug, str) and slug:
                    if slug in seen_slugs:
                        continue
                    seen_slugs.add(slug)
                merged_models.append(model)
        source = {"models": merged_models}
    return json.dumps(build_chat_model_catalog(source), ensure_ascii=False)


def _load_codex_catalog_models(
    chat_home: Path | None = None,
    source_cache: Path | None = None,
) -> list[dict]:
    """按优先级只读加载 Codex 模型目录（不触发子进程调用）。"""
    candidates: list[Path] = []
    if chat_home is not None:
        candidates.append(Path(chat_home) / "companion-models.json")
        candidates.append(Path(chat_home) / "models_cache.json")
    if source_cache is not None:
        candidates.append(Path(source_cache))
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        models = data.get("models") if isinstance(data, dict) else None
        if isinstance(models, list) and models:
            return [m for m in models if isinstance(m, dict)]
    return []


def read_codex_model_effort_spec(
    model: str,
    *,
    chat_home: Path | None = None,
    source_cache: Path | None = None,
) -> dict | None:
    """从 Codex 本地模型目录读取指定模型的动态推理档位声明。"""
    slug = str(model or "").strip()
    if not slug:
        return None
    for row in _load_codex_catalog_models(chat_home=chat_home, source_cache=source_cache):
        if row.get("slug") != slug:
            continue
        raw_levels = row.get("supported_reasoning_levels")
        levels: list[dict[str, str]] = []
        if isinstance(raw_levels, list):
            for item in raw_levels:
                if isinstance(item, dict) and item.get("effort"):
                    levels.append({
                        "effort": str(item["effort"]).strip().lower(),
                        "description": str(item.get("description") or "").strip(),
                    })
                elif isinstance(item, str) and item.strip():
                    levels.append({"effort": item.strip().lower(), "description": ""})
        default_level = str(row.get("default_reasoning_level") or "").strip().lower() or None
        return {
            "levels": levels,
            "default_level": default_level,
            "supports_turn_effort": row.get("supports_reasoning_effort_updates") is True,
        }
    return None


def supports_turn_effort(home, model):
    """只信任陪伴进程实际加载的模型目录，旧版或未知模型沿用启动档位。"""
    if not home:
        return False
    try:
        rows = json.loads((Path(home) / "companion-models.json").read_text(encoding="utf-8"))["models"]
        return any(row["slug"] == model and row.get("supports_reasoning_effort_updates") is True
                   for row in rows)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def prepare_chat_model_catalog(
    chat_home: Path, node: str, script: str, *, source_cache: Path | None = None,
) -> Path:
    cache_stats = tuple(
        (path, path.stat().st_mtime_ns)
        for path in (chat_home / "models_cache.json", source_cache)
        if path is not None and path.is_file()
    )
    # A desktop model refresh must also invalidate the server's in-memory catalog.
    text = _chat_catalog_text(node, script, cache_stats)
    chat_home.mkdir(parents=True, exist_ok=True)
    target = chat_home / "companion-models.json"
    if not target.is_file() or target.read_text(encoding="utf-8") != text:
        temporary = chat_home / f"companion-models-{os.getpid()}.tmp"
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(target)
    return target
