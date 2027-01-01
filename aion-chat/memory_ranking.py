"""记忆检索排序核：RRF 融合、超时降级、时间意图加权、关键词匹配与显著度过滤。"""

from __future__ import annotations

import calendar
from datetime import datetime, timedelta
import json
import math
import re
from typing import Callable


# ── 关键词匹配与去重辅助 ──────────────────────
_DATE_KEYWORD_RE = re.compile(r"^\d{4}[-年/.]\d{1,2}(?:[-月/.]\d{1,2}日?)?$")
_KEYWORD_WRAP_RE = re.compile(r'[“”"\'《》【】\[\]()（）]')
DEFAULT_RECALL_THRESHOLD = 0.50
_GENERIC_KEYWORDS = {
    "喜欢", "陪伴", "闲聊", "聊天", "日常", "今天", "明天", "昨天",
    "前天", "最近", "现在", "以前", "以后", "知", "岚", "用户",
    # 抽象情绪/互动高频词：长句聊天极易偶发子串撞车，不能单靠它们把低相关记忆顶过阈值
    "改变", "表达", "边界", "关系", "思考", "问题", "方式", "风格", "语气",
    "态度", "感觉", "情绪", "反应", "状态", "话题", "经历", "内容", "规则",
    "沟通", "回应", "过程", "细节", "时刻", "理解", "主动", "靠近", "观察",
    "彼此", "自己", "我们", "认真", "好奇", "信任", "玩笑",
}
_ENGLISH_STOPWORDS = {
    "the", "and", "for", "you", "are", "with", "from", "that", "this",
    "meta", "app", "com", "http", "https", "www", "png", "jpg", "mp3", "wav",
}
_PARTICIPANT_SELF_EN_TOKENS = frozenset({
    "aion", "lan", "connor", "lumi", "lucian", "luc",
    "gpt", "codex", "claude", "argon", "aionhome", "aionshome",
})
_MAIN_SELF_EN_TOKENS = _PARTICIPANT_SELF_EN_TOKENS
_CHATROOM_SELF_EN_TOKENS = _PARTICIPANT_SELF_EN_TOKENS | frozenset({"gemini"})
_DEDUPE_DATE_PREFIX_RE = re.compile(
    r"^(?:\[\d{4}-\d{2}-\d{2}\]\s*|"
    r"\d{4}[-年/.]\d{1,2}[-月/.]\d{1,2}日?(?:[，,\s]*|[-\d年月日（）()雨天晴天左右凌晨晚上睡前白天夜里对话顺序推定]*))"
)
_DEDUPE_BOILERPLATE_RE = re.compile(
    r"(?:Gemini|Lumi|Aion|Connor|岚|知|我|她|他|的|了|在|和|与|是|有|也|都|就|还|"
    r"说|提到|表示|觉得|告诉|[，。！？、；：“”‘’（）()\[\]\s\-])",
    re.IGNORECASE,
)
_TIMELINE_SCENE_PREFIX_RE = re.compile(r"^(?:（以下切换到(?:群聊|私聊)场景）\s*)+")
_TIMELINE_SPEAKER_PREFIX_RE = re.compile(r"^(?:当前用户消息|历史消息)\s*-\s*[^：:\n]+[：:]\s*")
_TIMELINE_META_TAG_RE = re.compile(r"\s*<meta\b[^>]*>.*?</meta\s*>", re.DOTALL | re.IGNORECASE)
_IMAGE_PLACEHOLDER_RE = re.compile(r"\[\[image:[^\]]+\]\]")

_FTS_NOISE_PHRASES_RE = re.compile(
    r"(?:你们|他们|我们|大家|跟岚|和岚|对岚|跟知|和知|对知|"
    r"今天|明天|昨天|前天|前几天|这几天|最近|现在|以前|以后|"
    r"今晚|昨晚|明晚|早上|上午|中午|下午|晚上|晚安|早安|午安|好梦|早睡|"
    r"开心|难过|无聊|天气|随便|问问|请问|哈哈+|"
    r"怎么样|怎么|什么|为什么|哪些|哪个|哪里|好像|觉得|喜欢|时候|记得|"
    r"聊天|闲聊|日常|陪伴|感受|感觉|东西|地方|因为|所以|但是|不过|如果|就是|还是|已经|可以|应该)"
)
_FTS_PUNCT_SPLIT_RE = re.compile(r"[，。！？、；：“”‘’\"'（）()\[\]【】~～!?,.;:/\\]+")
_FTS_CJK_SEQ_RE = re.compile(r"[\u4e00-\u9fff]+")
_FTS_ASCII_SEQ_RE = re.compile(r"[a-z0-9]+")

_EXPLICIT_YMD_RE = re.compile(r"(?<!\d)(20\d{2})[-年/.](\d{1,2})[-月/.](\d{1,2})日?(?!\d)")
_EXPLICIT_MD_RE = re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})[日号]?(?!\d)")
_EXPLICIT_YM_RE = re.compile(r"(?<!\d)(20\d{2})[-年/.](\d{1,2})月?(?![-/.]?\d)")
_EXPLICIT_Y_RE = re.compile(r"(?<!\d)(20\d{2})年(?!\d{1,2}月)")
_INLINE_DATE_RE = re.compile(r"(20\d{2})[-年/.](\d{1,2})(?:[-月/.](\d{1,2})日?)?")


def clean_timeline_query_text(text: str) -> str:
    """剥离时间线渲染前缀（如「当前用户消息 - 知：」）、<meta> 时间标签与图片占位符。"""
    cleaned = str(text or "")
    cleaned = _TIMELINE_META_TAG_RE.sub("", cleaned)
    cleaned = _IMAGE_PLACEHOLDER_RE.sub("", cleaned)
    cleaned = _TIMELINE_SCENE_PREFIX_RE.sub("", cleaned.strip())
    cleaned = _TIMELINE_SPEAKER_PREFIX_RE.sub("", cleaned.strip())
    return re.sub(r"\s+", " ", cleaned).strip()


def _is_user_timeline_entry(msg: dict) -> bool:
    """识别真实用户消息：兼容 render_merged_timeline 的 _timeline_sender 与普通 role/sender。"""
    if not isinstance(msg, dict):
        return False
    sender = msg.get("_timeline_sender") or msg.get("sender") or msg.get("role")
    if sender != "user":
        return False
    raw = str(msg.get("content") or "").lstrip()
    if raw.startswith("历史消息 -") and not msg.get("_timeline_sender") and not msg.get("sender"):
        return False
    return True


def _parse_memory_keywords(value) -> list[str]:
    """兼容新式 JSON 数组与旧式中英文逗号分隔关键词。"""
    if isinstance(value, list):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            return []
        try:
            decoded = json.loads(text)
            parsed = decoded if isinstance(decoded, list) else re.split(r"[,，、;；\n]+", text)
        except (json.JSONDecodeError, TypeError):
            parsed = re.split(r"[,，、;；\n]+", text)
    return [str(item).strip() for item in parsed if str(item).strip()]


def _build_keyword_df(
    rows: list, *, check_deadline: Callable[[], None] | None = None,
) -> tuple[int, dict[str, int]]:
    """统计记忆池中清洗后关键词与正文英文词元的文档频次，抑制高频词误命中。"""
    corpus_size = len(rows)
    kw_df: dict[str, int] = {}
    for row in rows:
        if check_deadline is not None:
            check_deadline()
        raw_kws = row["keywords"]
        seen = set()
        for kw in _parse_memory_keywords(raw_kws):
            ck = _KEYWORD_WRAP_RE.sub("", str(kw or "")).strip().lower()
            if len(ck) >= 2 and not _DATE_KEYWORD_RE.match(ck):
                seen.add(ck)
        raw_content = str(row["content"] or "").lower()
        for tok in set(re.findall(r"[a-zA-Z]{3,}", raw_content)):
            seen.add(f"en:{tok}")
        for ck in seen:
            kw_df[ck] = kw_df.get(ck, 0) + 1
    return corpus_size, kw_df


def _reverse_keyword_match_score(
    query_text: str,
    mem_kws: list[str],
    mem_content: str = "",
    *,
    exclude_en_tokens: set[str] | frozenset[str] | None = None,
    kw_df: dict[str, int] | None = None,
    corpus_size: int = 0,
) -> float:
    """当未提供提取好的 query_keywords 时，用查询文本反向匹配记忆自带的关键词与专有名词。"""
    q = clean_timeline_query_text(query_text).lower()
    if not q:
        return 0.0
    cleaned_kws = []
    for kw in mem_kws:
        ck = _KEYWORD_WRAP_RE.sub("", str(kw or "")).strip()
        if len(ck) >= 2 and not _DATE_KEYWORD_RE.match(ck) and ck.lower() not in _GENERIC_KEYWORDS:
            cleaned_kws.append(ck.lower())

    hits = 0.0
    for kl in cleaned_kws:
        if kl in q:
            # 长闲聊中的单个两字词容易子串误撞，降低其单命中权重，高频关键词进一步按 DF 衰减
            weight = 0.6 if (len(kl) == 2 and len(q) > 12 and len(cleaned_kws) >= 2) else 1.0
            if corpus_size >= 20 and kw_df:
                df_ratio = kw_df.get(kl, 1) / corpus_size
                if df_ratio > 0.03:
                    weight *= max(0.35, 1.0 - df_ratio * 6.0)
            hits += weight

    exclude_set = _ENGLISH_STOPWORDS | set(exclude_en_tokens or ())
    en_tokens = [
        tok for tok in re.findall(r"[a-zA-Z]{3,}", q)
        if tok not in exclude_set
    ]
    if en_tokens and mem_content:
        mc_lower = mem_content.lower()
        for tok in set(en_tokens):
            if corpus_size >= 15 and kw_df and (kw_df.get(f"en:{tok}", 0) / corpus_size) > 0.15:
                continue
            if tok in mc_lower and all(tok not in kl for kl in cleaned_kws):
                hits += 0.8

    if hits <= 0.0:
        return 0.0
    denom = max(2.0, min(len(cleaned_kws), 3)) if cleaned_kws else 2.0
    return min(1.0, hits / denom)


def _keyword_match_score(
    query_keywords: list[str],
    mem_keywords_json: str,
    *,
    query_text: str = "",
    mem_content: str = "",
    exclude_en_tokens: set[str] | frozenset[str] | None = None,
    kw_df: dict[str, int] | None = None,
    corpus_size: int = 0,
) -> float:
    """计算关键词命中率：优先使用显式 query_keywords，并结合查询文本反向匹配记忆关键词。"""
    mem_kws = _parse_memory_keywords(mem_keywords_json)
    explicit_score = 0.0
    if query_keywords and mem_kws:
        mem_kws_lower = [k.lower() for k in mem_kws]
        hits = sum(
            1
            for qk in query_keywords
            if any(qk.lower() in mk or mk in qk.lower() for mk in mem_kws_lower)
        )
        explicit_score = hits / len(query_keywords)
    reverse_score = (
        _reverse_keyword_match_score(
            query_text,
            mem_kws,
            mem_content,
            exclude_en_tokens=exclude_en_tokens,
            kw_df=kw_df,
            corpus_size=corpus_size,
        )
        if query_text
        else 0.0
    )
    return max(explicit_score, reverse_score)


def _memory_char_ngrams(text: str, n: int = 3) -> set[str]:
    cleaned = _DEDUPE_DATE_PREFIX_RE.sub("", str(text or "").strip())
    cleaned = _DEDUPE_BOILERPLATE_RE.sub("", cleaned)
    if len(cleaned) < n:
        return {cleaned} if cleaned else set()
    return {cleaned[i : i + n] for i in range(len(cleaned) - n + 1)}


def memories_content_overlap(text_a: str, text_b: str) -> float:
    """计算两条记忆去除日期和称呼模板后的字符 3-gram 重合度，用于过滤同义重复记忆。"""
    a_raw = str(text_a or "").strip()
    b_raw = str(text_b or "").strip()
    if not a_raw or not b_raw:
        return 0.0
    if a_raw == b_raw:
        return 1.0
    g1 = _memory_char_ngrams(a_raw, 3)
    g2 = _memory_char_ngrams(b_raw, 3)
    if min(len(g1), len(g2)) < 14:
        return 0.0
    return len(g1 & g2) / min(len(g1), len(g2))


DEFAULT_MEMORY_OVERLAP_THRESHOLD = 0.35


def any_memory_overlap(
    text: str,
    existing_items: list[dict],
    threshold: float = DEFAULT_MEMORY_OVERLAP_THRESHOLD,
) -> bool:
    """判断一条记忆文本是否与已有记忆列表中任一条在 3-gram 上高度重合。"""
    return any(
        memories_content_overlap(text, prev.get("content", "")) >= threshold
        for prev in (existing_items or [])
    )


def dedupe_memories(
    candidates: list[dict],
    existing: list[dict] | None = None,
    *,
    exclude_ids: set[str] | None = None,
    overlap_threshold: float = DEFAULT_MEMORY_OVERLAP_THRESHOLD,
    recall_trace=None,
    check_deadline: Callable[[], None] | None = None,
) -> list[dict]:
    """按 ID 与内容 3-gram 重合度对记忆列表去重（同时对比已入选的 existing 列表）。"""
    seen_ids = set(exclude_ids or set())
    accepted_texts: list[str] = []
    for item in existing or []:
        if item.get("id"):
            seen_ids.add(item["id"])
        content = str(item.get("content") or "").strip()
        if content:
            accepted_texts.append(content)

    deduped: list[dict] = []
    for cand in candidates or []:
        if check_deadline is not None:
            check_deadline()
        cid = cand.get("id")
        if cid and cid in seen_ids:
            if recall_trace is not None:
                recall_trace.mark([cand], "content_deduped")
            continue
        content = str(cand.get("content") or "").strip()
        if content and any(
            memories_content_overlap(content, prev) >= overlap_threshold
            for prev in accepted_texts
        ):
            if recall_trace is not None:
                recall_trace.mark([cand], "content_deduped")
            continue
        if cid:
            seen_ids.add(cid)
        if content:
            accepted_texts.append(content)
        deduped.append(cand)
    return deduped


def _filter_salient_recall(
    all_scored: list[dict],
    *,
    threshold: float = DEFAULT_RECALL_THRESHOLD,
    corpus_size: int | None = None,
    top_dropoff: float = 0.065,
    recall_trace=None,
) -> list[dict]:
    """按总分门槛、语料显著度基线与相对落差筛选真正相关的召回记忆。"""
    if not all_scored:
        return []
    n = corpus_size if corpus_size is not None else len(all_scored)
    passed = [r for r in all_scored if float(r.get("score", 0.0)) >= threshold]
    if recall_trace is not None:
        recall_trace.mark_low(r for r in all_scored if float(r.get("score", 0.0)) < threshold)
    if not passed:
        return []
    # 仅在真实规模语料库启用相对显著度与落差过滤，避免影响 1-5 条的小型测试夹具
    if n >= 15 and len(all_scored) >= 15:
        vec_vals = sorted(float(r.get("vec_sim", 0.0)) for r in all_scored)
        mid = len(vec_vals) // 2
        med = (
            vec_vals[mid]
            if len(vec_vals) % 2 == 1
            else (vec_vals[mid - 1] + vec_vals[mid]) / 2.0
        )
        mean = sum(vec_vals) / len(vec_vals)
        var = sum((x - mean) ** 2 for x in vec_vals) / len(vec_vals)
        std = math.sqrt(var)
        if std > 1e-6:
            salient = []
            for item in passed:
                vec_sim = float(item.get("vec_sim", 0.0))
                lex_score = max(
                    float(item.get("kw_score", 0.0)),
                    float(item.get("lexical_score", 0.0)),
                )
                if (item.get("pending_vector") or item.get("degraded_recall")) and lex_score >= 0.45:
                    salient.append(item)
                    continue
                gap = vec_sim - med
                z = (vec_sim - mean) / std
                if (
                    (gap >= 0.092 and z >= 2.0)
                    or (lex_score >= 0.20 and gap >= 0.045)
                    or (lex_score >= 0.45 and gap >= 0.02)
                ):
                    salient.append(item)
                elif recall_trace is not None:
                    recall_trace.mark([item], "salience_filtered")
            passed = salient
    if not passed:
        return []
    if top_dropoff > 0 and n >= 15:
        top_score = float(passed[0].get("score", 0.0))
        if recall_trace is not None:
            recall_trace.mark((item for item in passed
                               if float(item.get("score", 0.0)) < top_score - top_dropoff), "dropoff_cut")
        passed = [
            item for item in passed
            if float(item.get("score", 0.0)) >= top_score - top_dropoff
        ]
    if recall_trace is not None:
        recall_trace.mark(passed, "cap_cut", matched=True)
    return passed


def select_recalled_memories(
    matched_mems: list[dict] | None,
    fallback_candidates: list[dict] | None = None,
    *,
    surfaced: list[dict] | None = None,
    surfaced_ids: set[str] | None = None,
    min_score: float = DEFAULT_RECALL_THRESHOLD,
    limit: int = 5,
    recall_trace=None,
) -> list[dict]:
    """合并精确召回与候选列表，按阈值过滤并与背景记忆做 ID + 3-gram 去重。"""
    seen_ids = {m.get("id") for m in (matched_mems or []) if m.get("id")}
    pool = list(matched_mems or []) + [
        item for item in (fallback_candidates or [])
        if item.get("id") not in seen_ids
    ]
    valid = [item for item in pool if float(item.get("score", 0.0)) >= min_score]
    return dedupe_memories(valid, existing=surfaced, exclude_ids=surfaced_ids, recall_trace=recall_trace)[:limit]


# ── RRF 融合、时间意图加权与 FTS 清洗 ─────────────────
def merge_rrf(ranked_lists: list[list[str]], k: int = 60) -> dict[str, float]:
    """倒数排序融合：对多路排序列表的命中 ID 累加 1 / (k + rank)。"""
    scores: dict[str, float] = {}
    denom_base = max(1, int(k))
    for ranked in ranked_lists or ():
        for rank_idx, item_id in enumerate(ranked, start=1):
            key = str(item_id or "").strip()
            if not key:
                continue
            scores[key] = scores.get(key, 0.0) + (1.0 / (denom_base + rank_idx))
    return scores


def sanitize_fts_query_for_recall(
    query_text: str,
    query_keywords: list[str] | None = None,
    *,
    exclude_en_tokens: set[str] | frozenset[str] | None = None,
) -> str:
    """为被动召回提纯 FTS 查询词，剔除说话人自称与高频寒暄词避免单路噪点误拉高分。"""
    exclude_en = _ENGLISH_STOPWORDS | set(exclude_en_tokens or ())
    clean = clean_timeline_query_text(query_text)
    terms: list[str] = []
    seen: set[str] = set()

    def _push(tok: str) -> None:
        t = tok.strip()
        if not t:
            return
        tl = t.lower()
        if tl in exclude_en or tl in _GENERIC_KEYWORDS or tl in seen:
            return
        seen.add(tl)
        terms.append(t)

    for kw in query_keywords or ():
        ck = _KEYWORD_WRAP_RE.sub("", str(kw or "")).strip()
        if len(ck) >= 2 and not _DATE_KEYWORD_RE.match(ck):
            _push(ck)

    if terms:
        for m in _EXPLICIT_YMD_RE.finditer(clean):
            _push(f"{m.group(1)}-{m.group(2)}-{m.group(3)}")
        return " ".join(terms)

    stripped = _FTS_NOISE_PHRASES_RE.sub(" ", clean)
    stripped = _FTS_PUNCT_SPLIT_RE.sub(" ", stripped)
    for part in stripped.split():
        p = part.strip("的了吗呢呀啊吧哦嘛的跟和与对向给在把被让")
        if not p:
            continue
        if re.fullmatch(r"[a-zA-Z0-9_-]+", p):
            if len(p) >= 2 and p.lower() not in exclude_en:
                _push(p)
            continue
        if len(p) >= 2:
            _push(p)
    return " ".join(terms)


def _day_bounds(dt: datetime) -> tuple[float, float]:
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1) - timedelta(microseconds=1)
    return start.timestamp(), end.timestamp()


def _month_bounds(year: int, month: int) -> tuple[float, float] | None:
    if not (1970 <= year <= 2100 and 1 <= month <= 12):
        return None
    last_day = calendar.monthrange(year, month)[1]
    start = datetime(year, month, 1, 0, 0, 0)
    end = datetime(year, month, last_day, 23, 59, 59, 999999)
    return start.timestamp(), end.timestamp()


def extract_query_time_window(
    query_text: str,
    *,
    now: datetime | None = None,
) -> tuple[float | None, float | None]:
    """从自然查询中提取明确日期或相对时间窗口 [start_ts, end_ts]，无清晰意图返回 (None, None)。"""
    text = clean_timeline_query_text(query_text)
    if not text:
        return None, None
    ref = now or datetime.now()

    m = _EXPLICIT_YMD_RE.search(text)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return _day_bounds(dt)
        except ValueError:
            pass

    m = _EXPLICIT_MD_RE.search(text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        try:
            dt = datetime(ref.year, month, day)
            if dt - ref > timedelta(days=7):
                dt = datetime(ref.year - 1, month, day)
            return _day_bounds(dt)
        except ValueError:
            pass

    m = _EXPLICIT_YM_RE.search(text)
    if m:
        bounds = _month_bounds(int(m.group(1)), int(m.group(2)))
        if bounds:
            return bounds

    m = _EXPLICIT_Y_RE.search(text)
    if m:
        year = int(m.group(1))
        if 1970 <= year <= 2100:
            return (
                datetime(year, 1, 1, 0, 0, 0).timestamp(),
                datetime(year, 12, 31, 23, 59, 59, 999999).timestamp(),
            )

    if "前天" in text:
        return _day_bounds(ref - timedelta(days=2))
    if "昨天" in text or "昨日" in text:
        return _day_bounds(ref - timedelta(days=1))
    if "今天" in text or "今日" in text:
        return _day_bounds(ref)
    if "这周" in text or "本周" in text:
        monday = (ref - timedelta(days=ref.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        return monday.timestamp(), _day_bounds(ref)[1]
    if "上周" in text:
        this_mon = (ref - timedelta(days=ref.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        last_mon = this_mon - timedelta(days=7)
        last_sun = this_mon - timedelta(microseconds=1)
        return last_mon.timestamp(), last_sun.timestamp()
    if "这个月" in text or "本月" in text:
        bounds = _month_bounds(ref.year, ref.month)
        if bounds:
            return bounds
    if "上个月" in text or "上月" in text:
        prev_year, prev_month = (ref.year - 1, 12) if ref.month == 1 else (ref.year, ref.month - 1)
        bounds = _month_bounds(prev_year, prev_month)
        if bounds:
            return bounds
    if "今年" in text or "本年" in text:
        return (
            datetime(ref.year, 1, 1, 0, 0, 0).timestamp(),
            datetime(ref.year, 12, 31, 23, 59, 59, 999999).timestamp(),
        )
    if "去年" in text:
        return (
            datetime(ref.year - 1, 1, 1, 0, 0, 0).timestamp(),
            datetime(ref.year - 1, 12, 31, 23, 59, 59, 999999).timestamp(),
        )
    return None, None


def _memory_matches_time_window(item: dict, q_start: float, q_end: float) -> bool:
    start_val = item.get("source_start_ts") or item.get("memory_time") or item.get("created_at")
    end_val = item.get("source_end_ts") or item.get("memory_time_end") or start_val
    try:
        m_start = float(start_val) if start_val is not None else None
        m_end = float(end_val) if end_val is not None else m_start
    except (TypeError, ValueError):
        m_start = m_end = None
    if m_start is not None and m_end is not None and m_start > 0:
        lo, hi = (m_start, m_end) if m_end >= m_start else (m_end, m_start)
        if hi >= q_start and lo <= q_end:
            return True

    head = str(item.get("content") or "")[:40]
    dm = _INLINE_DATE_RE.search(head)
    if dm:
        try:
            year, month = int(dm.group(1)), int(dm.group(2))
            if dm.group(3):
                d_start, d_end = _day_bounds(datetime(year, month, int(dm.group(3))))
                return d_end >= q_start and d_start <= q_end
            bounds = _month_bounds(year, month)
            if bounds:
                return bounds[1] >= q_start and bounds[0] <= q_end
        except ValueError:
            pass
    return False


def _default_row_to_item(row: dict) -> dict:
    return {
        "id": row.get("id"),
        "content": row.get("content"),
        "type": row.get("type"),
        "created_at": row.get("created_at"),
        "keywords": row.get("keywords") or "",
        "source_start_ts": row.get("source_start_ts"),
        "source_end_ts": row.get("source_end_ts"),
        "source_conv": row.get("source_conv"),
        "source_msg_id": row.get("source_msg_id"),
        "evidence_summary": row.get("evidence_summary") or "",
        "compression_stage": row.get("compression_stage") or 0,
        "period_kind": row.get("period_kind") or "",
        "period_end_ts": row.get("period_end_ts"),
        "compression_batch_id": row.get("compression_batch_id") or "",
        "thought_edit_times": row.get("thought_edit_times") or "[]",
    }


def _extract_fts_eval_tokens(fts_query: str) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    low = str(fts_query or "").lower()
    for seg in _FTS_CJK_SEQ_RE.findall(low):
        if len(seg) < 2:
            continue
        for i in range(len(seg) - 1):
            bg = seg[i : i + 2]
            if bg not in seen:
                seen.add(bg)
                tokens.append(bg)
    for tok in _FTS_ASCII_SEQ_RE.findall(low):
        if len(tok) >= 2 and tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return tokens


def score_and_rank_memories(
    rows: list[dict],
    *,
    clean_query: str,
    query_keywords: list[str] | None = None,
    query_vec: list[float] | None = None,
    vec_sims: list[float] | None = None,
    fts_scores: dict[str, float] | None = None,
    fts_query: str = "",
    fts_unavailable: bool = False,
    dirty_ids: set[str] | None = None,
    exclude_en_tokens: set[str] | frozenset[str] | None = None,
    threshold: float = DEFAULT_RECALL_THRESHOLD,
    time_payload_fn: Callable[[dict], dict] | None = None,
    row_to_item_fn: Callable[[dict], dict] | None = None,
    corpus_size: int | None = None,
    kw_df: dict[str, int] | None = None,
    top_dropoff: float = 0.065,
    now: datetime | None = None,
    recall_trace=None,
    check_deadline: Callable[[], None] | None = None,
) -> tuple[list[dict], list[dict]]:
    """统一计算向量 + 词法/FTS + RRF + 时间意图得分并过滤显著召回项。

    返回 ``(all_scored, salient_passed)``，两者均按得分降序排列。
    """
    if not rows:
        return [], []

    if check_deadline is not None:
        check_deadline()
    if corpus_size is None or kw_df is None:
        corpus_size, kw_df = _build_keyword_df(rows, check_deadline=check_deadline)

    degraded = not bool(query_vec)
    q_kws = query_keywords or []
    fts_map = fts_scores or {}
    dirty_set = dirty_ids or set()
    need_mem_fts = bool(fts_unavailable or dirty_set)
    q_start, q_end = extract_query_time_window(clean_query, now=now)
    builder = row_to_item_fn or _default_row_to_item

    eff_fts_query = fts_query or (
        sanitize_fts_query_for_recall(clean_query, q_kws, exclude_en_tokens=exclude_en_tokens)
        if (fts_map or need_mem_fts)
        else ""
    )
    fts_tokens = _extract_fts_eval_tokens(eff_fts_query) if (fts_map or need_mem_fts) else []
    short_core = re.sub(r"[\s，。！？、,.!?；;：:（）()\"'“”‘’]+", "", clean_query).lower()
    is_explicit_short = (
        2 <= len(short_core) <= 4
        and len(fts_tokens) == 1
        and fts_tokens[0] == short_core
        and fts_tokens[0] not in _GENERIC_KEYWORDS
    )
    fts_df: dict[str, int] = {}
    if fts_tokens and (fts_map or need_mem_fts):
        for row in rows:
            if check_deadline is not None:
                check_deadline()
            hay = (str(row.get("content") or "") + "\n" + str(row.get("keywords") or "")).lower()
            for tok in fts_tokens:
                if tok in hay:
                    fts_df[tok] = fts_df.get(tok, 0) + 1

    entries: list[dict] = []
    for row_idx, row in enumerate(rows):
        if check_deadline is not None:
            check_deadline()
        row_id = str(row.get("id") or "")
        vec_sim = (
            float(vec_sims[row_idx])
            if (not degraded and vec_sims is not None and row_idx < len(vec_sims))
            else 0.0
        )
        has_vec = (not degraded) and bool(
            row.get("_has_vector", bool(row.get("embedding")) or vec_sim != 0.0)
        )
        kw_score = _keyword_match_score(
            q_kws,
            row.get("keywords") or "",
            query_text=clean_query,
            mem_content=row.get("content") or "",
            exclude_en_tokens=exclude_en_tokens,
            kw_df=kw_df,
            corpus_size=corpus_size,
        )
        fts_score = float(fts_map.get(row_id, 0.0))
        hay = (str(row.get("content") or "") + "\n" + str(row.get("keywords") or "")).lower()
        # 当 FTS 不可用（只读跳过重建/写锁退避）或当前行正位于 dirty 队列时，用纯内存词元命中兜底
        if fts_score <= 0.0 and fts_tokens and (fts_unavailable or (row_id and row_id in dirty_set) or not row_id):
            matched_mem = [tok for tok in fts_tokens if tok in hay]
            if matched_mem:
                fts_score = min(0.82, 0.45 + 0.37 * (len(matched_mem) / max(1, len(fts_tokens))))
        if fts_score > 0.0 and fts_tokens:
            matched_tokens = [tok for tok in fts_tokens if tok in hay]
            if not matched_tokens:
                fts_eff = 0.0
            elif len(matched_tokens) == 1:
                tok = matched_tokens[0]
                tok_df_ratio = fts_df.get(tok, 1) / max(1, corpus_size)
                if is_explicit_short and short_core in hay:
                    # 明确短实体全词命中时保留词法召回通路，避免 8% DF 守卫误杀无标签双字查询
                    fts_eff = fts_score * (0.65 if (corpus_size >= 15 and tok_df_ratio > 0.40) else 0.90)
                elif len(tok) == 2 and corpus_size >= 15 and tok_df_ratio > 0.08:
                    fts_eff = min(fts_score * 0.45, 0.24)
                elif len(tok) == 2 and not q_kws and len(clean_query) > 10 and len(fts_tokens) >= 4:
                    fts_eff = min(fts_score * 0.55, 0.30)
                else:
                    fts_eff = fts_score * 0.85
            else:
                fts_eff = fts_score * 0.85
        else:
            fts_eff = fts_score * 0.85
        lexical = max(kw_score, fts_eff)
        item = builder(row)
        item.pop("embedding", None)
        item.pop("_has_vector", None)
        if time_payload_fn is not None:
            item.update(time_payload_fn(item))
        importance = float(item.get("importance") if item.get("importance") is not None else (row.get("importance") or 0.5))
        time_match = bool(
            q_start is not None
            and q_end is not None
            and _memory_matches_time_window(item, q_start, q_end)
        )
        entries.append({
            "id": row_id,
            "item": item,
            "vec_sim": vec_sim,
            "has_vec": has_vec,
            "kw_score": kw_score,
            "fts_score": fts_score,
            "fts_eff": fts_eff,
            "lexical": lexical,
            "importance": importance,
            "time_match": time_match,
        })

    rrf_raw: dict[str, float] = {}
    if not degraded:
        vec_ranked = [
            e["id"]
            for e in sorted(
                (e for e in entries if e["has_vec"] and e["vec_sim"] > 0.25 and e["id"]),
                key=lambda x: x["vec_sim"],
                reverse=True,
            )
        ]
        lex_ranked = [
            e["id"]
            for e in sorted(
                (e for e in entries if (e["kw_score"] > 0.0 or e["fts_eff"] >= 0.32) and e["id"]),
                key=lambda x: x["lexical"],
                reverse=True,
            )
        ]
        if vec_ranked and lex_ranked:
            rrf_raw = merge_rrf([vec_ranked, lex_ranked], k=60)
    max_rrf = 2.0 / 61.0

    all_scored: list[dict] = []
    for entry in entries:
        if check_deadline is not None:
            check_deadline()
        row_id = entry["id"]
        item = entry["item"]
        vec_sim = entry["vec_sim"]
        kw_score = entry["kw_score"]
        fts_score = entry["fts_score"]
        fts_eff = entry["fts_eff"]
        lexical = entry["lexical"]
        importance = entry["importance"]
        time_match = entry["time_match"]
        rrf_boost = 0.0
        time_bonus = 0.0
        pending_vec = False

        if degraded:
            if lexical >= 0.35:
                time_bonus = 0.06 if time_match else 0.0
                base = 0.50 + (lexical - 0.35) * 0.65
                final = min(0.95, base + importance * 0.04 + time_bonus)
            else:
                time_bonus = 0.02 if (time_match and lexical > 0.0) else 0.0
                final = min(0.45, lexical * 0.88 + importance * 0.04 + time_bonus)
        elif not entry["has_vec"]:
            pending_vec = True
            if lexical >= 0.45:
                time_bonus = 0.06 if time_match else 0.0
                final = min(0.86, lexical * 0.88 + importance * 0.04 + time_bonus)
            else:
                final = min(0.45, lexical * 0.70 + importance * 0.04)
        else:
            if vec_sim > 0.25 and (kw_score > 0.0 or fts_eff >= 0.32):
                rrf_boost = min(0.08, (rrf_raw.get(row_id, 0.0) / max_rrf) * 0.08)
            if time_match:
                if lexical > 0.0 or vec_sim >= 0.70:
                    time_bonus = 0.06
                elif vec_sim >= 0.50:
                    time_bonus = 0.03
            final = min(
                1.0,
                vec_sim * 0.64 + lexical * 0.24 + importance * 0.04 + rrf_boost + time_bonus,
            )

        item["score"] = round(final, 4)
        item["vec_sim"] = round(vec_sim, 4)
        item["kw_score"] = round(kw_score, 4)
        item["fts_score"] = round(fts_score, 4)
        item["lexical_score"] = round(lexical, 4)
        item["rrf_boost"] = round(rrf_boost, 4)
        item["time_bonus"] = round(time_bonus, 4)
        item["degraded_recall"] = degraded
        item["pending_vector"] = pending_vec
        item["importance"] = round(importance, 2)
        all_scored.append(item)

    if check_deadline is not None:
        check_deadline()
    all_scored.sort(key=lambda x: x["score"], reverse=True)
    passed = _filter_salient_recall(
        all_scored,
        threshold=threshold,
        corpus_size=corpus_size,
        top_dropoff=top_dropoff,
        recall_trace=recall_trace,
    )
    return all_scored, passed
