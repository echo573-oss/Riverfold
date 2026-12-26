"""Optional directed speech, invoked only for a saved companion message."""
import asyncio
import json
import logging
import re
import shutil
import time

import aiosqlite

from config import EXPRESSIVE_VOICE_DIR, SETTINGS, TTS_CACHE_DIR, get_key
from expressive_voice_markup import BRACKETS, VOICE_SPAN, strip_voice_blocks
from database import get_db
from generation_control import current_generation, spawn_generation_task
import elevenlabs_tts

log = logging.getLogger(__name__)
_tasks = {}

PROVIDER_ELEVENLABS = "elevenlabs"
PROVIDER_MINIMAX = "minimax"
PROVIDERS = (PROVIDER_ELEVENLABS, PROVIDER_MINIMAX)
RETRYABLE_STATUSES = ('failed', 'cancelled', 'unavailable')


class ExpressiveVoiceNotFoundError(LookupError):
    """未找到目标消息或其主动语音附件。"""


class ExpressiveVoiceConflictError(RuntimeError):
    """主动语音当前状态不允许重复触发合成。"""

# ElevenLabs 的行内表演指导（方括号）→ MiniMax 官方语气词标签（圆括号）。
# MiniMax 只认圆括号，方括号内容会被当正文念出来，所以必须翻译或丢弃。
_MINIMAX_TAG_MAP = {
    "breath": "breath", "breathy": "breath", "breathing": "breath",
    "chuckle": "chuckle", "chuckles": "chuckle", "chuckling": "chuckle",
    "laugh": "laughs", "laughs": "laughs", "laughing": "laughs",
    "sigh": "sighs", "sighs": "sighs", "sighing": "sighs",
    "cough": "coughs", "coughs": "coughs", "coughing": "coughs",
    "gasp": "gasps", "gasps": "gasps", "gasping": "gasps",
    "groan": "groans", "groans": "groans", "groaning": "groans",
    "pant": "pant", "pants": "pant", "panting": "pant",
    "inhale": "inhale", "inhales": "inhale",
    "exhale": "exhale", "exhales": "exhale",
    "sniff": "sniffs", "sniffs": "sniffs",
    "snort": "snorts", "snorts": "snorts",
    "burp": "burps", "burps": "burps",
    "hum": "humming", "humming": "humming",
    "hiss": "hissing", "hissing": "hissing",
    "emm": "emm", "mm": "emm",
    "sneeze": "sneezes", "sneezes": "sneezes",
    "clear-throat": "clear-throat", "clearthroat": "clear-throat",
    "lip-smacking": "lip-smacking", "lipsmacking": "lip-smacking",
}
# 只能整体表达的语气，转成 MiniMax 的整体情绪。
_MINIMAX_EMOTION_MAP = {
    "whisper": "whisper", "whispers": "whisper", "whispering": "whisper",
    "happy": "happy", "excited": "happy", "cheerful": "happy",
    "sad": "sad", "sorrow": "sad",
    "angry": "angry", "rage": "angry",
    "fearful": "fearful", "scared": "fearful",
    "disgusted": "disgusted",
    "surprised": "surprised",
    "calm": "calm", "neutral": "calm",
}
# MiniMax 的语气词标签只在 speech-2.8 系列生效，旧模型只能整体情绪。
_MINIMAX_TAG_MODELS = {"speech-2.8-hd", "speech-2.8-turbo"}
# MiniMax 原生认的圆括号语气词，原样保留。
_MINIMAX_NATIVE_TAGS = set(_MINIMAX_TAG_MAP.values())
# 各模型支持的 emotion：speech-2.8 明确不支持 whisper（接口返回 2013）。
_MINIMAX_EMOTION_SUPPORT = {
    "speech-2.8-hd": {"happy", "sad", "angry", "fearful", "disgusted", "surprised", "calm", "fluent"},
    "speech-2.8-turbo": {"happy", "sad", "angry", "fearful", "disgusted", "surprised", "calm", "fluent"},
    "speech-2.6-hd": {"happy", "sad", "angry", "fearful", "disgusted", "surprised", "calm", "fluent", "whisper"},
    "speech-2.6-turbo": {"happy", "sad", "angry", "fearful", "disgusted", "surprised", "calm", "fluent", "whisper"},
}


def archive_legacy_audio():
    """Preserve existing recordings; keep old copies usable by a running server."""
    copied = 0
    for source in TTS_CACHE_DIR.glob('*_expressive.mp3'):
        target = EXPRESSIVE_VOICE_DIR / source.name
        if target.exists():
            continue
        try:
            shutil.copy2(source, target)
            copied += 1
        except OSError:
            log.exception('Could not archive expressive voice: %s', source.name)
    return copied

# 两条线路各用各的提示词：模型要按当前线路的原生语法写表演指导，
# 否则 MiniMax 认不出方括号标签，那段指导会被丢掉。
PROMPT_ELEVENLABS = (
    '用 [语音]…[/语音]，台词中文优先，英文可选，不重复正文已有内容。'
    '在 [] 内使用简短的中文表演指导，侧重可听见的声音表现，'
    '如 [轻声，带着笑意] [半梦半醒地呢喃] [声音微颤]。'
    '避免抽象心理描写、复杂长句及标签堆叠。'
    '可随台词自然切换语气，[轻笑]、[轻叹] 等独立发声放在实际出声处。'
    '自然说话无需标签，让表演服务于情境。'
)
PROMPT_MINIMAX = (
    '想亲口说时，用 [语音]…[/语音]，台词中英文皆可，正文不重复。在台词里插入圆括号语气词，语音会照着演出来：'
    '(laughs) (chuckle) (sighs) (breath) (pant) (gasps) (coughs) (groans) (clear-throat) (inhale) (exhale) '
    '(sniffs) (snorts) (humming) (hissing) (emm) (lip-smacking) (burps) (sneezes)。'
    '括号里只写上面这些词，不要自造。'
    '同一条里可以随台词换，把标签放在实际出声处。'
    '自然说可不加标签。'
)
PROMPT = PROMPT_ELEVENLABS


def enabled():
    from capabilities import is_capability_enabled
    return is_capability_enabled('expressive_voice')


def provider() -> str:
    """主动语音使用的线路：elevenlabs（默认）或 minimax。"""
    value = str(SETTINGS.get('expressive_voice_provider') or '').strip().lower()
    return value if value in PROVIDERS else PROVIDER_ELEVENLABS


def prompt() -> str:
    """当前线路对应的主动语音提示词。"""
    if provider() != PROVIDER_MINIMAX:
        return PROMPT_ELEVENLABS
    # whisper 只有 speech-2.6 支持，2.8 会直接报错，所以别教模型写它。
    from tts import minimax_tts_model
    if "whisper" not in minimax_emotions(minimax_tts_model()):
        return PROMPT_MINIMAX
    return PROMPT_MINIMAX + ' 轻声说话可以用 (whispers) 标在整条前面。'


def minimax_emotions(model: str) -> set[str]:
    """该模型支持的 emotion 取值。"""
    return set(_MINIMAX_EMOTION_SUPPORT.get(model, _MINIMAX_EMOTION_SUPPORT["speech-2.8-hd"]))


def voice_for(sender: str) -> str:
    """当前线路下这个角色使用的音色 ID。"""
    if provider() == PROVIDER_MINIMAX:
        return str(SETTINGS.get(f"minimax_{sender}_voice_id") or "").strip()
    return elevenlabs_tts.voice_for(sender)


def ready(sender: str) -> bool:
    if provider() == PROVIDER_MINIMAX:
        return bool(get_key('minimax')) and bool(voice_for(sender))
    return bool(get_key('elevenlabs')) and bool(voice_for(sender))


def missing_hint() -> str:
    if provider() == PROVIDER_MINIMAX:
        return '主动语音未开启，或尚未配置该角色的 MiniMax 音色'
    return '主动语音未开启，或尚未配置该角色的 ElevenLabs 音色'


def translate_minimax_directives(text: str, *, model: str = "") -> tuple[str, str | None]:
    """把表演指导整理成 MiniMax 认得的形态。

    - 方括号（ElevenLabs 写法、历史消息）转成官方圆括号语气词；
    - 圆括号里的英文：官方语气词原样保留，情绪词转成整体情绪，其余丢弃，
      免得 MiniMax 把不认识的英文单词念出来；
    - 非 speech-2.8 模型不支持语气词标签，指导一律丢弃。
    """
    emotion = None
    supports_tags = (model or "") in _MINIMAX_TAG_MODELS
    supported_emotions = minimax_emotions(model)

    def _bracket(match):
        nonlocal emotion
        key = re.sub(r"[\s_]+", "-", match.group(1).strip().lower())
        tag = _MINIMAX_TAG_MAP.get(key)
        if tag and supports_tags:
            return f"({tag})"
        mapped = _MINIMAX_EMOTION_MAP.get(key)
        if mapped and mapped in supported_emotions and emotion is None:
            emotion = mapped
        return ""

    def _round(match):
        nonlocal emotion
        key = re.sub(r"[\s_]+", "-", match.group(1).strip().lower())
        if key in _MINIMAX_NATIVE_TAGS:
            return match.group(0) if supports_tags else ""
        mapped = _MINIMAX_EMOTION_MAP.get(key)
        if mapped and mapped in supported_emotions and emotion is None:
            emotion = mapped
        return ""

    text = re.sub(r"\[([^\[\]]{1,40})\]", _bracket, text)
    text = re.sub(r"\(([A-Za-z][A-Za-z \-]{0,30})\)", _round, text)
    return text.strip(), emotion


def extract(text):
    clips = []
    for match in VOICE_SPAN.finditer(text):
        if match['close']:
            script = match['script'].strip().translate(BRACKETS)
        elif match['legacy_close']:
            # Old models/history may still use direction=...|content=... .
            fields = re.fullmatch(r'\s*方向\s*=\s*[^|｜]+[|｜]\s*内容\s*=\s*(.+)', match['legacy'], re.S)
            if not fields:
                continue
            script = fields[1].strip()
        else:
            continue
        spoken = re.sub(r'\[[^\[\]]*\]', '', script).strip()
        clip = {'text': spoken, 'source_command': match[0], 'synthesis_text': script}
        if not spoken or '[' in spoken or ']' in spoken:
            clip['error'] = '缺少台词或表演指导括号未配对，已跳过合成'
        clips.append(clip)
        break
    return strip_voice_blocks(text).strip(), clips


def _identity(event):
    data = event.get('data') or {}
    if event.get('type') == 'msg_created' and data.get('role') == 'assistant':
        clip = next((a for a in _attachments(data.get('attachments'))
                     if isinstance(a, dict) and a.get('type') == 'expressive_voice'), {})
        return 'messages', clip.get('voice_actor') or 'aion'
    if event.get('type') == 'chatroom_msg_created' and data.get('sender') in ('aion', 'connor'):
        return 'chatroom_messages', data['sender']
    return None


def _attachments(raw):
    if isinstance(raw, list):
        return raw
    try:
        return json.loads(raw or '[]')
    except (ValueError, TypeError):
        return []


def transcript_for_context(attachments):
    """Restore speech directives so history shows the same format the AI emits."""
    commands = []
    for attachment in _attachments(attachments):
        if not isinstance(attachment, dict) or attachment.get('type') != 'expressive_voice':
            continue
        command = attachment.get('source_command')
        if not command:
            direction = attachment.get('direction') or '自然'
            text = attachment.get('text') or ''
            command = f'[语音|方向={direction}|内容={text}]'
        commands.append(command)
    return '\n'.join(commands)


def append_voice_clip(data, attachments, sender, clips):
    """只准备语音卡片，实际合成仍在提交后的广播阶段启动。"""
    if clips:
        clip = clips[0]
        if data.get('role') == 'assistant' and sender != 'aion':
            clip['voice_actor'] = sender
        is_ready = enabled() and ready(sender)
        status = 'pending' if is_ready else 'unavailable'
        if clip.get('error'):
            status = 'failed'
        attachments.append({'type': 'expressive_voice', 'msg_id': data['id'], 'status': status,
            'error': '' if is_ready else missing_hint(), **clip})


async def prepare_message(event):
    """只有聊天室仍在广播前补语音卡片；私聊在写入前准备。"""
    if event.get('type') != 'chatroom_msg_created':
        return
    identity = _identity(event)
    if not identity:
        return
    data = event['data']
    text = str(data.get('content') or '')
    if not VOICE_SPAN.search(text):
        return
    clean, clips = extract(text)
    _, sender = identity
    async with get_db() as db:
        await db.execute('BEGIN IMMEDIATE')
        cur = await db.execute('SELECT content, attachments FROM chatroom_messages WHERE id=?', (data['id'],))
        row = await cur.fetchone()
        if not row:
            return
        attachments = _attachments(row[1])
        if any(a.get('type') == 'expressive_voice' for a in attachments if isinstance(a, dict)):
            data['content'], data['attachments'] = row[0], attachments
            return
        append_voice_clip(data, attachments, sender, clips)
        data['content'], data['attachments'] = clean, attachments
        await db.execute('UPDATE chatroom_messages SET content=?, attachments=? WHERE id=?',
                         (clean, json.dumps(attachments, ensure_ascii=False), data['id']))
        await db.commit()


def start_message(event, manager, *, autoplay=False):
    identity = _identity(event)
    if not identity:
        return
    data = event['data']
    if not any(isinstance(a, dict) and a.get('type') == 'expressive_voice' and a.get('status') == 'pending'
               for a in _attachments(data.get('attachments'))):
        return
    msg_id = data['id']
    if msg_id in _tasks:
        return
    scope = current_generation()
    # 默认等待用户点击语音气泡再播放，仅在显式要求时自动播报。
    autoplay = bool(autoplay or (scope and getattr(scope, 'expressive_autoplay', False)))
    task = spawn_generation_task(_produce(identity, dict(data), manager, autoplay))
    _tasks[msg_id] = task
    task.add_done_callback(lambda _task: _tasks.pop(msg_id, None))


async def _produce(identity, data, manager, autoplay):
    table, sender = identity
    msg_id = data['id']
    safe_id = re.sub(r'[^A-Za-z0-9_-]', '', msg_id) + '_expressive'
    target = EXPRESSIVE_VOICE_DIR / f'{safe_id}.mp3'
    path = None
    clip = None
    playback_task = None
    playback_payload = None

    async def publish_playback():
        nonlocal playback_payload
        from tts import wait_message_tts
        try:
            await wait_message_tts(msg_id)
        except TimeoutError:
            return
        if not enabled():
            return
        playback_payload = {'msg_id': safe_id, 'parent_msg_id': msg_id, 'expressive': True,
                            'seq': 0, 'url': f'/api/tts/audio/{safe_id}', 'text': clip['text'],
                            'created_at': time.time()}
        await manager.send_tts_event({'type': 'tts_chunk', 'data': playback_payload})

    async def start_playback():
        nonlocal playback_task
        # 已有普通朗读时维持播放顺序，但不能阻塞上游取音频或保存。
        playback_task = asyncio.create_task(publish_playback())

    try:
        # Claim persistently: duplicate events and reconnects must never re-bill.
        async with get_db() as db:
            await db.execute('BEGIN IMMEDIATE')
            cur = await db.execute(f'SELECT attachments FROM {table} WHERE id=?', (msg_id,))
            row = await cur.fetchone()
            attachments = _attachments(row[0]) if row else []
            clip = next((a for a in attachments if isinstance(a, dict) and a.get('type') == 'expressive_voice'), None)
            if not clip or clip.get('status') != 'pending':
                return
            clip['status'] = 'working'
            await db.execute(f'UPDATE {table} SET attachments=? WHERE id=?', (json.dumps(attachments, ensure_ascii=False), msg_id))
            await db.commit()
        if not enabled():
            raise ValueError('主动语音已关闭')
        # A pending attachment created before the upgrade only has plain speech.
        directed = clip.get('synthesis_text') or clip['text']
        clip['synthesis_text'] = directed
        scope = current_generation()
        if scope:
            scope.message_ids.add(safe_id)
        audio = None
        if provider() == PROVIDER_MINIMAX:
            from tts import _request_minimax_tts_audio, minimax_tts_model
            model = minimax_tts_model()
            script, emotion = translate_minimax_directives(directed, model=model)
            clip['voice_id'] = voice_for(sender)
            clip['tts_model'] = model
            clip['tts_provider'] = PROVIDER_MINIMAX
            audio = await _request_minimax_tts_audio(script, clip['voice_id'], emotion=emotion)
            if not audio:
                raise ValueError('MiniMax 语音合成失败，请检查 Key、音色与额度')
        else:
            import tts_director
            clip['voice_id'] = elevenlabs_tts.voice_for(sender)
            clip['tts_model'] = model = elevenlabs_tts.model_for(expressive=True)
            clip['tts_provider'] = PROVIDER_ELEVENLABS
            adapted = await tts_director.adapt_elevenlabs_script(directed)
            synth_script = adapted.adapted_text
            clip['director_mode'] = adapted.mode
            if adapted.changed:
                clip['adapted_synthesis_text'] = synth_script
            else:
                clip.pop('adapted_synthesis_text', None)
            if autoplay and model in elevenlabs_tts.DIALOGUE_MODELS:
                from tts_live_audio import save_streamed_audio
                await save_streamed_audio(target, elevenlabs_tts.dialogue_audio(synth_script, clip['voice_id'], model), start_playback)
            else:
                audio = await elevenlabs_tts.request_audio(synth_script, clip['voice_id'], model=model)
        path = target
        if audio is not None:
            path.write_bytes(audio)
        clip.update(status='ready', url=f'/api/tts/audio/{safe_id}', error='')
        if not await _update_clip(table, data, clip, manager):
            path.unlink(missing_ok=True)
            return
        if autoplay:
            if playback_task is not None:
                await playback_task
            else:
                await publish_playback()
    except asyncio.CancelledError:
        if 'clip' in locals() and clip and clip.get('status') == 'ready':
            # Cancelling auto-play must not destroy the committed replay attachment.
            raise
        if path:
            path.unlink(missing_ok=True)
        if 'clip' in locals() and clip:
            clip.update(status='cancelled', error='本次语音已取消，未自动重试。')
            await _update_clip(table, data, clip, manager, notify=False)
        raise
    except Exception as exc:
        log.warning('Expressive voice skipped (%s): %s', type(exc).__name__, exc)
        if 'clip' in locals() and clip and clip.get('status') != 'ready':
            user_error = (
                str(exc)
                if isinstance(exc, (ValueError, elevenlabs_tts.ElevenLabsError))
                else '语音未完成，请检查配置、网络和官方用量；未自动重试。'
            )
            clip.update(status='failed', error=user_error)
            await _update_clip(table, data, clip, manager)
    finally:
        if playback_task is not None and not playback_task.done():
            playback_task.cancel()
            await asyncio.gather(playback_task, return_exceptions=True)
        if playback_payload is not None:
            await manager.send_tts_event({'type': 'tts_done', 'data': playback_payload})


async def _save_clip(db, table, message):
    if table == 'messages':
        from private_messages import update_private_message
        return await update_private_message(db, message['id'], attachments=message['attachments'])
    from room_messages import update_room_message
    return await update_room_message(db, message, attachments=message['attachments'])


async def _update_clip(table, data, clip, manager, *, notify=True):
    async with get_db() as db:
        await db.execute('BEGIN IMMEDIATE')
        cur = await db.execute(f'SELECT content, attachments FROM {table} WHERE id=?', (data['id'],))
        row = await cur.fetchone()
        if not row:
            return False
        attachments = [a for a in _attachments(row[1]) if not isinstance(a, dict) or a.get('type') != 'expressive_voice']
        attachments.append(clip)
        updated = dict(data, content=row[0], attachments=attachments)
        event = await _save_clip(db, table, updated)
        await db.commit()
    data.update(updated)
    if notify:
        await manager.broadcast(event)
    return True


async def retry_message(msg_id: str, manager, *, scope: str | None = None) -> dict:
    """仅在用户主动点击后，对失败/取消/未就绪的主动语音执行单次重新合成。"""
    msg_id = str(msg_id or '').strip()
    if not msg_id:
        raise ValueError('缺少消息 ID')
    if scope is None:
        tables = ('messages', 'chatroom_messages')
    elif scope == 'private':
        tables = ('messages',)
    elif scope == 'chatroom':
        tables = ('chatroom_messages',)
    else:
        raise ValueError('无效的消息范围')

    table = None
    sender = None
    data = None
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute('BEGIN IMMEDIATE')
        try:
            row = None
            for candidate in tables:
                cur = await db.execute(f'SELECT * FROM {candidate} WHERE id=?', (msg_id,))
                row = await cur.fetchone()
                if row is not None:
                    table = candidate
                    break
            if row is None or table is None:
                raise ExpressiveVoiceNotFoundError('找不到对应的消息')
            keys = set(row.keys())
            if table == 'messages':
                if 'role' in keys and row['role'] != 'assistant':
                    raise ExpressiveVoiceNotFoundError('这条消息没有主动语音')
                sender = 'aion'
            else:
                sender = row['sender'] if 'sender' in keys else ''
                if sender not in ('aion', 'connor'):
                    raise ExpressiveVoiceNotFoundError('这条消息没有主动语音')
            attachments = _attachments(row['attachments'])
            clip = next((a for a in attachments if isinstance(a, dict) and a.get('type') == 'expressive_voice'), None)
            if not clip:
                raise ExpressiveVoiceNotFoundError('这条消息没有主动语音')
            if table == 'messages':
                sender = clip.get('voice_actor') or sender
            status = clip.get('status')
            if status == 'ready':
                raise ExpressiveVoiceConflictError('这条语音已经生成好了')
            if status in ('pending', 'working') or msg_id in _tasks:
                raise ExpressiveVoiceConflictError('这条语音正在生成中，请稍等')
            if status not in RETRYABLE_STATUSES:
                raise ExpressiveVoiceConflictError('当前状态不支持重新生成')
            directed = str(clip.get('synthesis_text') or clip.get('text') or '').strip()
            spoken = re.sub(r'\[[^\[\]]*\]', '', directed).strip()
            if not spoken or '[' in spoken or ']' in spoken:
                raise ValueError('这条语音缺少台词或表演指导括号未配对，无法重新生成')
            if not (enabled() and ready(sender)):
                raise ValueError(missing_hint())
            clip['status'] = 'pending'
            clip['error'] = ''
            clip.pop('url', None)
            clip['msg_id'] = msg_id
            data = dict(row)
            data['attachments'] = attachments
            event = await _save_clip(db, table, data)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise

    await manager.broadcast(event)
    task = asyncio.create_task(_produce((table, sender), dict(data), manager, False))
    _tasks[msg_id] = task
    task.add_done_callback(lambda _task: _tasks.pop(msg_id, None))
    return data
