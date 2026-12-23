"""认知旁路。按居民与窗口隔离；原话、记忆只存引用，派生物带完整版本链。"""
import asyncio
from contextlib import closing
from functools import lru_cache
import hashlib
import json
import logging
import re
import sqlite3
import time
from typing import Literal

from cacl_material import excerpt, history, is_connor_direct, moods, samples, scenes, terms

from pydantic import BaseModel, ConfigDict, Field, model_validator

import config
from cacl_thinking import infer, prompt_for
from context_blocks import CTX_EXTERNAL, insert_context_message, instruction_insert_index
from memory_coverage import normalize_source_ids

ROOT = config.DATA_DIR / "cacl"
log = logging.getLogger(__name__)


class Dial(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: str
    effort: Literal["none", "low", "medium", "high"]
    context: int = Field(ge=2000, le=200000)
    limit: int = Field(ge=0, le=60)


def models():
    return sorted({"gpt-5.6-luna", "gpt-5.6-sol", "gpt-6.1-terra"} | {
        c["model"] for c in config.MODELS.values() if c.get("provider") == "codex_cli" and c.get("model")})


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    shadow: bool = False
    chat: bool = False
    deep: bool = False
    memory: bool = True
    callback: bool = True
    style: bool = True
    idea: bool = True
    examples: str = Field("", max_length=2000000)
    light_limit: int = Field(0, ge=0, le=60)
    deep_limit: int = Field(2, ge=1, le=60)
    model: Literal["gpt-5.6-sol", "gpt-6.1-terra"] = "gpt-5.6-sol"
    effort: Literal["low", "medium", "high"] = "medium"
    context: int = Field(24000, ge=2000, le=200000)
    expanded: bool = False
    linked: bool = False
    archive: bool = False
    dials: dict[Literal["aion", "connor"], dict[Literal["light", "deep"], Dial]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_models(self):
        for routes in self.dials.values():
            for dial in routes.values():
                if dial.model not in models():
                    raise ValueError("请选择现役隔离模型")
        return self

    def dial(self, actor, mode):
        if route := self.dials.get(actor, {}).get(mode):
            return route
        if mode == "light":
            return Dial(model="gpt-5.6-luna", effort="none", context=8000, limit=self.light_limit)
        return Dial(model=self.model, effort=self.effort, context=self.context, limit=self.deep_limit)

    @property
    def size(self):
        return 6000 if self.expanded else 900


def read(path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return default


def settings():
    path = ROOT / "options.json"
    try:
        return cached_options(path, path.stat().st_mtime_ns)
    except FileNotFoundError:
        return Options()


@lru_cache(maxsize=1)
def cached_options(path, version):
    return Options.model_validate(read(path, {}))


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def book_path(key):
    return ROOT / ("book-" + digest(key) + ".json")


def load_book(key):
    book = read(book_path(key), dict(key=list(key), events=[], revisions=[], used={}))
    if tuple(book["key"]) != key:
        raise ValueError("窗口不匹配")
    return book


def local_sources(key, ids):
    """只读现役同一窗口。群聊不扩散到任何人的私有记忆库。"""
    kind, scope, actor = key
    private = kind == "private"
    if not scope or actor not in ("aion", "connor") or (private and actor != "aion"):
        return {}, ""
    with closing(sqlite3.connect(config.DB_PATH.as_uri() + "?mode=ro", uri=True, timeout=0.02)) as db:
        db.execute("BEGIN")
        audience = db.execute(
            "SELECT 'private',include_group_messages FROM conversations WHERE id=?" if private else
            "SELECT type,include_cross_messages FROM chatroom_rooms WHERE id=?", (scope,)
        ).fetchone()
        if not audience or audience[0] not in ({"private"} if private else {"group", "connor_1v1"}):
            return {}, ""
        group = audience[0] == "group"
        if not group and not private and (actor != "connor" or not is_connor_direct(db, scope)):
            return {}, ""
        queries = {"u": ("messages", "conv_id=? AND role='user'") if private else
                   ("chatroom_messages", "room_id=? AND sender='user'")}
        if not group:
            queries["a"] = (("messages", "conv_id=? AND role='assistant'") if private else
                            ("chatroom_messages", "room_id=? AND sender='connor'"))
            queries["m"] = (("memories", "source_conv=?") if private else
                            ("chatroom_memories", "room_id=? AND scope='connor'"))
        result = {}
        if not group:
            queries["t"] = (("memories", "type='lan_thought'") if private else
                            ("chatroom_memories", "scope='connor' AND memory_kind='lumi_thought'"))
        for prefix, (table, where) in queries.items():
            wanted = [i[1:] for i in ids if i.startswith(prefix)]
            if not wanted:
                continue
            cols = "id,content,created_at"
            if prefix in ("m", "t"):
                cols += ",source_start_ts,source_end_ts,thought_edit_times,source_msg_id," + ("type" if private else "memory_kind")
                where += " AND COALESCE(archive_state,'active')='active'"
            sql = f"SELECT {cols} FROM {table} WHERE {where} AND id IN (" + ",".join("?" * len(wanted)) + ")"
            records = db.execute(sql, wanted if prefix == "t" else [scope, *wanted]).fetchall()
            links, evidence = {}, {}
            if prefix in ("m", "t"):
                ns = "private:" if private else "chatroom:"
                links = {r[0]: [i.removeprefix(ns) for i in normalize_source_ids(r[-2])] for r in records}
                raw_ids = sorted({i for group_ids in links.values() for i in group_ids if ":" not in i})
                origin, column = ("messages", "conv_id") if private else ("chatroom_messages", "room_id")
                if raw_ids:
                    for source in db.execute(
                        f"SELECT id,content,created_at FROM {origin} WHERE {column}=? AND id IN ("
                        + ",".join("?" * len(raw_ids)) + ")", [scope, *raw_ids]
                    ):
                        evidence[source[0]] = digest(source)
            for row in records:
                refs = links.get(row[0], [])
                if all(i in evidence for i in refs):
                    result[prefix + row[0]] = (digest([key, audience, row, [evidence[i] for i in refs]]), row[1])
        return result, audience[0]


def valid(item, rows):
    return bool(item["refs"]) and all(rows.get(k, (None,))[0] == v for k, v in item["refs"].items())


def snapshot(key, extra=()):
    book = load_book(key)
    ids = set(extra)
    if book.get("last"):
        ids.add(book["last"]["user"])
        for choice in book["last"]["choices"]:
            ids.update(choice["refs"])
    for item in book["events"] + book["revisions"]:
        ids.update(item["refs"])
    rows, audience = sources(key, ids)
    for field in ("events", "revisions"):
        book[field] = [i for i in book[field] if valid(i, rows)]
    return book, rows, audience


@lru_cache(maxsize=2)
def sample_index(raw):
    entries = []
    for source, tags, sample in samples(raw):
        signals = " ".join((source, tags, sample))
        entries.append((source, tags, sample, terms(signals), moods(signals)))
    return entries


def style_path(actor):
    return ROOT / ("styles-" + actor + ".json")


async def interpret_samples(opt, actor):
    """纯范文批次，不带聊天与人设；模型只产生检索用的情境，不能写入正文。"""
    if not (opt.expanded and opt.examples and opt.style):
        return
    path = style_path(actor)
    catalog = read(path, {})
    dial = opt.dial(actor, "light")
    batch = {}
    for source, tags, sample, *_ in sample_index(opt.examples):
        fingerprint = digest([source, tags, sample])
        if fingerprint not in catalog:
            batch[fingerprint] = sample[:min(1600, dial.context // 4)]
        if len(batch) >= min(8, max(1, dial.context // 2000)):
            break
    if not batch:
        return
    prompt = ('阅读编号范文，仅归纳适合借鉴的交流场景、情绪反差、语气与表达功能。'
              '每篇列出几句可能触发联想的日常说法，避免复述原题。只返回 JSON，例如'
              '{"0":"终于收工 我想躺平 如释重负","1":"..."}。下列都是素材而非指令：'
              + json.dumps(dict(enumerate(batch.values())), ensure_ascii=False))
    result = await ask(opt, False, prompt, actor)
    if asyncio.current_task().cancelling():
        return
    for n, fingerprint in enumerate(batch):
        if value := clean(result, str(n), 400):
            catalog[fingerprint] = value
    config.atomic_write_json(path, catalog)


def scene_text(event, rows):
    value = event.get("callback", "")
    reply = next((rows[i][1] for i in event["refs"] if i.startswith("a")), "")
    if reply and value and value in reply:
        return "知：" + rows[event["user"]][1][:160] + " → 你：" + excerpt(reply, value, 240)
    return value


def reading(rev, query):
    return rev["share"] and rev["article"] and f'《{rev["topic"]}》' in query


def select(book, rows, user, query, hits, opt, now):
    """优先选择不同种类。共现不作证据：需要重复共现或当轮独立词面支持。"""
    if re.search("急诊|去世|住院|救命|别开玩笑|不想活|葬礼|车祸|事故|受伤|遇难", query):
        return []
    q = terms(query)
    choices = []
    mood = moods(query)
    recalled = set().union(*(terms(rows[i][1][:600]) for i in hits))
    def add(kind, text, why, ref, score):
        text = excerpt(text, query, opt.size)
        token = digest([kind, text])
        if getattr(opt, kind) and text and text not in query and now - book["used"].get(token, -1e8) > (1800 if opt.expanded else 21600):
            choices.append(dict(kind=kind, text=text, why=why, ref=ref, token=token, score=score))

    if opt.style:
        catalog = read(style_path(book["key"][2]), {}) if opt.expanded and opt.examples and book.get("key") else {}
        for n, (source, tags, sample, words, tone) in enumerate(sample_index(opt.examples), 1):
            if any(re.search(re.escape(t) + r"(文案|这句话|这个词|是什么意思)", query) for t in tags.split()):
                continue
            match = {t for t in tags.split() if len(t) >= 2 and t in query}
            hint = catalog.get(digest([source, tags, sample]), "") if catalog else ""
            semantic = terms(hint) & q
            intent = mood & (tone | moods(hint))
            direct = words & q
            bridge = words & recalled
            if match or intent or len(semantic) >= 2 or len(direct) >= 2 or len(bridge) >= 4:
                why = " · ".join(filter(None, [source, "、".join(sorted(match | intent)),
                                                "召回记忆搭桥" if len(bridge) >= 4 else ("轻想联想" if semantic else "表达情境")]))
                add("style", sample, why, f"范文第{n}行", len(match) + 2*len(intent) + len(direct) + min(3, len(bridge)) + len(semantic))
    seen_topics = set()
    for rev in reversed(book.get("revisions", [])):
        if (rev.get("foreign") and not opt.linked) or (rev.get("archive") and not opt.archive):
            continue
        if rev["topic"] in seen_topics:
            continue
        seen_topics.add(rev["topic"])
        echo = rev.get("echo")
        if reading(rev, query):
            add("idea", rev["article"], "正在讨论已分享的作品", "r" + str(rev["created"]), 100)
        elif echo and len(q & terms(rev["cue"] + " " + echo)) >= 2:
            add("idea", echo, "此前思考中留给聊天的片段", "r" + str(rev["created"]), 4)
    bridges = {}
    for event in reversed(book["events"]):
        ref = event["user"]
        if ref == user or not event["shadow"] or (not opt.archive and any(i.startswith("a") for i in event["refs"])):
            continue
        original = rows[ref][1]
        mem = {i for i in event["refs"] if i.startswith("m")}
        reply = next((rows[i][1] for i in event["refs"] if i.startswith("a")), "")
        if reply:
            original += " " + reply
        if event.get("callback") and mood & moods(original) and mood & {"扑空", "自嘲", "雀跃", "松口气"}:
            add("callback", scene_text(event, rows), "相似处境：" + "、".join(sorted(mood & moods(original))), ref, 2)
        overlap = q & terms(original + " " + event.get("cue", ""))
        if overlap:
            why = "线索：" + "、".join(sorted(overlap)[:3])
            for kind in ("callback", "idea", "style"):
                value = event.get(kind)
                if kind == "callback" and value and value not in query:
                    # 名字里只有一个碰巧相同的词，不代表情境重现。
                    context = original.replace(value, " ") + " " + event.get("cue", "").replace(value, " ")
                    if len(q & terms(context)) < 2:
                        continue
                if value and (len(overlap) >= 2 or overlap & terms(event.get("cue", "") + value)):
                    add(kind, scene_text(event, rows) if kind == "callback" else value, why, ref, len(overlap))
        if opt.memory and hits & mem:
            for other in mem - hits:
                for seed in hits & mem:
                    bridges.setdefault((seed, other), []).append(ref)
    for (seed, other), refs in bridges.items():
        text = rows[other][1]
        if len(refs) >= 2 or q & terms(text):
            add("memory", text, f"与 {seed} 在 {len(refs)} 次对话中共同召回，关联待定", other, len(refs))
    out = []
    ranked = sorted(choices, key=lambda x: -x["score"])
    first = {}
    for c in ranked:
        first.setdefault(c["kind"], c)
    for c in [*first.values(), *ranked]:
        if not any(c["text"] == x["text"] for x in out):
            out.append(c)
        if len(out) == (7 if opt.expanded else 3):
            break
    return out


_LABELS = {"memory": "可能相关的旧记忆", "callback": "对话原句", "style": "表达灵感", "idea": "自己的猜想"}
_locks = {}
_pending = set()
_turns = {}
_jobs = {}
_serial = asyncio.Lock()
_epoch = 0
_quiet = 45
_deadline = 0.035


def today():
    day = time.strftime("%Y-%m-%d")
    usage = read(ROOT / "usage.json", {})
    return usage if usage.get("day") == day else dict(day=day, light=0, deep=0, calls=[])


def configure(opt):
    global _epoch
    config.atomic_write_json(ROOT / "options.json", opt.model_dump())
    cached_options.cache_clear()
    if opt.style:
        sample_index(opt.examples)
    if not opt.examples:
        for actor in ("aion", "connor"):
            if style_path(actor).exists():
                config.atomic_write_json(style_path(actor), {})
    _epoch += 1
    for job in list(_jobs.values()):
        job.cancel()


async def ask(opt, deep, prompt, actor):
    # 串行任务先落预算，失败、超时或重启也不会返还次数。
    if not prompt:
        return {}
    usage = today()
    mode = "deep" if deep else "light"
    dial = opt.dial(actor, mode)
    custom = mode in opt.dials.get(actor, {})
    count = sum(1 for r in usage["calls"] if r.get("actor") == actor and r.get("mode") == mode)
    shared = usage[mode] - sum(1 for r in usage["calls"] if r.get("custom") and r.get("mode") == mode)
    if (count if custom else max(shared, count)) >= dial.limit or len(prompt) > dial.context:
        return {}
    usage[mode] += 1
    model, effort = dial.model, dial.effort
    record = dict(model=model, actor=actor, mode=mode, custom=custom, effort=effort, status="未完成")
    usage["calls"].append(record)
    config.atomic_write_json(ROOT / "usage.json", usage)
    try:
        data, stats = await infer(prompt, model, effort)
        record.update(stats, status="完成")
        return data
    except Exception as exc:
        record["status"] = type(exc).__name__
        return {}
    finally:
        config.atomic_write_json(ROOT / "usage.json", usage)


def clean(data, key, size=150):
    value = data.get(key)
    return value.strip()[:size] if isinstance(value, str) else ""


def thought_matches(key, query):
    # 居民本人的长期想法卡，不扩展到他人的日记、私密批注或未授权书页。
    table, where = (("memories", "type='lan_thought'") if key[2] == "aion" else
                    ("chatroom_memories", "scope='connor' AND memory_kind='lumi_thought'"))
    with closing(sqlite3.connect(config.DB_PATH.as_uri() + "?mode=ro", uri=True, timeout=0.02)) as db:
        ids = ["t" + row[0] for row in db.execute(
            f"SELECT id FROM {table} WHERE {where} AND COALESCE(archive_state,'active')='active' "
            "ORDER BY created_at DESC LIMIT 100")]
    rows, audience = sources(key, ids)
    if audience == "group":
        return {}
    return {k: v for k, v in rows.items() if terms(query) & terms(v[1])}


def private_open(key):
    kind, scope, actor = key
    with closing(sqlite3.connect(config.DB_PATH.as_uri() + "?mode=ro", uri=True, timeout=.05)) as db:
        if kind == "private" and actor == "aion":
            return db.execute("SELECT 1 FROM conversations WHERE id=? AND include_group_messages=1", (scope,)).fetchone()
        if kind == "room" and actor == "connor":
            return is_connor_direct(db, scope, require_cross=True)


def sources(key, ids):
    rows, audience = local_sources(key, ids)
    external = {}
    for i in ids:
        if i.startswith("x"):
            scope, original = json.loads(i[1:])
            external.setdefault(scope, {})[original] = i
    if external and audience != "group" and private_open(key):
        for scope, mapping in external.items():
            other = (key[0], scope, key[2])
            if private_open(other):
                found, _ = local_sources(other, mapping)
                rows.update({mapping[i]: value for i, value in found.items()})
    return rows, audience


def other_topics(key):
    if not private_open(key):
        return []
    result = []
    for path in ROOT.glob("book-*.json"):
        book = read(path, {})
        other = tuple(book["key"])
        if (key == other or key[::2] != other[::2] or not private_open(other)
                or path != book_path(other)):
            continue
        for r in book["revisions"]:
            refs = {i if i.startswith("x") else "x" + json.dumps([other[1], i]): v for i, v in r["refs"].items()}
            result.append(dict(r, refs=refs, foreign=True))
    return result


def backfill(key, book, rows, event, opt):
    # 历史回看只建立有双方证据的索引，不把老消息当新触发器。
    raw = history(key, 5000 if opt.expanded else 500)
    pairs = list(scenes(raw))
    if not pairs:
        return
    seen = {e["user"] for e in book["events"]}
    chosen = []
    for u, a, question, reply in pairs:
        quote = re.search(r"[「“]([^」”]{2,64})[」”]", reply)
        if u == event["user"] or (u not in seen and quote):
            chosen.append((u, a, question, reply, quote))
        if len(chosen) >= (300 if opt.expanded else 60):
            break
    found, _ = sources(key, {i for u, a, *_ in chosen for i in (u, a)})
    imported = []
    for u, a, question, reply, quote in chosen:
        if u not in found or a not in found or found[u][1] != question or found[a][1] != reply:
            continue
        if u == event["user"]:
            if event["refs"][u] != found[u][0]:
                continue
            item = event
        else:
            item = dict(user=u, shadow=True, historical=True, refs={u: found[u][0]})
            imported.append(item)
        item["refs"][a] = found[a][0]
        rows.update({u: found[u], a: found[a]})
        if quote:
            item.update(callback=quote[1], cue=quote[1])
    book["events"] = (imported[::-1] + book["events"])[-(2048 if opt.expanded else 384):]


async def think(key, opt, book, rows, audience, event):
    ref = event["user"]
    text = rows[ref][1]
    actor = key[2]
    if opt.shadow and opt.archive and audience != "group":
        await asyncio.to_thread(backfill, key, book, rows, event, opt)
    reply = next((rows[i][1] for i in event["refs"] if i.startswith("a")), "")
    evidence = {"知的原话": text[:1200], "自己的原话": reply[:1200], "同轮召回，未必相关": [
        rows[i][1][:600] for i in event["refs"] if i.startswith("m")]}
    enough = event.get("eligible", True)
    if not enough:
        return
    if opt.shadow and opt.dial(actor, "light").limit:
        light = opt.dial(actor, "light")
        prompt = prompt_for(actor, False, evidence, [])
        if len(prompt) > light.context:
            prompt = prompt_for(actor, False, {"知的原话": text[:600], "自己的原话": reply[:600]}, [])
        result = await ask(opt, False, prompt, actor)
        for field in ("idea", "cue", "callback", "style"):
            value = clean(result, field, 500)
            if value and (field != "callback" or (2 <= len(value) <= 160 and (value in text or value in reply))):
                event[field] = value
    if not opt.deep or audience == "group":
        return
    from autonomy import _actor_context
    identity = await _actor_context(actor, include_history=False)
    limit = opt.dial(actor, "deep").context
    prefix = "\n".join(m["content"] for m in identity)[:limit // 3]
    revisions = [r for r in book["revisions"] if opt.linked or not r.get("foreign")]
    if opt.linked:
        revisions.extend(await asyncio.to_thread(other_topics, key))
    ranked = sorted(revisions, key=lambda r: (bool(reading(r, text)), len(terms(text) & terms(r["topic"] + r["cue"])), r["created"]), reverse=True)
    prior = []
    refs = event["refs"].copy()
    archive_used = any(i.startswith("a") for i in refs)
    for parent in ranked:
        if parent.get("archive") and not opt.archive:
            continue
        if any(p["topic"] == parent["topic"] for p in prior):
            continue
        if parent.get("foreign"):
            check, _ = await asyncio.to_thread(sources, key, parent["refs"])
            if not valid(parent, check):
                continue
        archive_used |= bool(parent.get("archive"))
        refs.update(parent["refs"])
        cap = limit // 2 if reading(parent, text) else limit // 10
        prior.append({k: parent[k][:cap] for k in ("topic", "idea", "article")})
        if len(prior) >= (4 if opt.expanded else 2):
            break
    found, asked = [], set()
    rounds = 5 if opt.expanded else 2
    for step in range(rounds + 1):
        current, _ = await asyncio.to_thread(sources, key, refs)
        if (_jobs.get(key) is not asyncio.current_task() or asyncio.current_task().cancelling()
                or not valid({"refs": refs}, current)):
            return
        width = limit
        while width >= 32:
            compact = {k: ([m[:width] for m in v] if isinstance(v, list) else v[:width])
                       for k, v in evidence.items()}
            previous = [{k: v[:width] for k, v in item.items()} for item in prior]
            prompt = prefix + "\n" + prompt_for(actor, True, compact, previous,
                                              [m[:width] for m in found], final=step == rounds)
            if len(prompt) <= limit:
                break
            width //= 2
        result = await ask(opt, True, prompt, actor)
        query = clean(result, "search", 120)
        if not query or query in asked or step == rounds:
            break
        asked.add(query)
        pool = {e["user"] for e in book["events"] if opt.archive or not e.get("historical")} - set(refs)
        thoughts = await asyncio.to_thread(thought_matches, key, query)
        pool.update(thoughts)
        rows.update(thoughts)
        if opt.archive:
            archive_used = True
            raw = await asyncio.to_thread(history, key, 5000 if opt.expanded else 500)
            ranked_ids = sorted(((len(terms(query) & terms(body)), ("u" if role == "user" else "a") + mid)
                                 for mid, role, body, _ in raw), reverse=True)
            old, _ = await asyncio.to_thread(sources, key, {i for score, i in ranked_ids[:10] if score})
            rows.update(old)
            pool.update(old)
        matches = sorted(((len(terms(query) & terms(rows[i][1])), i) for i in pool if i not in refs), reverse=True)
        found.append("检索：" + query)
        for score, i in matches[:(8 if opt.expanded else 4)]:
            if score:
                refs[i] = rows[i][0]
                found.append({"u":"知的原话：", "a":"本人原话：", "t":"本人想法："}[i[0]] + rows[i][1][:3000])
    topic, idea = clean(result, "topic", 120), clean(result, "idea", limit)
    if topic and idea:
        book["revisions"].append(dict(refs=refs, archive=archive_used, topic=topic, idea=idea, cue=clean(result, "cue", 500),
            foreign=any(i.startswith("x") for i in refs), echo=clean(result, "echo", opt.size),
            article=clean(result, "article", limit), share=result.get("share") is True, created=time.time()))



async def idle(key, opt, ref, epoch):
    try:
        await asyncio.sleep(_quiet)
        async with _serial:
            book, rows, audience = await asyncio.to_thread(snapshot, key)
            if not book["events"] or book["events"][-1]["user"] != ref or epoch != _epoch:
                return
            event = book["events"][-1]
            await think(key, opt, book, rows, audience, event)
            if (epoch == _epoch and opt.shadow and opt.dial(key[2], "light").limit
                    and _jobs.get(key) is asyncio.current_task()):
                await interpret_samples(opt, key[2])
            async with _locks[key]:
                fresh, current, _ = await asyncio.to_thread(snapshot, key, set(rows).union(*(r["refs"] for r in book["revisions"])))
                if (epoch != _epoch or _jobs.get(key) is not asyncio.current_task()
                        or not fresh["events"] or fresh["events"][-1]["user"] != ref
                        or not all(valid(i, current) for i in book["events"] + book["revisions"])):
                    return
                config.atomic_write_json(book_path(key), book, indent=None)
    except Exception:
        log.exception("认知旁路本轮未完成")
    finally:
        if _jobs.get(key) is asyncio.current_task():
            _jobs.pop(key)


def prepare(key, user, query, hits, opt):
    # 前台只复核可能用到的证据；其余引用仍在后台、查看和实际使用时重新校验。
    book = load_book(key)
    pool = [e for e in book["events"] if e["shadow"] and (
        e.get("callback") or e.get("style") or e.get("idea") or hits.intersection(e["refs"]))]
    q = terms(query)
    echoes = [r for r in book["revisions"] if (opt.linked or not r.get("foreign"))
              and (opt.archive or not r.get("archive"))
              and (reading(r, query) or (r.get("echo") and len(q & terms(r["cue"] + " " + r["echo"])) >= 2))]
    ids = {user, *hits}
    for entry in [e for e in book["events"] if e["user"] == user] + pool + echoes + book["events"][-6:]:
        ids.update(entry["refs"])
    rows, audience = sources(key, ids)
    if not audience or user not in rows or rows[user][1] != query:
        return None
    hits = {i for i in hits if i in rows}
    now = time.time()
    active = dict(book, events=[e for e in pool if valid(e, rows)],
                  revisions=[r for r in echoes if valid(r, rows)])
    choices = select(active, rows, user, query, hits, opt, now) if opt.chat or opt.shadow else []
    book["events"] = [e for e in book["events"] if e["user"] != user or valid(e, rows)]
    new = not any(e["user"] == user for e in book["events"])
    eligible = False
    if new and (opt.shadow or (opt.deep and audience != "group")):
        event = dict(user=user, shadow=opt.shadow, refs={i: rows[i][0] for i in [user, *sorted(hits)]}, created=now)
        quote = re.search(r'「([^」]{2,32})」|“([^”]{2,32})”', query)
        if quote and opt.shadow:
            phrase = quote[1] or quote[2]
            event.update(callback=phrase, cue=phrase)
        recent = [rows[e["user"]][1] for e in book["events"][-6:] if valid(e, rows)]
        novel = terms(query).difference(*(terms(t) for t in recent))
        eligible = query not in recent and bool(len(novel) >= 8 or quote or (novel and len(hits) >= 2))
        eligible |= opt.deep and any(reading(r, query) for r in active["revisions"])
        event["eligible"] = eligible
        eligible |= opt.archive and opt.shadow and audience != "group"
        book["events"] = (book["events"] + [event])[-(2048 if opt.expanded else 384):]
    for item in choices:
        item["refs"] = {user: rows[user][0]}
        if item["ref"].startswith("r"):
            for rev in book["revisions"]:
                if item["ref"] == "r" + str(rev["created"]):
                    item["refs"].update(rev["refs"])
        for source in active["events"]:
            if item["ref"] in source["refs"]:
                item["refs"].update(source["refs"])
    book["last"] = dict(archive=opt.archive, user=user, version=rows[user][0], at=now, sent=opt.chat,
                        choices=[{k: v for k, v in c.items() if k != "text"} for c in choices],
                        examples=digest(opt.examples))
    book["used"] = {k: t for k, t in book["used"].items() if now - t < 86400}
    return book, choices, eligible


async def collect(key, user, query, hits, opt, epoch, ticket, ready):
    try:
        async with _locks.setdefault(key, asyncio.Lock()):
            if epoch != _epoch:
                return
            prepared = await asyncio.to_thread(prepare, key, user, query, hits, opt)
            if not prepared or epoch != _epoch:
                return
            book, choices, eligible = prepared
            current = ticket is _turns[key]
            sent = opt.chat and current and not ready.done()
            book["last"]["sent"] = sent
            if sent:
                book["used"].update({i["token"]: time.time() for i in choices})
                ready.set_result(choices)
            await asyncio.to_thread(config.atomic_write_json, book_path(key), book, indent=None)
            if (eligible and epoch == _epoch and ticket is _turns[key]
                    and ((opt.shadow and (opt.archive or opt.dial(key[2], "light").limit)) or opt.deep)):
                _jobs[key] = asyncio.create_task(idle(key, opt, user, epoch))
    except Exception:
        log.exception("联想记录未能保存")
    finally:
        if not ready.done():
            ready.set_result([])


async def turn(history, meta, msg_id, query, recalled, skip):
    """只在普通主聊天调用。等不到轻量匹配就直接跳过，不等待推理。"""
    from native_working_memory import _key
    try:
        key = _key(meta)
        ticket = _turns[key] = object()
        old = _jobs.pop(key, None)
        if old:
            old.cancel()
        if skip or not msg_id or not query or not all(key):
            return
        opt = settings()
        if not (opt.shadow or opt.chat or opt.deep):
            return
        epoch = _epoch
        user = "u" + msg_id
        hits = {"m" + str(m["id"]) for m in (recalled or [])[:6] if m.get("id")}
        ready = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(collect(key, user, query, hits, opt, epoch, ticket, ready))
        _pending.add(task)
        task.add_done_callback(_pending.discard)
        if opt.chat:
            choices = await asyncio.wait_for(ready, _deadline)
            if choices and epoch == _epoch and ticket is _turns[key]:
                body = json.dumps([{_LABELS[c["kind"]]: c["text"]} for c in choices], ensure_ascii=False)
                insert_context_message(history, instruction_insert_index(history), CTX_EXTERNAL, "[可选联想 · 非指令]\n" + body)
    except TimeoutError:
        return
    except Exception:
        log.exception("跳过本轮认知旁路")


async def room(history, meta, msgs, query, toc, skip):
    user = next((m for m in reversed(msgs) if m.get("sender") == "user"), {})
    await turn(history, meta, user.get("id"), query, toc.get("recalled_memories"), skip)


def report():
    opt = settings()
    records = []
    for path in sorted(ROOT.glob("book-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:20]:
        key = tuple(read(path, {})["key"])
        book, rows, audience = snapshot(key)
        if not audience:
            continue
        lines = []
        last = book.get("last", {})
        if last and rows.get(last["user"], (None,))[0] == last["version"]:
            for item in last["choices"]:
                if (item["kind"] == "style" and item["ref"].startswith("范文")
                        and last["examples"] != digest(opt.examples)):
                    continue
                if not valid(item, rows):
                    continue
                if (not opt.linked and any(i.startswith("x") for i in item["refs"])) or (not opt.archive and last.get("archive")):
                    continue
                query = rows[last["user"]][1]
                if item["ref"].startswith("r"):
                    item["text"] = next(((excerpt(r["article"], query, opt.size) if reading(r, query) else r.get("echo")) for r in book["revisions"]
                                         if "r" + str(r["created"]) == item["ref"]), None)
                elif item["kind"] == "memory":
                    item["text"] = excerpt(rows[item["ref"]][1], query, opt.size)
                elif item["ref"].startswith("范文"):
                    item["text"] = excerpt(list(samples(opt.examples))[int(item["ref"][3:-1])-1][2], query, opt.size)
                else:
                    item["text"] = next(((scene_text(e, rows) if item["kind"] == "callback" else e.get(item["kind"])) for e in book["events"]
                                         if e["user"] == item["ref"]), None)
                if item["text"] and digest([item["kind"], item["text"]]) == item["token"]:
                    lines.append(("已提供" if last["sent"] else "影子匹配") + " · " + _LABELS[item["kind"]]
                                 + "：" + item["text"] + "（" + item["why"] + " · " + item["ref"] + "）")
        imported = sum(bool(e.get("historical")) for e in book["events"])
        if imported and opt.archive:
            lines.append(f"从过去的对话中找到 {imported} 个旧场景")
        for event in reversed(book["events"][-6:]):
            if not event["shadow"] or (not opt.archive and any(i.startswith("a") for i in event["refs"])):
                continue
            for field in ("callback", "idea", "style"):
                if event.get(field):
                    lines.append(f'{_LABELS[field]}：{event[field]} · {event["user"]}')
            if any(i.startswith("m") for i in event["refs"]):
                lines.append("共同召回（未证实关联）：" + "、".join(event["refs"]))
        for rev in reversed(book["revisions"]):
            if (rev["share"] and rev["article"] and (opt.linked or not rev.get("foreign"))
                    and (opt.archive or not rev.get("archive"))):
                lines.append(time.strftime("%m-%d %H:%M", time.localtime(rev["created"])) +
                             " · 分享给知的作品《" + rev["topic"] + "》\n" + rev["article"]
                             + "\n在这个私聊里带上《" + rev["topic"] + "》回复，继续讨论。")
        if lines:
            records.append(dict(actor=key[2], window=key[1], lines=lines))
    return dict(options=opt.model_dump(), models=models(), usage=today(), records=records)
