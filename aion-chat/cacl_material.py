"""表达与旧场景共用的本地匹配，不另发向量请求。"""
from contextlib import closing
import re
import sqlite3

import config


def terms(text):
    words = re.findall(r"[a-z0-9]{2,}|[\u3400-\u9fff]+", text.lower())
    return {w[i:i+2] for w in words for i in range(len(w)-1)} - set(
        "今天 现在 刚才 怎么 我们 还是 就是 这个 那个 一个 真的 觉得 好像 有点 可能 可以 时候 但是".split())


# 词面之外，允许以相同的交流意图重逢。单个意图只作弱信号。
_MOODS = {
    "告别": "晚安 困了 睡啦 睡觉 眼皮 关灯 梦里 明天见",
    "松口气": "下班 终于 解脱 结束了 搞定 过关 收工 如释重负",
    "扑空": "错过 白跑 扑空 来晚 没赶上 关门了 售罄",
    "自嘲": "翻车 尴尬 破防 社死 闹笑话 手滑 乌龙",
    "安抚": "陪陪 抱抱 好累 委屈 难过 泄气 丧气 安慰",
    "雀跃": "太棒 成功 拿到啦 开心 好耶 庆祝 中奖",
}


def moods(text):
    return {label for label, words in _MOODS.items() if any(w in text for w in words.split())}


def samples(raw):
    # 兼容旧的一行一个标签；长文以独占一行的 --- 分隔，首行 @来源。
    for block in re.split(r"(?m)^---[ \t]*\r?$", raw):
        block = block.strip()
        if not block:
            continue
        if block.startswith("@"):
            title, _, body = block.partition("\n")
            if body.strip():
                yield title[1:][:120], "", body.strip()
        else:
            for line in block.splitlines():
                tags, sep, body = line.partition("|")
                if line.strip():
                    yield "", tags if sep else "", (body if sep else line).strip()


def excerpt(text, query, size):
    if len(text) <= size:
        return text
    positions = (text.find(t) for t in sorted(terms(query))[:32])
    pos = min((p for p in positions if p >= 0), default=0)
    start = max(0, min(len(text) - size, pos - size // 4))
    return text[start:start + size]


def is_connor_direct(db, scope, *, require_cross=False):
    """单聊房型里还有别的居民的单聊：成员表存在时只认第二 AI 自己的单聊房。"""
    cross = " AND r.include_cross_messages=1" if require_cross else ""
    has_members = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chatroom_members'"
    ).fetchone() is not None
    if not has_members:
        return db.execute(f"SELECT 1 FROM chatroom_rooms r WHERE r.id=? AND r.type='connor_1v1'{cross}", (scope,)).fetchone()
    return db.execute(
        f"SELECT 1 FROM chatroom_rooms r WHERE r.id=? AND r.type='connor_1v1'{cross} "
        "AND EXISTS (SELECT 1 FROM chatroom_members dm WHERE dm.room_id=r.id "
        "AND dm.member_id='connor' AND dm.left_seq IS NULL)",
        (scope,),
    ).fetchone()


def history(key, limit, before=None):
    """只取同一私聊的对话双方，不含工具和系统消息。返回从新到旧的行。"""
    kind, scope, actor = key
    if kind == "private" and actor == "aion":
        table, parent, role, speaker = "messages", "conv_id", "role", "assistant"
    elif kind == "room" and actor == "connor":
        table, parent, role, speaker = "chatroom_messages", "room_id", "sender", "connor"
    else:
        return []
    with closing(sqlite3.connect(config.DB_PATH.as_uri() + "?mode=ro", uri=True, timeout=.05)) as db:
        if kind == "room" and not is_connor_direct(db, scope):
            return []
        return db.execute(
            f"SELECT id,{role},content,created_at FROM {table} WHERE {parent}=? AND {role} IN ('user',?) "
            "AND created_at<=? ORDER BY created_at DESC,rowid DESC LIMIT ?",
            (scope, speaker, before if before is not None else float("inf"), limit)
        ).fetchall()


def scenes(rows):
    for reply, question in zip(rows, rows[1:]):
        if reply[1] == "user" or question[1] != "user" or reply[3] - question[3] > 3600:
            continue
        yield "u" + question[0], "a" + reply[0], question[2], reply[2]
