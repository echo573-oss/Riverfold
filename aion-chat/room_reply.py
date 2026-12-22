"""组装原两人在聊天室里的回复：写入前准备，提交内容、补读事件与实时帧取同一份数据。

只准备数据，不执行播放或定时任务。以前这两步在广播时另写一次库（主动语音卡片、[NEXT_CHAT] 决定），
补读事件先于第二次写入登记，载荷与提交后的内容对不上。
<autonomy_state> 仍按原样存库，补读与实时帧各自清洗（sync_log / autonomy_state）。
"""
import residents
from expressive_voice import VOICE_SPAN, append_voice_clip, extract
from proactive_companionship import extract_next_chat_decision


def prepare_room_reply(message):
    """返回 (消息, 下次主动聊天的分钟数)；只处理原两人的发言，其余发言者原样返回。"""
    sender = message.get("sender")
    if sender not in residents.LEGACY_IDS:
        return message, None
    data = dict(message)
    text = str(data.get("content") or "")
    if VOICE_SPAN.search(text):
        text, clips = extract(text)
        attachments = list(data.get("attachments") or [])
        if not any(isinstance(a, dict) and a.get("type") == "expressive_voice" for a in attachments):
            append_voice_clip(data, attachments, sender, clips)
        data["attachments"] = attachments
    text, decision = extract_next_chat_decision(text)
    data["content"] = text
    return data, decision if isinstance(decision, int) else None
