"""聊天消息 SVG 绘图提取、安全清洗与独立附件落盘模块。

将私聊 / 聊天室消息中的 ```` ```svg ... ``` ```` 代码块或独立 ``<svg>...</svg>`` 片段：
1. 复用 ``future_letters.svg_sanitizer.sanitize_svg_illustration`` 做白名单安全清洗；
2. 以内容哈希命名保存为 ``config.UPLOADS_DIR`` 下的独立 ``.svg`` 文件（天然幂等去重）；
3. 从消息正文中剥离冗长 SVG 源码，避免后续对话上下文持续携带大量代码消耗 token。
"""
from __future__ import annotations

import residents
import hashlib
import logging
import re
from pathlib import Path

import config
from future_letters.svg_sanitizer import sanitize_svg_illustration

logger = logging.getLogger(__name__)

MAX_CHAT_SVG_ATTACHMENTS = 4

# 按顺序扫描：
# 1. fenced 代码块（``` 或 ~~~）：仅当语言为 svg 时尝试提取，其他语言代码块原样跳过
# 2. 行内代码（`...`）：原样跳过
# 3. 独立完整的 <svg ...>...</svg> 片段：尝试提取
_TOKEN_RE = re.compile(
    r"(?P<fence>(?P<fence_mark>`{3,}|~{3,})[ \t]*(?P<fence_lang>[^\r\n`~]*?)[ \t]*\r?\n(?P<fence_body>[\s\S]*?)\r?\n?[ \t]*(?P=fence_mark)[ \t]*(?=\r?\n|$))"
    r"|(?P<inline>`[^`\r\n]+`)"
    r"|(?P<raw_svg><svg\b[\s\S]*?</svg>)",
    re.IGNORECASE,
)


_ROOT_SVG_OPEN_RE = re.compile(r"^<svg\b[^>]*>", re.IGNORECASE)
_ROOT_STYLE_ATTR_RE = re.compile(r'\s+style\s*=\s*(["\'])(.*?)\1', re.IGNORECASE | re.DOTALL)
_LOCKED_SIZE_STYLE_PROPS = frozenset({"width", "height", "max-width", "max-height", "margin"})


def _strip_root_fixed_size_style(sanitized_svg: str) -> str:
    """移除根 <svg> 内联 style 里写死的固定宽高，避免大图查看器放大受限或发糊。"""
    open_match = _ROOT_SVG_OPEN_RE.match(sanitized_svg)
    if not open_match:
        return sanitized_svg
    open_tag = open_match.group(0)

    def _clean_style(match: re.Match[str]) -> str:
        quote, raw_style = match.group(1), match.group(2)
        kept = []
        for decl in raw_style.split(";"):
            part = decl.strip()
            if not part or ":" not in part:
                continue
            prop = part.split(":", 1)[0].strip().lower()
            if prop in _LOCKED_SIZE_STYLE_PROPS:
                continue
            kept.append(part)
        if not kept:
            return ""
        return f" style={quote}{'; '.join(kept)}{quote}"

    new_open = _ROOT_STYLE_ATTR_RE.sub(_clean_style, open_tag, count=1)
    if new_open == open_tag:
        return sanitized_svg
    return new_open + sanitized_svg[open_match.end():]


def _save_sanitized_svg(sanitized_svg: str) -> str:
    """将已清洗的 SVG 写入当前 UPLOADS_DIR 并返回 /uploads/... URL。"""
    normalized_svg = _strip_root_fixed_size_style(sanitized_svg)
    payload = normalized_svg.encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:12]
    filename = f"svg_{digest}.svg"
    uploads_dir = config.UPLOADS_DIR
    uploads_dir.mkdir(parents=True, exist_ok=True)
    dest = uploads_dir / filename
    if not dest.exists():
        dest.write_bytes(payload)
    return f"/uploads/{filename}"


def extract_svg_media(
    text: str,
    *,
    max_items: int = MAX_CHAT_SVG_ATTACHMENTS,
    allow_interactive: bool = True,
) -> tuple[str, list[str], list[dict]]:
    """从消息文本中提取并清洗 SVG，智能分流为静态图片附件或互动小动画卡片（均为独立 .svg 文件）。

    返回 ``(cleaned_text, static_svg_urls, web_cards)``；解析或安全校验不通过的片段原样保留在正文中。
    """
    source = str(text or "")
    if "<svg" not in source.lower():
        return source, [], []

    from chat_web_cards import is_interactive_svg, save_interactive_svg_card

    urls: list[str] = []
    seen_urls: set[str] = set()
    web_cards: list[dict] = []
    seen_card_urls: set[str] = set()
    extracted_count = 0

    def _try_extract(candidate: str, original: str) -> str:
        nonlocal extracted_count
        if extracted_count >= max_items:
            return original
        if allow_interactive and is_interactive_svg(candidate):
            try:
                card = save_interactive_svg_card(candidate)
            except ValueError:
                card = None
            if card is not None:
                extracted_count += 1
                card_url = card.get("url") or ""
                if card_url not in seen_card_urls:
                    seen_card_urls.add(card_url)
                    web_cards.append(card)
                return ""
        try:
            result = sanitize_svg_illustration(candidate)
        except ValueError:
            return original
        url = _save_sanitized_svg(result.sanitized_svg)
        extracted_count += 1
        if url not in seen_urls:
            seen_urls.add(url)
            urls.append(url)
        return ""

    def _replace(match: re.Match[str]) -> str:
        if match.group("inline") is not None:
            return match.group(0)
        if match.group("fence") is not None:
            lang = (match.group("fence_lang") or "").strip().lower().split()[0] if (match.group("fence_lang") or "").strip() else ""
            if lang != "svg":
                return match.group(0)
            return _try_extract(match.group("fence_body") or "", match.group(0))
        raw_svg = match.group("raw_svg")
        if raw_svg is not None:
            return _try_extract(raw_svg, match.group(0))
        return match.group(0)

    cleaned = _TOKEN_RE.sub(_replace, source)
    if not urls and not web_cards:
        return source, [], []
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, urls, web_cards


def extract_svg_attachments(text: str, *, max_items: int = MAX_CHAT_SVG_ATTACHMENTS) -> tuple[str, list[str]]:
    """从消息文本中提取并清洗静态 SVG，保存为独立附件文件并从正文剥离源码。

    返回 ``(cleaned_text, svg_urls)``；解析或安全校验不通过的片段会原样保留在正文中。
    """
    cleaned, urls, _ = extract_svg_media(text, max_items=max_items, allow_interactive=False)
    return cleaned, urls


def _read_uploaded_svg_bytes(url: str) -> tuple[str, bytes] | None:
    raw_url = str(url or "").strip()
    if not raw_url.startswith("/uploads/"):
        return None
    rel = raw_url[len("/uploads/"):].lstrip("/\\")
    if not rel or not rel.lower().endswith(".svg"):
        return None
    uploads_root = Path(config.UPLOADS_DIR).resolve()
    candidate = (uploads_root / rel).resolve()
    if not candidate.is_relative_to(uploads_root) or not candidate.is_file():
        return None
    try:
        return candidate.name, candidate.read_bytes()
    except OSError:
        return None


def archive_chat_svgs_to_album(
    static_svg_urls: list[str] | None,
    web_cards: list[dict] | None,
    *,
    actor: str,
) -> list[dict]:
    """将聊天里 AI 生成的静态 SVG 与互动小动画同步收录到对应角色相册（容错不阻断发消息）。"""
    residents.require_actor(actor)
    if not static_svg_urls and not web_cards:
        return []
    from album import save_generated_svg

    saved: list[dict] = []
    for url in (static_svg_urls or []):
        loaded = _read_uploaded_svg_bytes(url)
        if not loaded:
            continue
        filename, payload = loaded
        try:
            photo = save_generated_svg(
                payload,
                actor=actor,
                interactive=False,
                original_name=filename,
            )
            if photo:
                saved.append(photo)
        except Exception as exc:
            logger.warning("自动保存聊天静态 SVG 到相册失败 (%s): %s", filename, exc)

    for card in (web_cards or []):
        if not isinstance(card, dict) or card.get("type") != "web_card" or card.get("format") != "svg":
            continue
        loaded = _read_uploaded_svg_bytes(card.get("url") or "")
        if not loaded:
            continue
        filename, payload = loaded
        title = str(card.get("title") or "").strip()
        try:
            photo = save_generated_svg(
                payload,
                actor=actor,
                interactive=True,
                title=title,
                original_name=filename,
            )
            if photo:
                saved.append(photo)
        except Exception as exc:
            logger.warning("自动保存聊天互动 SVG 到相册失败 (%s): %s", filename, exc)
    return saved
