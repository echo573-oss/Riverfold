"""组装私聊助手回复。调用方选择身份；只准备数据，不执行播放或定时任务。"""
import residents
from autonomy_markup import strip_autonomy_state
from config import private_ai_name
from expressive_voice import VOICE_SPAN, append_voice_clip, extract
from proactive_companionship import extract_next_chat_decision


def prepare_private_reply(message):
    # 现役旧私聊没有独立的 sender 字段。新调用方可提供稳定身份和显示名。
    actor = residents.private_reply_actor(message)
    name = message.get("sender_name") or (private_ai_name() if actor == residents.PRIMARY else actor)
    data = dict(message, sender=message.get("sender") or name, sender_name=name)
    text = data["content"]
    if VOICE_SPAN.search(text):
        text, clips = extract(text)
        attachments = list(data.get("attachments") or [])
        if not any(isinstance(a, dict) and a.get("type") == "expressive_voice" for a in attachments):
            append_voice_clip(data, attachments, actor, clips)
        data["attachments"] = attachments
    text, decision = extract_next_chat_decision(text)
    data["content"] = strip_autonomy_state(text)
    # 非现役住户不能借用主住户的计时器。
    return data, decision if actor == residents.PRIMARY and isinstance(decision, int) else None
