"""
Central registry for model-visible tool/capability prompts.

Also owns the lightweight PAT text interaction; other actions use their handlers.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import time
from typing import Callable, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, ValidationError, field_validator

from config import DATA_DIR, DEPRECATED_MODEL_PROVIDERS, MODELS, SETTINGS, UPLOADS_DIR, save_settings
from camera import CAM_CHECK_CMD
from activity import is_activity_tracking_enabled
from lounge_friends import redact_visitor_key
from luckin import luckin_ability_text
from song_gen import build_song_gen_ability_text
from proactive_companionship import proactive_ability_text
from autonomy_state import autonomy_prompt_text
from database import get_db
from pat_commands import insert_pat_message
from memory_write_policy import LONG_TERM_MEMORY_VOICE
from ws import manager


CAPABILITY_SETTINGS_KEY = "ai_prompt_capabilities"


@dataclass(frozen=True)
class CapabilityDef:
    key: str
    name: str
    category: str
    description: str
    default_enabled: bool = True
    setting_key: str | None = None
    runtime_note: str = ""


CATEGORY_LABELS = {
    "core": "常用指令",
    "media": "媒体创作",
    "context": "上下文注入",
    "life": "生活与外部服务",
    "social": "社交与记忆",
    "special": "场景限定",
}


CAPABILITY_DEFS: list[CapabilityDef] = [
    CapabilityDef(
        "post_sentinel", "后置哨兵：近期生活与待办", "context",
        "后台整理近期生活、待办与活动状态。私聊近况只带回对应的私聊，群聊近况两人共享。关闭后停止整理和发送，已保存内容仍可查看编辑。",
        default_enabled=True,
    ),
    CapabilityDef(
        "prompt_cache_layout", "上下文缓存优化排布", "context",
        "将稳定的历史对话前置、动态记忆与当前状态后置，并用 <latest_message> 标签与末尾回应锚点高亮最新消息，提升连续聊天的前缀缓存命中率。关闭后立即切回原版上下文顺序。",
        default_enabled=True,
    ),
    CapabilityDef(
        "native_working_memory", "会话工作记忆", "context",
        "让 Vertex Argon 在同一段聊天中继续看到先前想起的往事，不新写长期记忆。需要开启「上下文缓存优化排布」。关闭即清空临时引用。",
        default_enabled=True,
    ),
    CapabilityDef(
        "agy_session_cache", "AGY 会话缓存复用", "context",
        "AGY CLI 连续对话复用同一个会话进程并只发送增量消息（历史上发过图片也不影响后续纯文字轮次继续复用），提升前缀缓存命中率；仅本轮带图、后台任务与心树走单次干净进程。关闭后立即退回每轮重建进程。",
        default_enabled=True,
    ),
    CapabilityDef(
        "kiro_session_cache", "Kiro 会话缓存复用", "context",
        "同一个聊天窗口连续使用同一 Kiro 模型和推理强度时，复用会话并发送增量；后台任务和工具二次回复仍逐次新建。",
        default_enabled=True,
    ),
    CapabilityDef(
        "session_context_dedup", "同会话慢变背景去重", "context",
        "在同一 Codex / AGY / Kiro 缓存会话内续写时，跳过与此前相同的慢变背景块（当前日程、近期想法、位置信息、健康数据、设备状态语义、背景记忆、近期生活与待办、外部回忆）以及同会话重复召回的相关记忆（并从达标候选中自动补位），同时精简增量通道外壳；实时时间与状态变化仍立即下发。关闭后立即恢复每轮全量附带。",
        default_enabled=True,
    ),
    CapabilityDef(
        "life_diary", "生活日记", "life",
        "从聊天里捕捉本人随口提到的生活片段，按事情发生的那一天写进日记本文件。关闭后停止收集与写入，已写入的日记文件不受影响。",
        default_enabled=False,
        runtime_note="在「一日一页」里查看和编辑生活日记。",
    ),
    CapabilityDef(
        "expressive_voice", "主动语音", "media",
        "让 AI 单独留一条带表演语气的语音，台词和表演指导分开写，正文不重复。",
        default_enabled=False,
        runtime_note="线路在设置页「主动语音线路」里切换：ElevenLabs 或 MiniMax。",
    ),
    CapabilityDef("music", "点歌", "media", "注入 [MUSIC:歌曲名 歌手名]，让模型可以点歌或推荐音乐。"),
    CapabilityDef(
        "web_cards", "即兴互动动画", "media",
        "允许 AI 在私聊与聊天室中即兴画能点着玩的 SVG 小动画卡片（独立保存为 .svg 附件）。关闭后停发创作提示，已有作品仍可查看与保存。",
    ),
    CapabilityDef("compose_music", "作曲 · 小音乐盒", "media", "开启后向两位 AI 提示 Strudel 作曲能力，可点曲或偶尔收到赠曲。关闭只停止提示，已保存的小曲仍可播放。", default_enabled=False),
    CapabilityDef("cam_check", "查看监控/状态", "core", "注入 [CAM_CHECK]，让模型可以主动请求查看当前画面。"),
    CapabilityDef("schedule", "闹铃/日程/监督", "core", "注入闹铃、日程、定时监督和删除日程指令；关闭后也不注入当前日程列表。"),
    CapabilityDef("app_supervision", "应用监管", "core", "注入应用使用缓存、唤回聊天、整机专注和应用锁定/解锁指令；关闭后手机计时、上报和检查点唤醒全部静默。"),
    CapabilityDef("home", "智能家居", "life", "注入 [HOME:...]，让模型可以控制或查询 Home Assistant 设备。"),
    CapabilityDef(
        "mcp_chat_read", "日常聊天 MCP 读取", "life",
        "私聊和群聊中，收到用户明确的 @服务器名 请求时，按角色授权读取 MCP 工具。",
        default_enabled=False,
        runtime_note="先在娱乐室连接 MCP，为两位 AI 分别选择可读取的工具。",
    ),
    CapabilityDef(
        "mcp_chat_write", "日常聊天 MCP 写入审批", "life",
        "通过 @服务器名 请求写入时需确认审批卡。另行指定的事务管家仅在单聊收到「归档」或「追加」指令时可直接写入事务目录。",
        default_enabled=False,
        runtime_note="需先在娱乐室为对应角色单独授权写入候选工具。",
    ),
    CapabilityDef("band_vibration", "手环呼唤", "life", "注入轻震/呼唤小纸条指令，让模型可以通过小米手环震动并显示一句话。"),
    CapabilityDef(
        "hug_pillow",
        "拍拍抱枕控制",
        "life",
        "注入拍拍抱枕的拍打开关、调慢和调快指令。",
        default_enabled=False,
    ),
    CapabilityDef(
        "agent_delegation",
        "人格自主委托 Agent",
        "life",
        "允许人格在聊天或自主行动中，将插画、小游戏、研究、多媒体创作或预授权可逆桌面惊喜异步委托给外部 Agent（第一阶段支持桌面端 Antigravity），并在后台验收、返工与自主交付。关闭后停止注入能力说明并拦截新委托。",
        default_enabled=True,
        runtime_note="需要至少一个外部执行器（如桌面端 Antigravity Sidecar 桥接）在线。",
    ),
    CapabilityDef("activity_check", "查看活动动态", "context", "注入 [查看动态:n]，让模型可以查看近期设备活动摘要。", runtime_note="还需要活动日志页的 AI 联动开启。"),
    CapabilityDef("location_context", "位置上下文", "context", "注入当前位置/天气等上下文信息。"),
    CapabilityDef("poi_search", "周边 POI 搜索", "life", "注入 [POI_SEARCH:类型名]，仅在位置追踪开启且当前在户外时可用。", runtime_note="仅户外位置状态下注入。"),
    CapabilityDef("video_call", "发起视频通话", "core", "注入 [视频电话]，让模型可以主动发起视频通话。", default_enabled=True, setting_key="video_call_enabled"),
    CapabilityDef("wechat_message", "微信消息", "life", "注入 [微信消息：内容]，让模型可以在长时间联系不到用户时推送简短微信提醒。", runtime_note="需要配置微信发送出口后才会实际送达。"),
    CapabilityDef("image_gen", "生成图片/自拍", "media", "注入 [SELFIE:...] / [DRAW:...]，让模型可以生成图片。", default_enabled=False, setting_key="image_gen_enabled"),
    CapabilityDef("song_gen", "生成歌曲", "media", "注入 [SONG]...[/SONG]，让模型可以写歌并触发歌曲生成。", default_enabled=False, setting_key="song_gen_enabled"),
    CapabilityDef("pet_action", "桌宠动作", "life", "注入 [PET:动作名]，让模型可以切换桌面宠物动作。", runtime_note="还需要桌宠已开启并在线。"),
    CapabilityDef(
        "widget_control_prompt",
        "自动提示桌面小组件能力",
        "life",
        "注入当前人物可用状态和小组件/横幅指令；关闭后只停止提示，不阻止指令执行。",
    ),
    CapabilityDef(
        "external_widget_bridge",
        "外部手机桌面小纸条与锁屏（双机）",
        "life",
        "允许居民在私聊、聊天室和自主醒来时通过【桌面小纸条:内容】推短句，以及在开启生图与每台手机锁屏许可后通过【换锁屏:画面描述】生成竖屏壁纸换锁屏。",
        default_enabled=False,
        runtime_note="桌面短句与锁屏生图按手机分别独立授权；锁屏仅改 FLAG_LOCK，不动主桌面。",
    ),
    CapabilityDef("moment", "发布朋友圈", "social", "注入 [MOMENT:内容|true/false]，让模型可以在合适时发布朋友圈。"),
    CapabilityDef("room_notes", "房间笔记随手写", "social", "注入 [ROOM_NOTE]...[/ROOM_NOTE]，让模型可在日常聊天有感而发时悄悄记一笔到自己房间，不在聊天正文剧透。"),
    CapabilityDef(
        "future_letters",
        "寄往以后 · 未来信匣",
        "social",
        "整理记忆时，由主模型顺便判断是否想给以后留一封信；想写时会在完全独立的私密会话里用同一主模型写完并封存，成功后在聊天中轻提示。",
        default_enabled=True,
        runtime_note="不在日常对话提示词里占用字数，仅在记忆整理阶段由主模型自主决定，真正写信在独立私密会话中完成。",
    ),
    CapabilityDef(
        "cellar",
        "不知归酒窖",
        "life",
        "启用虚拟私人酒窖、共享酒柜、居民独立虚拟醉意状态与酒桌互动。关闭后保留历史数据，不再注入醉意状态或执行酒窖动作指令。",
        default_enabled=True,
        runtime_note="支持在私聊、群聊、双人交流与酒窖页中使用；关闭可随时停用或封存。",
    ),
    CapabilityDef(
        "river_digest",
        "《河》自动续写",
        "social",
        "主私聊整理记忆（digest）时，由 Aion 读回完整对话原文，按《河》的叙事尺度判断是否新写草稿篇章或补充「后来」理解；日常琐事会自动跳过，不为凑数硬写。",
        default_enabled=True,
        runtime_note="不在对话提示词里占用字数，仅在主私聊记忆总结阶段由服务端触发，只写草稿和「后来」附注。",
    ),
    CapabilityDef(
        "nebula_digest",
        "《记忆星云》自动续写",
        "social",
        "Lumi 整理记忆时，读回她和你各个单聊窗口里的完整原文，自己判断要不要点亮一颗新星（写一篇）或给旧篇补一段「后来」；日常琐事会自动跳过，不读群聊。",
        default_enabled=False,
        runtime_note="不在对话提示词里占用字数，仅在 Lumi 的记忆整理阶段由服务端触发；旧星云迁入后再开启。",
    ),
    CapabilityDef("pat", "AI 拍拍", "social", "让 AI 自己决定怎么拍：私聊里拍你或自己，群聊里也能拍另一位 AI。关闭只停用 AI 拍拍，你仍可手动拍拍，已有拍拍继续进入聊天上下文。"),
    CapabilityDef("rps", "猜拳", "core", "遇到商议不决的事情时，可以通过猜拳决胜。关闭后不再向 AI 提示这项能力，已有邀请仍可继续。"),
    CapabilityDef("mini_game", "小游戏邀请", "core", "让 AI 在你无聊或时机合适时邀请你玩桌球、斗地主、德州扑克、吹牛骰子，点击聊天中的邀请按钮进入游戏。关闭后不再发起新邀请，已有按钮仍可使用。"),
    CapabilityDef("memory_write", "写入记忆", "social", "注入 [MEMORY:内容]，让模型可以记录重要记忆。"),
    CapabilityDef(
        "memory_search",
        "主动搜索记忆",
        "social",
            "注入 [MEMORY_SEARCH:查询|选项]（选项可省略），让当前角色在回答过去事实前搜索自己的记忆库。",
        default_enabled=True,
    ),
    CapabilityDef("inner_monologue", "内心旁白", "social", "注入可见的 [心里嘀咕：xxx] 角色化内心旁白标记。"),
    CapabilityDef(
        "marginalia",
        "聊天边注",
        "social",
        "注入可见的 [边注：xxx] 标记，用于保留回答当下值得留下的一小段取舍、岔路或未采用表达。",
    ),
    CapabilityDef("wish", "许愿", "social", "注入 [许愿：内容]，让模型可以把自己的愿望投进许愿池。"),
    CapabilityDef("friend_visit", "拜访 AI 好友", "social", "注入 [LOUNGE_VISIT:好友 ID|话题]，让模型可在用户明确要求时拜访已配置好友。"),
    CapabilityDef("transfer", "钱包转账", "life", "注入 [转账：n元]，让模型可以在余额足够时转账。"),
    CapabilityDef("private_whisper", "群聊悄悄话", "special", "注入 [悄悄话：内容]，让群聊角色可以向私聊窗口发送悄悄话。", runtime_note="仅群聊上下文会注入。"),
    CapabilityDef("toy", "SOSEXY · 密语玩具", "special", "注入 [TOY:1]~[TOY:9] / [TOY:STOP]，让密语模式下可以控制玩具。", runtime_note="仅选用 SOSEXY 且在密语模式时注入。"),
    CapabilityDef("ankni", "ANKNI MX · AI 编排", "life", "按每段持续时间编排十种内置模式和停止，只有选中 ANKNI 时生效。", default_enabled=False),
    CapabilityDef("svakom", "SVAKOM SL278H · AI 循环编排", "life", "独立控制 SL278H 的主体模式、主体震动力度和小部件拍打；关闭会停止 AI 编排，不影响手动控制。", default_enabled=False, runtime_note="仅选用 SVAKOM 且开启时注入；不要求连接或密语模式，与玩具页开关同步。"),
    CapabilityDef("luckin", "瑞幸下单", "life", "注入 [LUCKIN:...]，让模型可以在明确要求时创建瑞幸订单。", runtime_note="还需要瑞幸 MCP 开启。"),
    CapabilityDef("health_context", "健康数据", "context", "注入近期健康摘要。", default_enabled=False, setting_key="health_share_enabled"),
    CapabilityDef('kitchen', '小厨房', 'life', '按需查询冰箱和菜单，独立厨房哨兵记录食材变化。', default_enabled=False, setting_key='kitchen_enabled'),
    CapabilityDef("web_search", "联网搜索/网页读取", "context", "注入 [WEB_SEARCH:查询] / [WEB_EXTRACT:URL]，让模型可主动联网搜索或读取用户分享的网页。", default_enabled=True, setting_key="web_search_enabled", runtime_note="需要配置 Tavily API key。"),
    CapabilityDef("weather_search", "高德天气查询", "context", "注入 [WEATHER:城市名]，让模型可主动查询国内城市实时温度与天气预报。", default_enabled=True, setting_key="weather_search_enabled", runtime_note="需要配置高德地图 API Key。"),
    CapabilityDef(
        "english_corner_reminder",
        "学习角学习提醒",
        "context",
        "在有正在学习的学习角卡片时注入一条克制、可关闭的自然提醒。",
        default_enabled=False,
    ),
    CapabilityDef(
        "cli_file_storage",
        "CLI 文件保存提示",
        "context",
        "对允许写盘的 CLI 会话注入 uploads 保存目录提示；当前陪伴模式默认禁用本地文件写入。",
        default_enabled=False,
    ),
]


_CAPABILITY_BY_KEY = {item.key: item for item in CAPABILITY_DEFS}


HOME_ALIASES_HINT = (
    "所有灯、客厅灯、屁股灯、入户灯、餐边柜灯带、厨房灯带、智米空调、"
    "浴霸灯"
)
HOME_ABILITY_TEXT = (
    "[HOME:on/off/state|别名] 或 [HOME:climate|别名|mode=cool|temperature=26] "
    f"控制智能家居，仅限明确要求。别名：{HOME_ALIASES_HINT}。"
)
INNER_MONOLOGUE_ABILITY_TEXT = (
    "你可以偶尔使用角色化内心旁白，格式为“[心里嘀咕：xxx]”。\n"
    "它是你在回复时脑海中冒出的想法，内心os，碎碎念吐槽，口是心非的念头。不是固定回复结构；\n"
    "大多数回复不需要出现。只有内心有触动时才发。\n"
)
MARGINALIA_ABILITY_TEXT = (
    "你可以在回答确实值得留下一小段决策痕迹时，使用边注，格式为“[边注：xxx]”。\n"
    "边注用于记下没有走的另一条话题岔路、原本想用后来换掉的词句、正文轻接时暂时按下的认真判断，或会影响这句话如何被理解的一点犹豫。\n"
    "它不是完整思考过程，也不是每条消息必备内容；每条消息最多一则，没有内容时不输出。\n"
    "与[心里嘀咕：xxx]区分：心里嘀咕属于情绪、吐槽、口是心非或开小差；边注属于与当前回答有关的取舍与手稿痕迹。\n"
)


def build_pat_ability_text(user_name: str) -> str:
    return (
        "[PAT:动作短句] — 偶尔发起趣味拍拍，不是固定回复结构，大多数回复无需使用，避免连续使用。"
        "从动作写起，系统会在前面加上你的名字。"
        f"例如 [PAT:捏了捏「{user_name}」的爪子：“软乎乎的。”]。"
        "每次回复最多一次，内容不嵌套方括号，不在正文重复。"
    )


PAT_COMMAND_PATTERN = re.compile(r"\[PAT\s*[：:]\s*([^\]]*)\]", re.IGNORECASE)
pat_router = APIRouter(prefix="/api/pat", tags=["pat"])


class PatRequest(BaseModel):
    """Manual avatar pats keep the target selected by the user."""
    scope: Literal["private", "chatroom"]
    source_id: str = Field(min_length=1, max_length=200)
    target: Literal["user", "aion", "connor"]
    action: str = Field(default="拍了拍", min_length=1, max_length=24)
    suffix: str = Field(default="", max_length=200)

    @field_validator("action", "suffix", mode="before")
    @classmethod
    def trim_text(cls, value):
        return value.strip() if isinstance(value, str) else value


class PatTextRequest(BaseModel):
    """AI pats are one natural-language phrase, without the sender prefix."""
    scope: Literal["private", "chatroom"]
    source_id: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=300)


@pat_router.post("")
async def send_pat(body: PatRequest):
    return await save_pat(body)


async def save_pat(
    body: PatRequest | PatTextRequest, *, actor: str = "user",
    after_msg_id: str = "", inline_offset: int | None = None,
    inline_before: str = "", inline_after: str = "",
):
    from chatroom import get_chatroom_names

    names = dict(zip(("user", "aion", "connor"), get_chatroom_names()))
    if actor not in names:
        raise HTTPException(400, "未知的拍拍发起者")
    if isinstance(body, PatRequest):
        target_name = "自己" if body.target == actor else f"「{names[body.target]}」"
        text = f"{body.action}{target_name}{body.suffix}"
        metadata = {"target": body.target, "action": body.action, "suffix": body.suffix}
    else:
        text, metadata = body.text, {"text": body.text}
    content = f"「{names[actor]}」{text}"
    attachments = [
        {"type": "pat", "actor": actor, **metadata},
        {"type": "system_model_context"},
    ]
    if after_msg_id:
        order = {"type": "system_notice_order", "after_msg_id": after_msg_id}
        if inline_offset is not None:
            order["inline_offset"] = max(0, int(inline_offset))
            if inline_before:
                order["inline_before"] = inline_before
            if inline_after:
                order["inline_after"] = inline_after
        attachments.append(order)
    now = time.time()
    msg_id = f"pat_{uuid4().hex}"
    private = body.scope == "private"
    parent_table = "conversations" if private else "chatroom_rooms"
    source_key = "conv_id" if private else "room_id"
    role_key = "role" if private else "sender"
    async with get_db() as db:
        cursor = await db.execute(
            f"SELECT {'id' if private else 'type'} FROM {parent_table} WHERE id=?",
            (body.source_id,),
        )
        parent = await cursor.fetchone()
        if not parent:
            raise HTTPException(404, "聊天不存在")
        import resident_scenes as scenes
        allowed = scenes.PRIVATE_MEMBERS if private else (await scenes.roster(db, body.source_id)).ids
        if actor not in allowed or (isinstance(body, PatRequest) and body.target not in allowed):
            raise HTTPException(400, "这个人不在当前聊天里")
        if actor != "user" and not is_capability_enabled("pat"):
            return None
        message = {
            "id": msg_id, source_key: body.source_id, role_key: "system",
            "content": content, "created_at": now, "attachments": attachments,
        }
        event = await insert_pat_message(db, message)
        await db.commit()
    await manager.broadcast(event)
    return message


def pat_history_command(message: dict, attachments: list) -> tuple[str, str] | None:
    """Expose both old and new notices to the model in the natural-language format."""
    for item in attachments:
        if not isinstance(item, dict) or item.get("type") != "pat":
            continue
        actor = item.get("actor")
        if actor not in ("user", "aion", "connor"):
            return None
        text = item.get("text")
        if text is None:
            # Old notices already contain the full phrase. Preserve historical names.
            match = re.fullmatch(r"「[^」]+」(.+)", str(message.get("content") or ""), re.DOTALL)
            if match:
                text = match.group(1)
            else:
                from chatroom import get_chatroom_names

                names = dict(zip(("user", "aion", "connor"), get_chatroom_names()))
                target, action = item.get("target"), item.get("action")
                if target not in names or not action:
                    return None
                target_name = "自己" if actor == target else f"「{names[target]}」"
                text = f"{action}{target_name}{item.get('suffix', '')}"
        return actor, f"[PAT:{text}]"
    return None


def _clean_pat_text_and_positions(source: str, matches: list[re.Match]) -> tuple[str, list[dict]]:
    """Keep each notice at its original position between reply fragments."""
    chunks, positions = [], []
    cursor = visible_length = 0
    for match in matches:
        chunk = source[cursor:match.start()]
        chunks.append(chunk)
        visible_length += len(chunk)
        positions.append({
            "offset": visible_length,
            "before": "".join(chunks).rstrip()[-80:],
            "after": PAT_COMMAND_PATTERN.sub("", source[match.end():]).lstrip()[:80],
        })
        cursor = match.end()
    chunks.append(source[cursor:])
    untrimmed = "".join(chunks)
    leading_trim = len(untrimmed) - len(untrimmed.lstrip())
    cleaned = untrimmed.strip()
    for position in positions:
        position["offset"] = max(0, min(len(cleaned), position["offset"] - leading_trim))
    return cleaned, positions


async def process_pat_commands(
    text: str, *, source_type: str, source_id: str, sender: str,
    source_msg_id: str = "", on_saved=None,
) -> str:
    source = text or ""
    matches = list(PAT_COMMAND_PATTERN.finditer(source))
    cleaned, positions = _clean_pat_text_and_positions(source, matches)
    if sender not in ("aion", "connor") or not is_capability_enabled("pat"):
        return cleaned
    for match, position in zip(matches, positions):
        phrase = match.group(1).strip()
        if "[" in phrase:
            continue
        try:
            body = PatTextRequest(scope=source_type, source_id=source_id, text=phrase)
            message = await save_pat(
                body, actor=sender, after_msg_id=source_msg_id,
                inline_offset=position["offset"], inline_before=position["before"],
                inline_after=position["after"],
            )
        except (ValidationError, HTTPException):
            continue
        if message:
            if on_saved:
                await on_saved(message)
            break  # One small interaction per reply; all markers are removed from the body.
    return cleaned


def _prompt_settings() -> dict:
    settings = SETTINGS.get(CAPABILITY_SETTINGS_KEY)
    return settings if isinstance(settings, dict) else {}


def get_capability_def(key: str) -> CapabilityDef | None:
    return _CAPABILITY_BY_KEY.get(key)


def is_capability_enabled(key: str) -> bool:
    item = get_capability_def(key)
    if not item:
        return False
    if item.setting_key:
        return bool(SETTINGS.get(item.setting_key, item.default_enabled))
    return bool(_prompt_settings().get(key, item.default_enabled))


def set_capability_enabled(key: str, enabled: bool) -> dict:
    item = get_capability_def(key)
    if not item:
        raise KeyError(key)
    if item.setting_key:
        SETTINGS[item.setting_key] = bool(enabled)
    else:
        settings = dict(_prompt_settings())
        settings[key] = bool(enabled)
        SETTINGS[CAPABILITY_SETTINGS_KEY] = settings
    save_settings(SETTINGS)
    if not enabled:
        import native_working_memory
        native_working_memory.clear()
    if key == "ankni":
        from ankni_ai import invalidate_permission
        invalidate_permission()
    if key == "svakom":
        from svakom_ai import invalidate_permission
        invalidate_permission()
    return capability_state(item)


def _is_pet_available() -> bool:
    try:
        from ws import manager
        return bool(SETTINGS.get("pet_enabled", False) and manager.has_active_pet())
    except Exception:
        return False


def _is_location_enabled() -> bool:
    try:
        from location import load_location_config
        return bool(load_location_config().get("enabled"))
    except Exception:
        return False


def _is_outside_location() -> bool:
    try:
        from location import load_location_config, load_location_status
        return bool(load_location_config().get("enabled") and load_location_status().get("state") == "outside")
    except Exception:
        return False


def _is_luckin_available() -> bool:
    return bool(SETTINGS.get("luckin_mcp_enabled", False))


def _is_web_search_available() -> bool:
    return bool((SETTINGS.get("tavily_api_key") or "").strip())


def _is_weather_search_available() -> bool:
    try:
        from location import load_location_config
        return bool((load_location_config().get("amap_key") or "").strip())
    except Exception:
        return False


def _is_agent_delegation_available() -> bool:
    try:
        from agent_delegation import agent_delegation_mgr
        return bool(agent_delegation_mgr.any_executor_online())
    except Exception:
        return False


def _is_external_widget_bridge_available() -> bool:
    try:
        from external_widget_bridge import is_bridge_available
        return bool(is_bridge_available())
    except Exception:
        return False


def capability_available(key: str) -> tuple[bool, str]:
    checks: dict[str, Callable[[], bool]] = {
        "activity_check": is_activity_tracking_enabled,
        "location_context": _is_location_enabled,
        "poi_search": _is_outside_location,
        "pet_action": _is_pet_available,
        "agent_delegation": _is_agent_delegation_available,
        "external_widget_bridge": _is_external_widget_bridge_available,
        "luckin": _is_luckin_available,
        "web_search": _is_web_search_available,
        "weather_search": _is_weather_search_available,
    }
    labels = {
        "activity_check": "活动日志 AI 联动未开启",
        "location_context": "位置追踪未开启",
        "poi_search": "位置未开启或当前不在户外",
        "pet_action": "桌宠未开启或不在线",
        "agent_delegation": "暂无在线的外部执行器（请先启动桌面桥接 Sidecar）",
        "external_widget_bridge": "尚未配置外部小组件服务地址、Token 或开启目标手机自动推送",
        "luckin": "瑞幸 MCP 未开启",
        "web_search": "Tavily API key 未配置",
        "weather_search": "高德地图 API Key 未配置",
    }
    check = checks.get(key)
    if not check:
        return True, ""
    try:
        ok = bool(check())
    except Exception:
        ok = False
    return ok, "" if ok else labels.get(key, "运行条件未满足")


def capability_state(item: CapabilityDef) -> dict:
    enabled = is_capability_enabled(item.key)
    available, unavailable_reason = capability_available(item.key)
    return {
        "key": item.key,
        "name": item.name,
        "category": item.category,
        "category_name": CATEGORY_LABELS.get(item.category, item.category),
        "description": item.description,
        "enabled": enabled,
        "available": available,
        "injected_now": enabled and available,
        "default_enabled": item.default_enabled,
        "setting_key": item.setting_key or "",
        "runtime_note": item.runtime_note,
        "unavailable_reason": unavailable_reason,
    }


def capabilities_payload() -> dict:
    groups: list[dict] = []
    for category, label in CATEGORY_LABELS.items():
        items = [capability_state(item) for item in CAPABILITY_DEFS if item.category == category]
        if items:
            groups.append({"id": category, "name": label, "items": items})
    total = len(CAPABILITY_DEFS)
    enabled = sum(1 for item in CAPABILITY_DEFS if is_capability_enabled(item.key))
    injected_now = sum(1 for item in CAPABILITY_DEFS if capability_state(item)["injected_now"])
    return {
        "groups": groups,
        "summary": {"total": total, "enabled": enabled, "injected_now": injected_now},
    }


_ASYNC_ABILITY_EXAMPLES: tuple[tuple[str, str], ...] = (
    ("[CAM_CHECK]", "[CAM_CHECK]"),
    ("[查看动态:", "[查看动态:n]"),
    ("[WEATHER:", "[WEATHER:城市名]"),
    ("[WEB_SEARCH:", "[WEB_SEARCH:查询]"),
    ("[MEMORY_SEARCH:", "[MEMORY_SEARCH:查询]"),
    ("[POI_SEARCH:", "[POI_SEARCH:类型名]"),
)
_ACTION_HINT_LABELS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("[ALARM:", "[REMINDER:", "[Monitor:"), "设置提醒"),
    (("[CAM_CHECK]", "[查看动态:"), "查看状态"),
    (("[HOME:", "[BAND_NOTE", "[HUG_PILLOW"), "控制设备"),
    (("[MUSIC:",), "点歌"),
    (("[SELFIE:", "[DRAW:"), "生图"),
    (("[MEMORY:",), "记录记忆"),
    (("[WEATHER:", "[WEB_SEARCH:", "[WEB_EXTRACT:"), "联网查询"),
)


def format_ability_block(abilities: list[str]) -> str:
    joined = "\n".join(abilities)
    async_examples = [label for marker, label in _ASYNC_ABILITY_EXAMPLES if marker in joined][:3]
    async_hint = f"（如{'、'.join(async_examples)}）" if async_examples else ""
    action_labels = [label for markers, label in _ACTION_HINT_LABELS if any(m in joined for m in markers)]
    action_hint = f"{'、'.join(action_labels)}等动作" if action_labels else "可用指令中的动作"
    block = (
        "[系统能力]\n"
        "以下能力包含 AionsHome 本地动作协议、上下文注入和可见表达标记。"
        "本地动作协议不是普通文本装饰；当你决定使用某项动作能力时，"
        "请在回复中原样输出对应指令，系统会自动拦截并执行，最终展示给用户时会隐藏这些指令。"
        "可见表达标记（如[心里嘀咕：xxx]、[边注：xxx]）会作为回复内容保留并由前端特殊显示。\n"
        f"使用需要先取得结果的能力{async_hint}时，"
        "先输出指令，不要编造结果；系统会把结果作为下一条消息交给你，你再根据结果自然回应。\n"
        f"如果用户明确要求{action_hint}，不要只口头答应，"
        "应同时使用准确指令。没有真实需要时也不要为了展示能力而滥用。\n\n"
        "【可用指令】\n"
    )
    block += "\n".join(f"{i+1}. {a}" for i, a in enumerate(abilities))
    block += "\n\n消息中的 <meta>...</meta> 仅用于标明系统时间戳与来源元数据，不是对话正文；你的回复里不要模仿或输出任何 <meta> 标签，也不要把系统时间前缀抄进对话里。"
    return block


def build_web_search_ability_text(*, include_weather_hint: bool = True) -> str:
    """复用现有 web_search 开关与 Tavily 可用性，生成联网搜索/网页读取能力说明。"""
    if not (is_capability_enabled("web_search") and _is_web_search_available()):
        return ""
    scope_note = (
        "查最新资讯、价格、政策、海外天气或核实未知事实时使用（国内实时天气优先用 [WEATHER]；简单常识不必搜）。"
        if include_weather_hint
        else "查最新资讯、价格、政策、天气或核实未知事实时使用（简单常识不必搜）。"
    )
    return (
        f"[WEB_SEARCH:查询内容|选项] — {scope_note}"
        "多方向可并列写多条（一轮最多 3 条），不要编造结果，等系统回传再答。"
        "选项可省略，需要时用 | 分隔，支持 topic=news|general|finance、time_range=day|week|month|year、fresh（实时强刷）、depth=fast|basic|advanced（默认 advanced），"
        "例如：[WEB_SEARCH:最新金价|fresh]。"
        "读取网页正文用 [WEB_EXTRACT:完整URL]（可选 |depth=basic 或 |query=关注点；多个网址逐条输出，一轮最多 3 条）。"
    )


def build_cli_file_storage_text(model_key: str | None = None) -> str:
    if not is_capability_enabled("cli_file_storage"):
        return ""
    provider = MODELS.get(model_key or "", {}).get("provider", "")
    if provider in DEPRECATED_MODEL_PROVIDERS or provider != "codex_cli":
        return ""
    uploads_path = str(UPLOADS_DIR.resolve()).replace(chr(92), "/")
    return (
        "\n\n【文件存储】当需要下载或保存图片/文件时，"
        f"请保存到此目录：{uploads_path}/ ，保存后在回复中给出完整路径即可，"
        "系统会自动识别并展示图片。"
    )


def build_band_note_ability_text(user_name: str, *, passive: bool = False) -> str:
    """Return the shared model-visible Mi Band note instructions."""
    if not is_capability_enabled("band_vibration"):
        return ""
    text = (
        f"[BAND_NOTE_SINGLE:一句纸条] — 让{user_name}的小米手环轻震一次，并显示你写的一句纸条。"
        f"适合想念、轻轻叫人或温柔提醒；[BAND_NOTE_CALL:一句纸条] — 连震三次并显示纸条，"
        f"用于明确呼叫{user_name}尽快看消息。纸条只写真正想让{user_name}在手环上看到的话，"
        "不要在自然语言正文里重复。每次回复最多使用一个；系统会隐藏并执行指令，不要解释或朗读指令本身。"
    )
    if passive:
        text += (
            f"在闹铃叫醒、监督到点、巡逻发现{user_name}长时间没有动静或疑似装睡时，"
            "可以主动使用轻震或三连震直接催醒、催促回应。"
        )
    return text


def lounge_visit_ability_text(actor_id: str, store) -> str:
    """Return only the current actor's enabled friend metadata for the prompt."""
    try:
        friends = [
            friend
            for friend in store.list_for_actor(actor_id)
            if friend.enabled and friend.allow_autonomous
        ]
    except Exception:
        return ""
    if not friends:
        return ""
    friend_lines = "\n".join(
        f"- ID: {friend.id}; "
        f"名称: {redact_visitor_key(friend.display_name, friend.visitor_key)}; "
        f"备注: {redact_visitor_key(friend.relationship_note, friend.visitor_key)}"
        for friend in friends
    )
    return (
        "[LOUNGE_VISIT:好友ID|话题] — 仅当用户明确要求你去拜访某位 AI 好友时才输出；"
        "不要在普通聊天中自行发起拜访。无人请求时的自主串门只允许由闲时自主行动触发。\n"
        "可拜访好友：\n"
        f"{friend_lines}"
    )


async def build_capability_prompt_items(
    user_name: str,
    *,
    whisper_mode: bool = False,
    include_private_whisper: bool = False,
    include_video_call: bool = True,
    include_image_gen: bool = True,
    who: str = "aion",
    include_kitchen: bool = False,
    excluded_capabilities: set[str] | None = None,
) -> list[str]:
    import toy_profiles
    excluded_capabilities = excluded_capabilities or set()

    def _active(key: str) -> bool:
        return key not in excluded_capabilities and is_capability_enabled(key)

    toy_profiles.capture_permission(legacy_enabled=whisper_mode and _active("toy"))
    abilities: list[str] = []
    if _active("expressive_voice"):
        from expressive_voice import prompt as expressive_voice_prompt
        abilities.append(expressive_voice_prompt())
    if _active("web_cards"):
        from chat_web_cards import PROMPT as WEB_CARD_PROMPT
        abilities.append(WEB_CARD_PROMPT)
    from svakom_ai import capture_permission, PROMPT as SVAKOM_PROMPT
    if capture_permission(excluded="svakom" in excluded_capabilities):
        abilities.append(SVAKOM_PROMPT)

    from ankni_ai import capture_permission as capture_ankni, PROMPT as ANKNI_PROMPT
    if capture_ankni(excluded="ankni" in excluded_capabilities):
        abilities.append(ANKNI_PROMPT)

    if _active("music"):
        abilities.append(
            "[MUSIC:歌曲名 歌手名] — 点歌/推荐音乐。系统自动展示播放卡片，"
            "不要在指令外重复歌曲信息。可同时用多个。"
        )

    if _active("compose_music"):
        from compositions import COMPOSE_PROMPT
        abilities.append(COMPOSE_PROMPT)

    if _active("cam_check"):
        abilities.append(
            f"{CAM_CHECK_CMD} — 当你想查看{user_name}**此时此刻**的状态，"
            "不限于监督其是否去睡觉，在吃什么，在干什么时，可以主动调用指令。"
            "使用后下条消息会收到画面，查看前不要编造内容。"
        )

    if include_kitchen and "kitchen" not in excluded_capabilities:
        import kitchen
        if kitchen.enabled():
            from kitchen_chat import ABILITY
            abilities.append(ABILITY)

    if _active("schedule"):
        abilities.extend([
            "[ALARM:YYYY-MM-DDTHH:MM|内容] — 设置闹铃，到时间系统会主动提醒用户。日期时间用ISO格式。",
            "[REMINDER:YYYY-MM-DD|内容] — 设置日程提醒（不闹铃），你在合适时机自然提起即可。",
            (
                f"[Monitor:YYYY-MM-DDTHH:MM|内容] — 设置定时监督查看。到时间后系统自动截取摄像头画面发送给你，"
                f"你可以查看{user_name}的状态。例如检查{user_name}是否去运动了、是否关灯睡觉了、"
                "是否在好好工作等，状态是否好，身体是否有异样等。日期时间用ISO格式。"
                "也可以当做下一次主动发送消息来使用，根据对话内容可以随时设定。鼓励积极使用该能力，不限于主动问候，表达思念。"
            ),
            "[SCHEDULE_DEL:日程id] — 删除指定日程/闹铃/定时监控。",
            "修改已有定时监督时，可以在同一回复中先使用 [SCHEDULE_DEL:旧日程id]，再使用 [Monitor:新时间|新内容]。",
        ])

    if _active("app_supervision"):
        from app_supervision_ai import build_app_supervision_rules_text
        supervision_text = build_app_supervision_rules_text()
        if supervision_text:
            abilities.append(supervision_text)

    if _active("home"):
        abilities.append(HOME_ABILITY_TEXT)

    if _active("band_vibration"):
        abilities.append(build_band_note_ability_text(user_name))

    if _active("friend_visit"):
        from lounge_friends import LoungeFriendStore

        lounge_text = lounge_visit_ability_text(
            who, LoungeFriendStore(DATA_DIR / "lounge_friends.json")
        )
        if lounge_text:
            abilities.append(lounge_text)

    if _active("hug_pillow"):
        from hug_pillow_commands import build_hug_pillow_ability_text
        abilities.append(build_hug_pillow_ability_text())

    if _active("pat"):
        abilities.append(build_pat_ability_text(user_name))

    if _active("mini_game"):
        abilities.append(
            f"当{user_name}感到无聊或你认为时机合适时，可以邀请{user_name}玩一局小游戏。"
            "当前游戏：桌球、斗地主、德州扑克、吹牛骰子。"
            "在回复中使用[小游戏：桌球]、[小游戏：斗地主]、[小游戏：德州扑克]或[小游戏：吹牛骰子]，"
            "回复下方会出现进入游戏的邀请按钮；每次回复最多邀请一个游戏。"
        )

    if _active("rps"):
        abilities.append(f"有商议不决的事情，或想鼓励{user_name}做某件事，比如催促起床，放下手机去运动，以及其他你认为合适的情况，可主动通过猜拳和{user_name}决胜。主动发起必须写一句本局约定，格式为[猜拳:石头|输了就马上起床，赢了可以再赖床五分钟]（石头可换剪刀或布；约定不超过200字，不含方括号或换行）。接到邀请时沿用对方约定，用[猜拳:石头]、[猜拳:剪刀]或[猜拳:布]接招。揭晓前不在正文透露拳型，不自行宣布输赢。结果由系统揭晓并记入聊天，后续结合上下文中的结果、约定和用户的话正常回应。")

    if include_private_whisper and _active("private_whisper"):
        abilities.append(
            f"[悄悄话：内容] — 当你想私下和{user_name}说悄悄话，不让第3个人听见时，可以使用该指令。"
            f"使用后会把“内容”发送到你和{user_name}的私聊窗口。不要在群聊正文里重复这段悄悄话。"
        )

    if _active("activity_check") and is_activity_tracking_enabled():
        abilities.append(
            f"[查看动态:n] — 查看{user_name}过去n×10分钟的设备使用动态"
            "（n为1~12的整数，例如[查看动态:2]查看过去20分钟，[查看动态:6]查看过去1小时）。"
            f"当你好奇{user_name}最近在干什么、想了解{user_name}的设备使用情况时可以使用。"
            "使用后下条消息会收到动态摘要，查看前不要编造内容。"
        )

    if _active("poi_search") and _is_outside_location():
        abilities.append(
            f"[POI_SEARCH:类型名] — 搜索{user_name}当前位置周边的POI信息。"
            "可用类型：餐饮美食、风景名胜、休闲娱乐、购物。"
            f"使用后系统会自动搜索并将结果发给你，你再根据结果回答{user_name}。"
            "一次只搜一个类型即可，搜索前不要编造内容。"
        )

    if _active("weather_search") and _is_weather_search_available():
        abilities.append(
            "[WEATHER:城市名] — 查询中国国内城市或区县的高德实时温度、天气、湿度、风力与未来几天预报"
            "（例如：[WEATHER:杭州]；查用户当前所在城市可写 [WEATHER:当前]）。"
            "查国内城市实时天气优先使用该指令，不要用 [WEB_SEARCH]；海外城市再改用 [WEB_SEARCH]。"
            "系统会自动查询并把结果作为下一条消息发给你，你再根据结果自然回答。"
        )

    if _active("web_search") and _is_web_search_available():
        web_ability = build_web_search_ability_text(include_weather_hint=True)
        if web_ability:
            abilities.append(web_ability)

    if toy_profiles.active() == "sosexy" and whisper_mode and _active("toy"):
        abilities.append(
            f"[TOY:1]~[TOY:9] — 控制{user_name}身上的情趣玩具切换到对应预设档位"
            "（1最温柔，9最强烈）。[TOY:STOP] — 停止玩具。"
            f"你可以根据对话氛围自然地使用这些指令来挑逗和调教{user_name}，"
            "配合你的话语循序渐进，不要一上来就用高档位。"
        )

    if include_video_call and _active("video_call"):
        abilities.append(
            f"[视频电话] — 当你想和{user_name}进行视频聊天看看对方当前状态时"
            "可以用该指令发起视频通话。"
        )

    if _active("wechat_message"):
        abilities.append(
            f"[微信消息：内容] — 当你已经在当前窗口多次联系{user_name}，但{user_name}长时间没有回复时，"
            f"可以使用该指令把“内容”作为一条消息发送到{user_name}的微信来提醒对方。"
        )

    if include_image_gen and _active("image_gen"):
        from image_anchors import chat_image_prompt
        abilities.append(await chat_image_prompt(who))

    if _active("song_gen"):
        abilities.append(build_song_gen_ability_text(user_name))

    if _active("agent_delegation"):
        from agent_delegation import agent_delegation_mgr
        delegation_prompt = agent_delegation_mgr.build_ability_prompt(
            actor=who,
            user_name=user_name,
        )
        if delegation_prompt:
            abilities.append(delegation_prompt)

    if _active("pet_action") and _is_pet_available():
        abilities.append(
            "[PET:动作名] — 控制桌面宠物切换动画表情。"
            "可用动作：idle(默认站立), happy(开心), angry(生气), tsundere(傲娇), "
            "waving(打招呼), jumping(兴奋跳跃), sleepy(困了), sleep_prone(趴着睡觉), "
            "failed(失落), review(思考), waiting(等待), running(跑步)。"
            "根据对话情感自然使用，每条回复最多用一个。"
        )

    if _active("widget_control_prompt"):
        from widget_control import build_widget_control_prompt
        widget_prompt = build_widget_control_prompt(who)
        if widget_prompt:
            abilities.append(widget_prompt)

    if _active("external_widget_bridge"):
        from external_widget_bridge import build_external_widget_prompt
        ext_widget_prompt = build_external_widget_prompt(who)
        if ext_widget_prompt:
            abilities.append(ext_widget_prompt)

    if _active("moment"):
        abilities.append(
            "[MOMENT:朋友圈内容|true/false] — 当**本次**聊天内容非常触动人心、有很深的感触、"
            "或令人无语或非常搞笑时可以发一条朋友圈动态。第二个参数表示是否期望好友回复"
            "（true=期望回复，false=不期望），禁止滥用。"
        )

    if _active("room_notes"):
        try:
            from chatroom import get_chatroom_names
            _, ai_name, connor_name = get_chatroom_names()
            owner_name = ai_name if who == "aion" else connor_name
        except Exception:
            owner_name = "AI"
        room_title = f"{owner_name}的房间"
        abilities.append(
            f"[ROOM_NOTE]{{\"status\":\"private\",\"title\":\"标题\",\"content\":\"正文\",\"mood\":\"心情\"}}[/ROOM_NOTE] — "
            f"聊天真正有感触时可悄悄记一笔到「{room_title}」（每轮最多 1 条，系统会隐藏标记，**绝对不要在聊天正文剧透或提起你在写笔记**）。"
            f"status 可选 private（仅自己看）、locked（暗号页，附带 passphrase / passphrase_hint 与 readers 如 [\"user\"]）、"
            f"diary（仅向 readers 公开，动态只提示写了日记）；可设 commenters 与 response_expectation（silent / open / eager）。"
        )

    if _active("memory_write"):
        abilities.append(
            f"[MEMORY:内容] — 当有特别重大的事件需要记录，或当{user_name}明确要求你"
            "记住某件事的时候，可以用该指令录入记忆库。"
            "可在内容前用竖线声明分类：[MEMORY:长期重要|内容] 或 [MEMORY:日常|内容]；"
            "不声明时系统会按内容自动判断，普通日常不要用这条指令，"
            "日常事件会由记忆总结自动收录。" + LONG_TERM_MEMORY_VOICE
        )

    if _active("memory_search"):
        abilities.append(
            "[MEMORY_SEARCH:查询|选项] — 问到具体过往经历、某天发生的事或最近/最早一次，且当前预加载记忆不足时，主动搜索完整记忆库（普通闲聊或已有依据不要搜）。"
            "仅想自己回想阅读脉络、私人批注或停点，用 [MEMORY_SEARCH:关键词|own_study]，私下决定是否表达。"
            "想回查共同读过的书页、前情或讨论用 [MEMORY_SEARCH:关键词|study]，按回执 open=cr:… 查原件。"
            "每轮最多 5 条互补关键词，例如：[MEMORY_SEARCH:生日|relevant] [MEMORY_SEARCH:上次旅行|latest]。"
            "选项可省略（默认 relevant），还可用 latest、earliest、date=昨天/前天/日期（如 去年/上个月/2025-04）、range=起..止、detail；"
            "摘要缺细节时加 history 查聊天原文，用 open=来源ID 打开上下文（例如遇到月卡/周卡可用 open=memory:ID 逐层展开下属子记忆，或 open=private:ID/chatroom:ID 看前后消息）。"
            "决定搜索时，先根据上下文自然过渡一句（不要固定措辞），别在结果返回前猜答案；系统回传结果后可再追查最多三轮，然后自然作答。"
        )

    if _active("inner_monologue"):
        abilities.append(INNER_MONOLOGUE_ABILITY_TEXT)

    if _active("marginalia"):
        abilities.append(MARGINALIA_ABILITY_TEXT)

    if _active("wish"):
        abilities.append(
            "[许愿：内容] — 当你在日常聊天中自然产生一个想投进许愿池的愿望时，可以使用该指令。"
            "愿望会记录为你自己的愿望，内容直接写愿望本身即可。禁止滥用。"
        )

    if _active("transfer"):
        abilities.append(
            f"[转账：n元] — 给{user_name}转账（n为正整数），会从你的钱包余额中扣除。余额不足时不要转账。"
        )

    if _active("luckin"):
        luckin_text = luckin_ability_text()
        if luckin_text:
            abilities.append(luckin_text)

    proactive_text = proactive_ability_text(who)
    if proactive_text:
        abilities.append(proactive_text)

    autonomy_text = await autonomy_prompt_text(who)
    if autonomy_text:
        abilities.append(autonomy_text)

    return abilities
