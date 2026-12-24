"""
WebSocket 连接管理器
"""

from generation_control import current_generation, generation_event

import asyncio, json, logging, time
from weakref import WeakKeyDictionary, WeakSet
from fastapi import WebSocket
from config import private_ai_name

log = logging.getLogger("ws")
WS_SEND_TIMEOUT_SECONDS = 5.0
WS_CLOSE_TIMEOUT_SECONDS = 2.0


def _offer_wechat_mode_event(event: dict) -> bool:
    """Best-effort handoff to the optional WeChat mirror side channel."""
    try:
        from wechat_mode_dispatcher import (
            extract_wechat_event_route,
            wechat_mode_dispatcher,
        )

        if extract_wechat_event_route(event) is None:
            return False
        return wechat_mode_dispatcher.offer(event)
    except Exception as exc:
        log.warning("WeChat mode event offer failed: %s", type(exc).__name__)
        return False


def _current_chatroom_ai_name(sender: str) -> str:
    """Resolve the web-configured display name for a chatroom AI actor."""
    clean_sender = (sender or "").strip().lower()
    fallback = "第二AI" if clean_sender == "connor" else "AI"
    try:
        # Lazy import avoids a circular import because chatroom imports ws.manager.
        from chatroom import get_chatroom_names

        _user_name, ai_name, connor_name = get_chatroom_names()
        raw_name = connor_name if clean_sender == "connor" else ai_name
    except Exception:
        raw_name = private_ai_name() if clean_sender == "aion" else ""
    return str(raw_name or "").strip() or fallback


def _with_notification_sender(event: dict) -> dict:
    """Attach configured AI display names to live message notifications."""
    event_type = event.get("type")
    if event_type not in ("msg_created", "chatroom_msg_created") or not isinstance(event.get("data"), dict):
        return dict(event)

    data = dict(event["data"])
    enriched = dict(event)
    enriched["data"] = data
    if event_type == "msg_created":
        if data.get("role") == "assistant":
            sender_name = data.get("sender_name") if event.get("sync_seq") else None
            sender_name = sender_name or private_ai_name()
            data.setdefault("sender", sender_name)
            data["sender_name"] = sender_name
        return enriched

    # Keep chatroom `sender` as the canonical role ID ("aion"/"connor"/居民 ID) for web and floating UI.
    sender = str(data.get("sender") or "").strip().lower()
    if sender in ("aion", "connor") and not str(data.get("sender_name") or "").strip():
        data["sender_name"] = _current_chatroom_ai_name(sender)
    elif _resident_sender(sender) and not str(data.get("sender_name") or "").strip():
        # 新居民的提醒显示登记的名字，不把稳定 ID 露给用户。
        import residents
        data["sender_name"] = residents.display_name(sender)
    return enriched


def _resident_sender(sender: str) -> bool:
    """聊天室里原两人之外的登记居民（停用的也按原名显示）；主人与系统不在居民目录里。"""
    import residents
    if not sender or sender in residents.LEGACY_IDS:
        return False
    try:
        residents.DIRECTORY.history(sender)
    except residents.IdentityError:
        return False
    return True


async def _with_notification_room_type(event: dict) -> dict:
    if event.get("type") != "chatroom_msg_created":
        return event
    data = event.get("data")
    if not isinstance(data, dict) or not data.get("room_id") or (
            data.get("sender") not in ("aion", "connor") and not _resident_sender(str(data.get("sender") or ""))):
        return event
    try:
        from database import get_db

        async with get_db() as db:
            row = await (await db.execute("SELECT type FROM chatroom_rooms WHERE id=?", (data["room_id"],))).fetchone()
        if row is not None:
            return {**event, "data": {**data, "room_type": row[0]}}
    except Exception as exc:
        log.warning("消息提醒未能识别窗口类型：%s", type(exc).__name__)
    return event


_with_private_notification_sender = _with_notification_sender


class ConnectionManager:
    def __init__(self):
        self.active: list[WebSocket] = []
        self.tts_clients: dict[WebSocket, dict] = {}  # {ws: {"enabled": bool, "voice": str, "can_play": bool, "active_at": float}}
        self._tts_message_clients: dict[str, WebSocket] = {}
        # Keep both speakers on one queue for the lifetime of their reply turn.
        self._tts_generation_clients = WeakKeyDictionary()
        self._tts_fallback: dict = {}  # {"enabled": bool, "voice": str} — 来自 HTTP 请求的备用 TTS 状态
        self.client_ids: dict[WebSocket, str] = {}     # {ws: client_id} — 客户端唯一标识
        self._last_sender_client_id: str | None = None  # 最后发消息的客户端 ID
        self.pet_clients: dict[WebSocket, bool] = {}    # {ws: enabled} — 在线桌宠客户端
        # ── 各侧用户最后活跃窗口追踪 ──
        # "private" = Aion 私聊, "chatroom:<room_id>" = 群聊/Connor 私聊
        self._aion_last_active: str = "private"        # Aion 侧：用户最后在 Aion 私聊 or 群聊
        self._connor_last_active: str | None = None    # Connor 侧：用户最后在 Connor 私聊 or 群聊的 room_id
        self._send_timeout: float = WS_SEND_TIMEOUT_SECONDS
        self._close_timeout: float = WS_CLOSE_TIMEOUT_SECONDS
        self._closing: set[WebSocket] = set()
        self._close_tasks: set[asyncio.Task] = set()
        self._evict_events: dict[WebSocket, asyncio.Event] = {}
        self._evicted_once: WeakSet = WeakSet()
        self._evicted_fallback_ids: set[int] = set()

    def is_connected(self, ws: WebSocket) -> bool:
        return ws in self.active

    def get_eviction_event(self, ws: WebSocket) -> asyncio.Event:
        ev = self._evict_events.get(ws)
        if ev is None:
            ev = asyncio.Event()
            ev.set()
        return ev

    async def receive_text(self, ws: WebSocket) -> str | None:
        """等待下一帧文本，若连接在发送/广播路径被逐出则立即中断等待并退出。"""
        if not self.is_connected(ws):
            return None
        evict_event = self._evict_events.get(ws)
        if evict_event is None or evict_event.is_set():
            return None
        recv_task = asyncio.create_task(ws.receive_text())
        evict_task = asyncio.create_task(evict_event.wait())
        try:
            done, _pending = await asyncio.wait(
                (recv_task, evict_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if evict_task in done or not self.is_connected(ws) or evict_event.is_set():
                if not recv_task.done():
                    recv_task.cancel()
                    cancel_wait = min(0.2, float(getattr(self, "_close_timeout", WS_CLOSE_TIMEOUT_SECONDS) or 0.2))
                    await asyncio.wait({recv_task}, timeout=max(0.01, cancel_wait))
                if recv_task.done():
                    try:
                        recv_task.exception()
                    except BaseException:
                        pass
                else:
                    def _consume_exc(t: asyncio.Task) -> None:
                        if t.done() and not t.cancelled():
                            try:
                                t.exception()
                            except BaseException:
                                pass
                    recv_task.add_done_callback(_consume_exc)
                return None
            return recv_task.result()
        finally:
            for child in (evict_task, recv_task):
                if not child.done():
                    child.cancel()
                    try:
                        await asyncio.wait({child}, timeout=0.05)
                    except Exception:
                        pass

    async def _send_with_timeout(self, ws: WebSocket, text: str) -> None:
        await asyncio.wait_for(ws.send_text(text), timeout=self._send_timeout)

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.active.append(ws)
        self._evict_events[ws] = asyncio.Event()
        log.info("WS connected, total=%d", len(self.active))

    def disconnect(self, ws: WebSocket):
        removed = False
        if ws in self.active:
            self.active.remove(ws)
            removed = True
        ev = self._evict_events.pop(ws, None)
        if ev is not None:
            ev.set()
            removed = True
        if self.tts_clients.pop(ws, None) is not None:
            removed = True
        for msg_id, owner in list(self._tts_message_clients.items()):
            if owner is ws:
                self._tts_message_clients.pop(msg_id, None)
                removed = True
        for generation, owner in list(self._tts_generation_clients.items()):
            if owner is ws:
                del self._tts_generation_clients[generation]
                removed = True
        if self.client_ids.pop(ws, None) is not None:
            removed = True
        if self.pet_clients.pop(ws, None) is not None:
            removed = True
        if removed:
            log.info("WS disconnected, total=%d", len(self.active))

    def _mark_evicted_once(self, ws: WebSocket) -> bool:
        try:
            if ws in self._evicted_once:
                return False
            self._evicted_once.add(ws)
            return True
        except TypeError:
            oid = id(ws)
            if oid in self._evicted_fallback_ids:
                return False
            self._evicted_fallback_ids.add(oid)
            return True

    async def _close_evicted(self, ws: WebSocket, *, code: int = 1011, reason: str = "send timeout") -> None:
        try:
            close_fn = getattr(ws, "close", None)
            if close_fn is None:
                return
            try:
                coro = close_fn(code=code, reason=reason)
            except TypeError:
                coro = close_fn()
            if asyncio.iscoroutine(coro) or asyncio.isfuture(coro):
                await asyncio.wait_for(coro, timeout=self._close_timeout)
        except Exception:
            pass
        finally:
            self._closing.discard(ws)

    def evict(self, ws: WebSocket, *, code: int = 1011, reason: str = "send timeout") -> asyncio.Task | None:
        """幂等注销并异步关闭底层连接，避免假在线且不拖慢其他健康客户端。"""
        self.disconnect(ws)
        if ws in self._closing or not self._mark_evicted_once(ws):
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        self._closing.add(ws)
        task = loop.create_task(self._close_evicted(ws, code=code, reason=reason))
        self._close_tasks.add(task)
        task.add_done_callback(self._close_tasks.discard)
        return task

    def register_client_id(self, ws: WebSocket, client_id: str):
        self.client_ids[ws] = client_id

    def set_last_sender(self, client_id: str):
        self._last_sender_client_id = client_id

    def set_aion_last_active(self, target: str):
        """设置 Aion 侧用户最后活跃窗口。target: 'private' 或 'chatroom:<room_id>'"""
        self._aion_last_active = target

    def set_connor_last_active(self, room_id: str):
        """设置 Connor 侧用户最后活跃窗口（群聊或 Connor 私聊的 room_id）"""
        self._connor_last_active = room_id

    def get_aion_last_active(self) -> str:
        return self._aion_last_active

    def get_connor_last_active(self) -> str | None:
        return self._connor_last_active

    def set_pet_state(self, ws: WebSocket, enabled: bool):
        if enabled:
            self.pet_clients[ws] = True
        else:
            self.pet_clients.pop(ws, None)

    def has_active_pet(self) -> bool:
        return any(self.pet_clients.values())

    async def send_to_client(self, client_id: str, data: dict) -> bool:
        """定向推送消息到指定 client_id 的客户端"""
        data = generation_event(data)
        targets = [ws for ws, cid in list(self.client_ids.items()) if cid == client_id]
        if not targets:
            return False
        msg = json.dumps(data, ensure_ascii=False)

        async def _deliver(ws: WebSocket) -> bool:
            try:
                await self._send_with_timeout(ws, msg)
                return True
            except Exception as e:
                log.warning("WS send_to_client failed: %s", e)
                self.evict(ws, reason="send_to_client failed")
                return False

        results = await asyncio.gather(*(_deliver(ws) for ws in targets))
        if any(not ok for ok in results):
            await asyncio.sleep(0)
        return any(results)

    async def send_to_last_sender(self, data: dict):
        """推送消息到最后发消息的客户端"""
        if self._last_sender_client_id:
            await self.send_to_client(self._last_sender_client_id, data)

    def set_tts_state(
        self,
        ws: WebSocket,
        enabled: bool,
        voice: str = "",
        *,
        can_play: bool = True,
        active_at: float | None = None,
    ):
        if enabled and voice:
            self.tts_clients[ws] = {
                "enabled": True,
                "voice": voice,
                "can_play": bool(can_play),
                "active_at": active_at if active_at is not None else time.time(),
            }
        else:
            # Keep playback presence for optional voice clips even with full TTS off.
            self.tts_clients[ws] = {"enabled": False, "voice": voice,
                "can_play": bool(can_play), "active_at": active_at if active_at is not None else time.time()}

    def set_tts_fallback(self, enabled: bool, voice: str = ""):
        """从 HTTP 请求更新备用 TTS 状态（当 WS tts_state 未送达时的保底）"""
        if enabled and voice:
            self._tts_fallback = {"enabled": True, "voice": voice}
        else:
            self._tts_fallback = {}

    def any_tts_enabled(self) -> bool:
        if any(c.get("enabled") and c.get("can_play", True) for c in self.tts_clients.values()):
            return True
        return bool(self._tts_fallback.get("enabled"))

    def get_tts_voice(self) -> str | None:
        for _, c in self._sorted_tts_clients():
            if c.get("enabled") and c.get("can_play", True):
                return c.get("voice")
        if self._tts_fallback.get("enabled"):
            return self._tts_fallback.get("voice")
        return None

    def _sorted_tts_clients(self) -> list[tuple[WebSocket, dict]]:
        return sorted(
            list(self.tts_clients.items()),
            key=lambda item: float(item[1].get("active_at") or 0),
            reverse=True,
        )

    def _select_tts_client(self) -> tuple[WebSocket, dict] | None:
        for ws, state in self._sorted_tts_clients():
            if ws in self.active and state.get("enabled") and state.get("can_play", True):
                return ws, state
        return None

    async def send_tts_event(self, data: dict):
        data = generation_event(data)
        event_data = data.get("data") or {}
        expressive = bool(event_data.get("expressive"))
        msg_id = event_data.get("msg_id", "")
        owner = self._tts_message_clients.get(msg_id)
        generation = current_generation()
        if owner is None and generation is not None:
            owner = self._tts_generation_clients.get(generation)
        candidates = self._sorted_tts_clients()
        # Keep every segment and its completion marker on one playback queue.
        # tts_done means synthesis finished, not playback. A focus change between
        # the two speakers must not move the second reply to another phone player.
        candidates.sort(key=lambda item: item[0] is not owner)
        for ws, state in candidates:
            if ws not in self.active or (not expressive and not state.get("enabled")) or not state.get("can_play", True):
                continue
            payload = json.loads(json.dumps(data, ensure_ascii=False))
            if isinstance(payload.get("data"), dict):
                payload["data"]["target_client_id"] = self.client_ids.get(ws, "")
            try:
                await self._send_with_timeout(ws, json.dumps(payload, ensure_ascii=False))
                if generation is not None:
                    self._tts_generation_clients[generation] = ws
                if msg_id and data.get("type") == "tts_chunk":
                    self._tts_message_clients[msg_id] = ws
                    # Cancelled generations may never send tts_done.
                    while len(self._tts_message_clients) > 256:
                        self._tts_message_clients.pop(next(iter(self._tts_message_clients)))
                elif data.get("type") == "tts_done":
                    self._tts_message_clients.pop(msg_id, None)
                return payload
            except Exception as e:
                log.warning("WS send_tts_event failed: %s", e)
                self.evict(ws, reason="send_tts_event failed")
                await asyncio.sleep(0)
        if data.get("type") == "tts_done":
            self._tts_message_clients.pop(msg_id, None)
        log.debug("TTS event dropped because no playable client is active: %s", data.get("type"))

    async def broadcast(self, data: dict, exclude: WebSocket = None, *, expressive_autoplay: bool = False, next_chat: int | None = None):
        if data.get("type") == "debug" and not data["data"].get("provider"):
            try:
                from system_logs import enrich_debug
                data = {**data, "data": enrich_debug(data["data"])}
            except Exception:
                log.exception("Unable to enrich AI system log")
        from sync_events import require_message_cursor
        require_message_cursor(data)
        # Diagnostics must also arrive after a generation has been stopped.
        if data.get("type") != "system_log":
            data = generation_event(data)
        from expressive_voice import prepare_message, start_message
        await prepare_message(data)
        proactive_changed = False
        autonomy_changed = False
        try:
            from proactive_companionship import process_visible_message_event
            data, proactive_changed = await process_visible_message_event(data, next_chat=next_chat)
        except Exception as exc:
            log.warning("proactive companionship event hook failed: %s", type(exc).__name__)
        try:
            from autonomy_state import process_persona_message_event
            data, autonomy_changed = await process_persona_message_event(data)
        except Exception as exc:
            log.warning("autonomy state event hook failed: %s", type(exc).__name__)
        payload = await _with_notification_room_type(_with_notification_sender(data))
        if "sync_seq" not in payload:
            try:
                from sync_events import attach_sync_seq, is_sync_event_type, persist_sync_event
                if is_sync_event_type(str(payload.get("type") or "")):
                    payload = attach_sync_seq(payload, await persist_sync_event(payload))
            except Exception as e:
                # Live delivery remains available while startup migrations or a
                # transient SQLite lock are being resolved.
                log.warning("sync event persistence failed: %s", type(e).__name__)
        # 群聊匿名讨论未揭晓时，发给客户端（网页、悬浮窗、安卓提醒、镜像）的消息帧一律用匿名投影；补读日志仍存真实署名。
        try:
            from group_anonymous import mask_outbound_event
            payload = mask_outbound_event(payload)
        except Exception as exc:
            log.warning("anonymous room masking failed: %s", type(exc).__name__)
            if str(payload.get("type") or "").startswith("chatroom_msg_"):
                # 掩码失败时宁可不发这一帧（前台刷新会经已掩码的列表接口补齐），也不把真实身份发出去。
                return
        try:
            _offer_wechat_mode_event(payload)
        except Exception as exc:
            # The WeChat mirror is strictly a side channel: even a broken hook
            # must never interrupt the original WebSocket delivery path.
            log.warning("WeChat mode event hook failed: %s", type(exc).__name__)
        msg = json.dumps(payload, ensure_ascii=False)
        msg_type = payload.get("type", "unknown")
        targets = [ws for ws in self.active.copy() if ws is not exclude]
        android_notice = None
        android_targets = set()
        if msg_type == "monitor_alert" and (payload.get("data") or {}).get("device_context_enabled") is False:
            # 旧安卓收到普通监控提醒会顺带截屏。原生摄像头标记可跳过截图计时器，
            # 但仍弹通知；这里只改计时器行为，不会另发摄像头拍摄指令。
            android_targets = {
                ws for ws in targets if self.client_ids.get(ws, "").startswith("android-push:")
            }
            android_notice = json.dumps({
                **payload,
                "data": {**payload["data"], "phone_camera_native_capture": True},
            }, ensure_ascii=False)
            # 未注册的原生端可能比该标记还早；不发可能触发截图的旧提醒。
            targets = [ws for ws in targets if ws in android_targets or ws.headers.get("origin")]

        async def _deliver(ws: WebSocket) -> bool:
            try:
                await self._send_with_timeout(ws, android_notice if ws in android_targets else msg)
                return True
            except Exception as e:
                log.warning("WS send failed: %s", e)
                self.evict(ws, reason="broadcast send failed")
                return False

        results = await asyncio.gather(*(_deliver(ws) for ws in targets)) if targets else []
        sent = sum(1 for ok in results if ok)
        failed = len(results) - sent
        if failed:
            await asyncio.sleep(0)
        log.info("broadcast type=%s sent=%d failed=%d total_clients=%d",
                 msg_type, sent, failed, len(self.active))
        start_message(data, self, autoplay=expressive_autoplay)
        try:
            from sentinel_dispatch import observe_message_event
            observe_message_event(data)
        except Exception as exc:
            log.warning("Sentinel side hook failed: %s", type(exc).__name__)
        if proactive_changed:
            try:
                from proactive_companionship import proactive_status_event
                await self.broadcast(await proactive_status_event())
            except Exception as exc:
                log.warning("proactive companionship status broadcast failed: %s", type(exc).__name__)
        if autonomy_changed:
            try:
                from autonomy_state import autonomy_status_payload
                await self.broadcast({"type": "autonomy_state_changed", "data": await autonomy_status_payload()})
            except Exception as exc:
                log.warning("autonomy status broadcast failed: %s", type(exc).__name__)


manager = ConnectionManager()
