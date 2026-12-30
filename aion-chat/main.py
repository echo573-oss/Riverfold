"""
Aion Chat — 入口文件
FastAPI app 创建、lifespan、静态文件挂载、路由注册
"""

import residents
import asyncio, inspect, json, logging
from contextlib import asynccontextmanager
from pathlib import Path
import sys

# Windows 下输出被重定向到日志文件时默认用 GBK，print() 遇到 Emoji 会直接抛异常，
# 曾导致 AI 回复在存库前被中断而丢失。这里统一改为 UTF-8，无法编码的字符转义而不报错。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    except (AttributeError, ValueError):
        pass

if __name__ == "__main__" and "--scheduled" in sys.argv:
    from scheduled_home import run
    run(Path(__file__).resolve())
    raise SystemExit(0)

_visitor_lounge_src = Path(__file__).resolve().parents[1] / "AionsHome-Visitor-Lounge" / "src"
if str(_visitor_lounge_src) not in sys.path:
    sys.path.insert(0, str(_visitor_lounge_src))

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles

# 过滤高频轮询路径的 access log，避免淹没有用的日志
class _QuietCamFilter(logging.Filter):
    _noisy = ("/api/cam/frame", "/api/cam/status")
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not any(p in msg for p in self._noisy)

logging.getLogger("uvicorn.access").addFilter(_QuietCamFilter())

# 静默 Windows asyncio ProactorEventLoop 连接重置的噪音日志
logging.getLogger("asyncio").setLevel(logging.CRITICAL)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from config import BASE_DIR, DATA_DIR, PUBLIC_DIR, UPLOADS_DIR, ALBUM_IMAGES_DIR, IMAGE_ANCHORS_DIR, SONGS_DIR, CODEX_UPLOADS_DIR, SCREENSHOTS_DIR, load_cam_config, qq_social_autostart_enabled
from database import init_db, get_db
from active_window_state import restore_active_windows
from ws import manager
from system_logs import (
    init_and_migrate_archive,
    router as system_logs_router,
    stop_archive_worker,
)
from security_access import SecurityAccessMiddleware, SecurityAccessService
from home_authorization import AccessPolicy, HomeAuthorizationMiddleware
from routes import lan_device_access
from camera import cam
from voice import voice
from tts import ack_message_tts_played
from schedule import schedule_mgr

from routes import chat, cam as cam_routes, files, settings, memories
from routes import memory_library, memory_topics
from routes import steward_life_memory
from routes import user_profile
from routes import form_vault as form_vault_routes
from routes import connor_browser as connor_browser_routes
import post_sentinel
import kitchen_sentinel
import life_diary
import backup_service
from routes import life_diary as life_diary_routes
from routes import kitchen as kitchen_routes
from routes import voice as voice_routes
from routes import music as music_routes
from routes import music_presence as music_presence_routes
from routes import music_station as music_station_routes
from routes import taobao as taobao_routes
from routes import album as album_routes
from routes import schedule as schedule_routes
from routes import private_memos as private_memos_routes
from routes import widget_control as widget_control_routes
from routes import external_widget_bridge as external_widget_bridge_routes
from routes import location as location_routes
from routes import heart_whispers as heart_whispers_routes
from routes import moments as moments_routes
from routes import diary as diary_routes
from routes import rooms as rooms_routes
from routes import river as river_routes
from routes import activity as activity_routes
from routes import book as book_routes
from routes import theater as theater_routes
from routes import date_theater as date_theater_routes
from routes import ghost_forest as ghost_forest_routes
from routes import gift as gift_routes
from routes import fund as fund_routes
from routes import wallpaper as wallpaper_routes
from routes import themes as themes_routes
from routes import playground as playground_routes
from mcp_approvals import router as mcp_approvals_router
from routes import chatroom as chatroom_routes
from capabilities import pat_router
from rps import router as rps_router
from routes import doudizhu as doudizhu_routes
from routes import table_games as table_games_routes
from routes import seeky as seeky_routes
from routes import hearttree as hearttree_routes
from routes import wallet as wallet_routes
from routes import connor_wallet as connor_wallet_routes
from routes import health as health_routes
from routes import runtime_version
from routes import band_commands as band_commands_routes
from routes import phone_screen as phone_screen_routes
from routes import floating_chat as floating_chat_routes
from routes import phone_camera as phone_camera_routes
from routes import search as search_routes
from routes import autonomy as autonomy_routes
from routes import persona_evolution as persona_evolution_routes
from routes import wishes as wishes_routes
from routes import xhs_lite as xhs_lite_routes
from routes import capabilities as capabilities_routes
from routes import english_corner as english_corner_routes
from routes import wechat as wechat_routes
from routes import sync as sync_routes
from routes import message_notifications as message_notification_routes
from routes import app_supervision as app_supervision_routes
from routes import homecoming as homecoming_routes
from routes import lounge_friends as lounge_friends_routes
from visitor_lounge.home_board import create_home_board_router, live_chat_enabled
from routes import lounge_context_bridge as lounge_context_bridge_routes
from lounge_context_bridge import get_bridge_token
from routes.security_access import create_security_access_router
from routes.security_access_report import create_security_access_report_router
from activity import pc_tracker, pc_display_tracker
from memory import auto_digest, close_embedding_client
from memory_compression import migrate_legacy_daily_capsules
from memory_compression_scheduler import auto_calendar_compression_loop
from chatroom import _connor_1v1_auto_digest_loop
from fund import fund_scheduler
from music_station import init_music_station
from autonomy import idle_autonomy_mgr
from visitor_lounge.board_patrol import board_patrol_mgr
from persona_evolution import main_ai_persona_evolution_loop, connor_persona_evolution_loop
from asset_manifest import get_client_asset_manifest
from home_assistant_events import ha_event_listener
from wechat_openclaw_runtime import openclaw_weixin_runtime
from wechat_mode_dispatcher import wechat_mode_dispatcher
from qq_social_process import supervise as supervise_qq_social
from routes import qq_social as qq_social_routes
from routes import window_toc as window_toc_routes
import window_toc


security_access_service = SecurityAccessService(DATA_DIR / "security_access")


# ── 自动记忆总结定时任务 ──────────────────────────
async def _auto_digest_loop():
    """每 30 分钟检查一次，若用户已 30 分钟未发消息（Aion 私聊+群聊）则自动总结"""
    import aiosqlite, time as _time
    while True:
        await asyncio.sleep(30 * 60)  # 30 分钟
        try:
            # 检查最后一条用户消息的时间（Aion 私聊 + 群聊取最新的）
            latest_ts = 0
            async with get_db() as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    "SELECT created_at FROM messages WHERE role='user' ORDER BY created_at DESC LIMIT 1"
                )
                row = await cur.fetchone()
                if row:
                    latest_ts = max(latest_ts, row["created_at"])
                cur = await db.execute(
                    "SELECT m.created_at FROM chatroom_messages m "
                    "JOIN chatroom_rooms r ON r.id = m.room_id "
                    "WHERE m.sender='user' AND r.type='group' "
                    "ORDER BY m.created_at DESC LIMIT 1"
                )
                row = await cur.fetchone()
                if row:
                    latest_ts = max(latest_ts, row["created_at"])
            if latest_ts == 0:
                continue
            elapsed = _time.time() - latest_ts
            if elapsed < 30 * 60:
                print(f"[auto_digest] 用户 {elapsed/60:.0f} 分钟前仍在对话，跳过")
                continue
            print(f"[auto_digest] 用户已 {elapsed/60:.0f} 分钟未对话，开始自动总结")
            result = await auto_digest()
            print(f"[auto_digest] {result.get('message', '')}")
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[auto_digest] ❌ 异常: {e}")


class LifespanShutdownManager:
    """隔离 lifespan 停机步骤：按真实硬截止时间收尾任务/同步阻塞/协程停止，并隔离残余任务与已关闭依赖。"""

    def __init__(self, logger: logging.Logger | None = None):
        self._logger = logger or logging.getLogger("lifespan")
        self._tasks: list[tuple[str, asyncio.Task]] = []
        self._producers: list[tuple[str, object, float]] = []
        self._dependencies: list[tuple[str, object, float]] = []
        self.shutting_down: asyncio.Event | None = None
        self.timed_out_steps: list[str] = []
        self.lingering_tasks: dict[str, asyncio.Task] = {}
        self.lingering_threads: dict[str, object] = {}

    def register_task(self, name: str, task: asyncio.Task) -> asyncio.Task:
        self._tasks.append((name, task))
        return task

    def register_producer(self, name: str, fn, *, timeout: float = 10.0) -> None:
        self._producers.append((name, fn, timeout))

    def register_dependency(self, name: str, fn, *, timeout: float = 10.0) -> None:
        self._dependencies.append((name, fn, timeout))

    def _record_timeout(self, key: str) -> None:
        if key not in self.timed_out_steps:
            self.timed_out_steps.append(key)

    def _reap_lingering_task(self, key: str, task: asyncio.Task) -> None:
        def _on_done(t: asyncio.Task) -> None:
            self.lingering_tasks.pop(key, None)
            if t.cancelled():
                return
            try:
                exc = t.exception()
            except BaseException:
                return
            if exc is not None:
                self._logger.warning("Lifespan lingering task %s finished late with %s", key, type(exc).__name__)

        task.add_done_callback(_on_done)

    @staticmethod
    def _is_async_callable(fn) -> bool:
        import functools

        target = fn
        while isinstance(target, functools.partial):
            target = target.func
        if inspect.iscoroutinefunction(target):
            return True
        call = getattr(target, "__call__", None)
        return bool(call is not None and inspect.iscoroutinefunction(call))

    def _isolate_lingering_task(self, key: str, task: asyncio.Task) -> None:
        self.lingering_tasks[key] = task
        self._record_timeout(key)
        self._reap_lingering_task(key, task)
        try:
            from http_pool import revoke_http_pool_task
            revoke_http_pool_task(task)
        except Exception:
            pass

    async def _await_task_hard_deadline(self, key: str, task: asyncio.Task, timeout: float) -> bool:
        done, _ = await asyncio.wait({task}, timeout=max(0.0, float(timeout)))
        if task not in done:
            try:
                task.cancel()
            except Exception:
                pass
            self._isolate_lingering_task(key, task)
            self._logger.warning(
                "Lifespan shutdown step timed out after %.3fs; isolating lingering task: %s",
                timeout,
                key,
            )
            return False
        if task.cancelled():
            self._logger.warning("Lifespan shutdown step cancelled: %s", key)
            return False
        exc = task.exception()
        if exc is not None:
            self._logger.error(
                "Lifespan shutdown step failed: %s",
                key,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            return False
        return True

    async def _run_step(self, name: str, fn, timeout: float) -> bool:
        import threading
        import time

        budget = max(0.0, float(timeout))
        deadline = time.monotonic() + budget
        loop = asyncio.get_running_loop()

        if self._is_async_callable(fn):
            try:
                coro = fn()
                task = loop.create_task(coro)
            except (Exception, asyncio.CancelledError):
                self._logger.exception("Lifespan shutdown step failed: %s", name)
                return False
            return await self._await_task_hard_deadline(name, task, budget)

        # 同步关闭钩子放入守护线程限时等待：真实超时后立即隔离继续停机，不阻塞事件循环与后续依赖清理
        fut: asyncio.Future = loop.create_future()

        def _deliver(kind: str, payload) -> None:
            if not fut.done():
                fut.set_result((kind, payload))

        def _worker() -> None:
            try:
                res = fn()
                try:
                    loop.call_soon_threadsafe(_deliver, "ok", res)
                except RuntimeError:
                    pass
            except BaseException as exc:
                err_info = (type(exc), exc, exc.__traceback__)
                try:
                    loop.call_soon_threadsafe(_deliver, "err", err_info)
                except RuntimeError:
                    pass
            finally:
                self.lingering_threads.pop(name, None)

        worker = threading.Thread(target=_worker, name=f"shutdown-{name}", daemon=True)
        worker.start()
        done, _ = await asyncio.wait({fut}, timeout=budget)
        if fut not in done:
            self.lingering_threads[name] = worker
            self._record_timeout(name)
            self._logger.warning(
                "Lifespan sync shutdown step timed out after %.3fs; isolating lingering daemon thread: %s",
                timeout,
                name,
            )
            return False
        kind, payload = fut.result()
        if kind == "err":
            self._logger.error("Lifespan shutdown step failed: %s", name, exc_info=payload)
            return False
        if inspect.isawaitable(payload):
            rem = max(0.001, deadline - time.monotonic())
            task = asyncio.ensure_future(payload)
            return await self._await_task_hard_deadline(name, task, rem)
        return True

    async def run(self, *, task_timeout: float = 5.0) -> list[str]:
        if self.shutting_down is None:
            self.shutting_down = asyncio.Event()
        self.shutting_down.set()
        failed: list[str] = []

        # 1. 先向全部后台任务发取消信号，并按真实硬截止时间等待；超时任务立即转入隔离态
        task_map: dict[asyncio.Task, str] = {}
        for name, task in self._tasks:
            task_map[task] = name
            try:
                task.cancel()
            except (Exception, asyncio.CancelledError):
                self._logger.exception("Lifespan task cancel failed: %s", name)
                failed.append(f"task:{name}")
        if self._tasks:
            done, pending = await asyncio.wait(
                [t for _, t in self._tasks],
                timeout=max(0.0, float(task_timeout)),
            )
            for name, task in self._tasks:
                key = f"task:{name}"
                if task in pending:
                    self._isolate_lingering_task(key, task)
                    failed.append(key)
                    self._logger.warning(
                        "Lifespan background task timed out after %.3fs and was isolated: %s",
                        task_timeout,
                        name,
                    )
                elif task in done and not task.cancelled():
                    exc = task.exception()
                    if exc is not None:
                        self._logger.warning("Lifespan task %s exited with %s", name, type(exc).__name__)

        # 2. 按逆序逐个停止生产者，单项超时或异常绝不拖延或跳过后续步骤
        for name, fn, timeout in reversed(self._producers):
            if not await self._run_step(name, fn, timeout):
                failed.append(name)

        # 3. 关闭共享依赖前再次取消并永久吊销残余任务，即使同事件循环开启下一生命周期也不能获取新池
        if self.lingering_tasks:
            lingering_names = list(self.lingering_tasks.keys())
            try:
                from http_pool import revoke_http_pool_task
            except Exception:
                revoke_http_pool_task = None
            for task in self.lingering_tasks.values():
                if revoke_http_pool_task is not None:
                    try:
                        revoke_http_pool_task(task)
                    except Exception:
                        pass
                try:
                    task.cancel()
                except Exception:
                    pass
            self._logger.warning(
                "Proceeding to dependency shutdown while %d task(s) remain lingering %s; dependencies enter closed fail-fast state",
                len(lingering_names),
                lingering_names,
            )

        for name, fn, timeout in self._dependencies:
            if not await self._run_step(name, fn, timeout):
                failed.append(name)
        return failed


def _start_auto_backup(shutdown: LifespanShutdownManager) -> bool:
    """隔离数据目录的实例不跑自动备份，免得把隔离数据同步到 NAS 并触发远端清理。"""
    import config

    if config._IS_ISOLATED_DATA_DIR:
        print("[backup] 隔离数据目录，不启动自动备份", flush=True)
        return False
    shutdown.register_task("backup_task", asyncio.create_task(backup_service.backup_loop()))
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    import functools
    from http_pool import reopen_http_pool

    reopen_http_pool()
    shutdown = LifespanShutdownManager()
    app.state.running_code = await asyncio.to_thread(runtime_version.capture_running_code)
    await init_db()
    from persona_lab_core import recover_interrupted_lab_windows
    try:
        await recover_interrupted_lab_windows()
    except Exception:
        logging.getLogger(__name__).exception("Persona lab recovery skipped")
    try:
        from future_letters.aionshome_adapter import get_store as get_future_letters_store
        await asyncio.to_thread(get_future_letters_store().recover_interrupted_campaigns)
    except Exception:
        logging.getLogger(__name__).exception("Future letters campaign recovery skipped")
    from peer_dm import stop as stop_peer_dm
    shutdown.register_producer("peer_dm", stop_peer_dm)
    from persona_lab_autochat import stop_all_auto_chats
    shutdown.register_producer("persona_lab_autochat", stop_all_auto_chats)
    shutdown.register_dependency("archive_worker", functools.partial(stop_archive_worker, 5.0), timeout=7.0)
    try:
        archive_init = await asyncio.to_thread(init_and_migrate_archive)
        if archive_init.get("newly_migrated") or archive_init.get("total_archived"):
            print(
                "[system_logs_archive] 初始化完成："
                f"新迁移 {archive_init.get('newly_migrated', 0)} 条，"
                f"累计归档 {archive_init.get('total_archived', 0)} 条，"
                f"校验 {'通过' if archive_init.get('verified') else '异常'}"
            )
    except Exception:
        logging.getLogger(__name__).exception("System log archive initialization skipped")

    def _register_session_dependencies():
        async def _close_codex():
            from codex_app_server import close_codex_sessions
            await close_codex_sessions()

        async def _close_agy():
            from antigravity_cli import close_antigravity_sessions
            await close_antigravity_sessions()

        async def _close_agy_acp():
            from antigravity_acp import close_sessions
            await close_sessions()

        async def _close_kiro_acp():
            from kiro_acp import close_sessions
            await close_sessions()

        async def _close_http():
            from http_pool import close_all_http_clients
            await close_all_http_clients(for_shutdown=True)

        shutdown.register_dependency("codex_sessions", _close_codex)
        shutdown.register_dependency("antigravity_sessions", _close_agy)
        shutdown.register_dependency("antigravity_acp_sessions", _close_agy_acp)
        shutdown.register_dependency("kiro_acp_sessions", _close_kiro_acp)
        shutdown.register_dependency("embedding_client", close_embedding_client)
        shutdown.register_dependency("http_clients", _close_http)

    _register_session_dependencies()

    async def _stop_sentinel_dispatch():
        from sentinel_dispatch import stop as stop_sentinel_dispatch
        await stop_sentinel_dispatch()

    async def _stop_billiards():
        from billiards.service import get_service as billiards_service
        await billiards_service().stop()

    try:
        from image_anchors import migrate_anchor_images
        await migrate_anchor_images()
        from expressive_voice import archive_legacy_audio
        await asyncio.to_thread(archive_legacy_audio)
        shutdown.register_producer("sentinel_dispatch", _stop_sentinel_dispatch)
        shutdown.register_producer("window_toc", window_toc.stop)

        shutdown.register_producer("post_sentinel", post_sentinel.stop)
        try:
            await post_sentinel.start()
        except Exception:
            logging.getLogger(__name__).exception("Post-sentinel startup skipped")
        shutdown.register_producer("kitchen_sentinel", kitchen_sentinel.stop)
        await kitchen_sentinel.start()
        shutdown.register_producer("life_diary", life_diary.stop)
        try:
            await life_diary.start()
        except Exception:
            logging.getLogger(__name__).exception("Life diary startup skipped")
        imported_music_requests = await init_music_station()
        if imported_music_requests:
            print(f"[music_station] 已补入 {imported_music_requests} 条历史点歌记录")
        await restore_active_windows()
        migrated_legacy_capsules = await migrate_legacy_daily_capsules()
        if migrated_legacy_capsules["main"] or migrated_legacy_capsules["chatroom"]:
            print(
                "[memory_compression] 旧版日常已登记为单日胶囊："
                f"主记忆 {migrated_legacy_capsules['main']} 条，"
                f"聊天室 {migrated_legacy_capsules['chatroom']} 条"
            )
        loop = asyncio.get_event_loop()
        cam.set_event_loop(loop)
        cam_cfg = load_cam_config()
        shutdown.register_producer("camera", cam.close_camera)
        if cam_cfg.get("monitor_enabled"):
            if cam_cfg.get("active_source") == "esp32":
                cam.open_esp32()
            elif cam_cfg.get("active_source") == "phone":
                # Android camera arming is intentionally not restored after a
                # process restart; monitoring may run and report capture failure.
                cam.running = False
            else:
                cam.open_camera(cam_cfg["camera_index"])
            cam.start_monitoring()
        # 语音模块初始化
        voice.set_event_loop(loop)
        voice.set_ws_manager(manager)
        shutdown.register_producer("voice", voice.stop)
        # 日程/闹铃模块初始化
        schedule_mgr.set_event_loop(loop)
        schedule_mgr.start()
        shutdown.register_producer("schedule_mgr", schedule_mgr.stop)
        # PC 活动采集
        pc_tracker.set_event_loop(loop)
        try:
            pc_tracker.start()
            shutdown.register_producer("pc_tracker", pc_tracker.stop)
        except Exception as e:
            print(f"[PCActivity] ❌ 启动异常: {e}")
        try:
            pc_display_tracker.start()
            shutdown.register_producer("pc_display_tracker", pc_display_tracker.stop)
        except Exception as e:
            print(f"[PCDisplay] ❌ 启动异常: {e}")
        # 基金监控定时任务
        fund_scheduler.set_event_loop(loop)
        fund_scheduler.start()
        shutdown.register_producer("fund_scheduler", fund_scheduler.stop)
        # 自动记忆总结定时任务
        from sleep_resume_guard import monitor_sleep_resume_loop
        shutdown.register_task("sleep_resume_guard", asyncio.create_task(monitor_sleep_resume_loop()))
        shutdown.register_task("digest_task", asyncio.create_task(_auto_digest_loop()))
        shutdown.register_task("cr_digest_task", asyncio.create_task(_connor_1v1_auto_digest_loop()))
        shutdown.register_task("compression_task", asyncio.create_task(auto_calendar_compression_loop()))
        from study.recaps import recap_loop
        shutdown.register_task("study_recap", asyncio.create_task(recap_loop()))
        shutdown.register_task("toc_idle_task", asyncio.create_task(window_toc.idle_loop()))
        shutdown.register_task("persona_evolution_task", asyncio.create_task(main_ai_persona_evolution_loop()))
        shutdown.register_task("connor_persona_evolution_task", asyncio.create_task(connor_persona_evolution_loop()))
        # 聊天数据每日自动备份（时间见 backup_service；NAS 同步失败不影响服务）
        _start_auto_backup(shutdown)
        from memory_fts import warmup_fts_background

        async def _periodic_vector_backfill():
            from config import get_embedding_config
            from memory import get_embedding
            from memory_vectors import backfill_missing_vectors, current_embedding_model_key

            ecfg = get_embedding_config()
            if not ecfg.get("api_key"):
                return
            model_key = current_embedding_model_key(ecfg)
            for store_name in ("main", "chatroom"):
                await backfill_missing_vectors(
                    get_db,
                    store_name,
                    embed_fn=get_embedding,
                    current_model=model_key,
                    max_items=2,
                    time_budget_s=0.8,
                )

        shutdown.register_task(
            "fts_warmup_task",
            asyncio.create_task(
                warmup_fts_background(
                    get_db,
                    keep_watching=True,
                    maintenance_fn=_periodic_vector_backfill,
                )
            ),
        )
        idle_autonomy_mgr.start()
        shutdown.register_producer("idle_autonomy", idle_autonomy_mgr.stop)
        board_patrol_mgr.start()
        shutdown.register_producer("board_patrol", board_patrol_mgr.stop)
        ha_event_listener.start()
        shutdown.register_producer("ha_event_listener", ha_event_listener.stop)
        wechat_mode_dispatcher.start()
        shutdown.register_producer("wechat_mode_dispatcher", wechat_mode_dispatcher.stop)
        openclaw_weixin_runtime.start()
        shutdown.register_producer("openclaw_weixin_runtime", openclaw_weixin_runtime.stop)
        if qq_social_autostart_enabled():
            shutdown.register_task("qq_social_task", asyncio.create_task(supervise_qq_social()))
        else:
            # 用户暂时不用 QQ 群聊：不拉起也不保活 QQ worker。
            # 需要时在「QQ 群聊」页点连接，仍会按需启动。
            shutdown.register_task("qq_social_task", asyncio.create_task(asyncio.sleep(0)))
            print("[qq_social] 自动启动已关闭（设置项 qq_social_autostart）")
        security_access_service.start(manager.broadcast)
        shutdown.register_producer("security_access", security_access_service.stop)
        try:
            from billiards.service import get_service as billiards_service
            await billiards_service().start()
            shutdown.register_producer("billiards", _stop_billiards)
        except Exception as exc:
            print(f"[billiards] recovery skipped: {type(exc).__name__}")
        try:
            from spicy_board.sidecar import ensure as ensure_spicy_board
            result = await asyncio.to_thread(ensure_spicy_board)
            if not result.get("ok"):
                print(f"[spicy_board] sidecar not ready: {result.get('error')}")
        except Exception as exc:
            print(f"[spicy_board] sidecar skipped: {type(exc).__name__}")
        yield
    finally:
        await shutdown.run()


app = FastAPI(lifespan=lifespan)


@app.exception_handler(residents.IdentityError)
async def reject_identity(request, exc):
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=403, content={"detail": str(exc)})



# 维修室 owns its routes and independent worker; companion chat is unchanged.
from repair_routes import router as repair_router
app.include_router(repair_router)

# Static files keep their existing URLs, so browsers must revalidate them. The
# Android app additionally uses /api/client-assets to share verified objects
# between LAN, Tailscale, and Cloudflare origins.
from starlette.middleware.base import BaseHTTPMiddleware
from media_transport import MediaAwareGZipMiddleware
from starlette.requests import Request
from starlette.responses import Response

_LOCAL_PREFIXES = ("127.", "192.168.", "::1", "localhost")

class NoCacheStaticMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # 壁纸大文件只允许本地 IP 访问，远程设备不需要也避免占带宽
        if request.url.path.startswith("/public/wallpaper/"):
            client_ip = request.client.host if request.client else ""
            if not any(client_ip.startswith(p) for p in _LOCAL_PREFIXES):
                return Response("wallpaper only available on local network", status_code=403)
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            if (request.url.path.startswith("/static/vendor/strudel-1.3.0/")
                    and response.status_code in (200, 206, 304)):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable, no-transform"
            else:
                response.headers["Cache-Control"] = "public, max-age=0, must-revalidate, no-transform"
        elif response.headers.get("content-type", "").split(";", 1)[0] == "text/html":
            # Cloudflare's injected analytics changes the document hash and
            # prevents Android from activating the entire verified asset bundle.
            cache_control = response.headers.get("Cache-Control", "no-store")
            if "no-transform" not in cache_control.lower():
                response.headers["Cache-Control"] = cache_control + ", no-transform"
        return response

app.add_middleware(NoCacheStaticMiddleware)
app.add_middleware(MediaAwareGZipMiddleware, minimum_size=1000, compresslevel=5)
app.add_middleware(SecurityAccessMiddleware, service=security_access_service)
# 授权在最外层，覆盖挂载目录与 WebSocket；访问告警继续独立于授权。
access_policy = AccessPolicy.load()
if access_policy is not None:
    app.add_middleware(HomeAuthorizationMiddleware, policy=access_policy)
    if access_policy.lan_host:
        app.include_router(lan_device_access.router)

# 静态文件
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
app.mount("/entertainment-assets", StaticFiles(directory=str(BASE_DIR / "entertainment"), check_dir=False), name="entertainment-assets")
# 更具体的相册挂载必须在 /uploads 之前；URL 兼容聊天附件，磁盘目录独立。
app.mount("/uploads/album", StaticFiles(directory=str(ALBUM_IMAGES_DIR)), name="album-images")
app.mount("/image-anchors", StaticFiles(directory=str(IMAGE_ANCHORS_DIR)), name="image-anchors")
app.mount("/uploads", StaticFiles(directory=str(UPLOADS_DIR)), name="uploads")
app.mount("/songs", StaticFiles(directory=str(SONGS_DIR)), name="songs")
app.mount("/cr-uploads", StaticFiles(directory=str(CODEX_UPLOADS_DIR)), name="cr-uploads")
app.mount("/public", StaticFiles(directory=str(PUBLIC_DIR)), name="public")
app.mount("/screenshots", StaticFiles(directory=str(SCREENSHOTS_DIR)), name="screenshots")
app.mount("/aion-pet", StaticFiles(directory=str(BASE_DIR.parent / "AionPet")), name="aion-pet")

# 路由
app.include_router(chat.router)
from routes.chat_quota import router as chat_quota_router
app.include_router(chat_quota_router)
app.include_router(system_logs_router)
app.include_router(cam_routes.router)
app.include_router(files.router)
from network_check import router as network_check_router
app.include_router(network_check_router)
from chat_thumbnails import create_router as create_chat_thumbnail_router
app.include_router(create_chat_thumbnail_router({
    "/uploads/album/": ALBUM_IMAGES_DIR,
    "/uploads/": UPLOADS_DIR,
    "/cr-uploads/": CODEX_UPLOADS_DIR,
    "/public/": PUBLIC_DIR,
    "/screenshots/": SCREENSHOTS_DIR,
}, DATA_DIR / "chat_thumbnails"))
app.include_router(settings.router)
from routes import resident_admin as resident_admin_routes
app.include_router(resident_admin_routes.router)
app.include_router(memories.router)
app.include_router(memory_library.router)
app.include_router(steward_life_memory.router)
app.include_router(memory_topics.router)
app.include_router(user_profile.router)
app.include_router(form_vault_routes.router)
app.include_router(connor_browser_routes.router)
app.include_router(kitchen_routes.router)
app.include_router(life_diary_routes.router)
app.include_router(voice_routes.router)
app.include_router(music_routes.router)
app.include_router(music_presence_routes.router)
app.include_router(music_station_routes.router)
app.include_router(taobao_routes.router)
app.include_router(album_routes.router)
app.include_router(schedule_routes.router)
app.include_router(private_memos_routes.router)
app.include_router(widget_control_routes.router)
app.include_router(external_widget_bridge_routes.router)
app.include_router(location_routes.router)
app.include_router(heart_whispers_routes.router)
app.include_router(moments_routes.router)
app.include_router(diary_routes.router)
app.include_router(rooms_routes.router)
app.include_router(river_routes.router)
app.include_router(activity_routes.router)
app.include_router(book_routes.router)
app.include_router(theater_routes.router)
app.include_router(date_theater_routes.router)
app.include_router(ghost_forest_routes.router)
app.include_router(gift_routes.router)
app.include_router(fund_routes.router)
app.include_router(wallpaper_routes.router)
app.include_router(themes_routes.router)
app.include_router(playground_routes.router)
app.include_router(mcp_approvals_router)
app.include_router(chatroom_routes.router)
app.include_router(pat_router)
app.include_router(rps_router)
app.include_router(doudizhu_routes.router)
app.include_router(table_games_routes.router)
# Optional game: failures must not prevent the rest of the home from starting.
try:
    from billiards.routes import install as install_billiards
    install_billiards(app)
    from asset_manifest import enable_billiards_assets
    enable_billiards_assets()
except Exception as exc:
    print(f"[billiards] module unavailable: {type(exc).__name__}")
try:
    from spicy_board.routes import install as install_spicy_board
    install_spicy_board(app)
    from asset_manifest import enable_spicy_board_assets
    enable_spicy_board_assets()
except Exception as exc:
    print(f"[spicy_board] module unavailable: {type(exc).__name__}")
try:
    from coread_door.routes import install as install_coread_door
    install_coread_door(app)
    from asset_manifest import enable_coread_door_assets
    enable_coread_door_assets()
except Exception as exc:
    print(f"[coread_door] module unavailable: {type(exc).__name__}")
# Optional: 书房 (per-person annotations over the shared coread); failures must not block startup.
try:
    from study.routes import install as install_study
    install_study(app)
    from asset_manifest import enable_study_assets
    enable_study_assets()
except Exception as exc:
    print(f"[study] module unavailable: {type(exc).__name__}")
# Optional: 不知归酒窖 (virtual private cellar); failures must not block startup.
try:
    from cellar.routes import install as install_cellar
    install_cellar(app)
    from asset_manifest import enable_cellar_assets
    enable_cellar_assets()
except Exception as exc:
    print(f"[cellar] module unavailable: {type(exc).__name__}")
# Optional: 寄往以后（独立未来信匣与时间胶囊模块，可完整拆卸迁移）
try:
    from routes import future_letters as future_letters_routes
    app.include_router(future_letters_routes.router)
except Exception as exc:
    print(f"[future_letters] module unavailable: {type(exc).__name__}")
# Optional: Lumi memory nebula (read-only view of memory-sky/data/sky.json); failures must not block startup.
try:
    from memory_nebula.routes import install as install_memory_nebula
    install_memory_nebula(app)
except Exception as exc:
    print(f"[memory_nebula] module unavailable: {type(exc).__name__}")
app.include_router(seeky_routes.router)
app.include_router(wallet_routes.router)
app.include_router(connor_wallet_routes.router)
app.include_router(health_routes.router)
app.include_router(runtime_version.router)
app.include_router(band_commands_routes.router)
app.include_router(phone_screen_routes.router)
app.include_router(floating_chat_routes.router)
app.include_router(phone_camera_routes.router)
app.include_router(search_routes.router)
app.include_router(autonomy_routes.router)
app.include_router(persona_evolution_routes.router)
app.include_router(wishes_routes.router)
app.include_router(xhs_lite_routes.router)
app.include_router(capabilities_routes.router)
from routes import compositions as composition_routes
app.include_router(composition_routes.router)
from routes import song_library as song_library_routes
app.include_router(song_library_routes.router)
from routes import voice_favorites as voice_favorites_routes
app.include_router(voice_favorites_routes.router)
app.include_router(english_corner_routes.router)
app.include_router(wechat_routes.router)
app.include_router(hearttree_routes.router)
app.include_router(qq_social_routes.router)
app.include_router(window_toc_routes.router)
app.include_router(sync_routes.router)
app.include_router(message_notification_routes.router)
app.include_router(app_supervision_routes.router)
app.include_router(homecoming_routes.router)
app.include_router(lounge_friends_routes.router)
app.include_router(create_home_board_router())
get_bridge_token()
app.include_router(lounge_context_bridge_routes.router)
from routes import openai_bridge as openai_bridge_routes
app.include_router(openai_bridge_routes.router)
from routes import persona_lab as persona_lab_routes
app.include_router(persona_lab_routes.router)
from routes import chat_branch as chat_branch_routes
app.include_router(chat_branch_routes.router)
from routes import agent_delegation as agent_delegation_routes
app.include_router(agent_delegation_routes.router)
app.include_router(agent_delegation_routes.media_router)
from routes import web_cards as web_card_routes
app.include_router(web_card_routes.router)
app.include_router(create_security_access_router(security_access_service))
app.include_router(create_security_access_report_router(DATA_DIR / "security_access", BASE_DIR / "security-access-report.html"))


@app.get("/api/client-assets")
async def client_assets():
    return JSONResponse(
        get_client_asset_manifest(),
        headers={"Cache-Control": "no-store"},
    )


# 页面
@app.get('/kitchen')
async def kitchen_page():
    return FileResponse(BASE_DIR / 'static' / 'kitchen.html', headers={'Cache-Control': 'no-cache, no-store'})


@app.get("/")
async def home():
    return FileResponse(BASE_DIR / "static" / "home.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/chat")
async def chat_page():
    return FileResponse(BASE_DIR / "static" / "chat.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/toys")
@app.get("/whisper")
async def whisper_page():
    return FileResponse(BASE_DIR / "static" / "whisper.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/toys/sosexy")
@app.get("/whisper/sosexy")
async def sosexy_toy_page():
    return FileResponse(BASE_DIR / "static" / "toy-sosexy.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/toys/ankni")
async def ankni_toy_page():
    return FileResponse(BASE_DIR / "static" / "toy-ankni.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/toys/svakom")
@app.get("/whisper/svakom")
async def svakom_toy_page():
    return FileResponse(BASE_DIR / "static" / "toy-svakom.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/album")
async def album_page():
    return FileResponse(BASE_DIR / "static" / "album.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/music-station")
async def music_station_page():
    return FileResponse(BASE_DIR / "static" / "music-station.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/music-box")
async def music_box_page():
    return FileResponse(BASE_DIR / "static" / "music-box.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/taobao")
async def taobao_page():
    return FileResponse(BASE_DIR / "static" / "taobao.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/settings")
async def settings_page():
    return FileResponse(BASE_DIR / "static" / "settings.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/themes")
async def themes_page():
    return FileResponse(BASE_DIR / "static" / "themes.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/tts-test")
async def tts_test_page():
    return FileResponse(BASE_DIR / "static" / "tts-test.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/lounge-friends")
async def lounge_friends_page():
    if not live_chat_enabled():
        return RedirectResponse("/lounge-board", status_code=307)
    return FileResponse(BASE_DIR / "static" / "lounge-friends.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/capabilities")
async def capabilities_page():
    return FileResponse(BASE_DIR / "static" / "capabilities.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/english-corner")
async def english_corner_page():
    return FileResponse(BASE_DIR / "static" / "english-corner.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/app-supervision")
async def app_supervision_page():
    return FileResponse(BASE_DIR / "static" / "app-supervision.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/worldbook")
async def worldbook_page():
    return FileResponse(BASE_DIR / "static" / "worldbook.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/memory")
async def memory_page():
    return FileResponse(BASE_DIR / "static" / "memory.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/user-profile")
async def user_profile_page():
    return FileResponse(BASE_DIR / "static" / "user-profile.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/form-vault")
async def form_vault_page(request: Request):
    form_vault_routes.require_local(request)
    return FileResponse(
        BASE_DIR / "static" / "form-vault.html",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )

@app.get("/memory-compression")
async def memory_compression_page():
    return FileResponse(BASE_DIR / "static" / "memory-compression.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/memory-mailbox")
async def memory_mailbox_page():
    return FileResponse(BASE_DIR / "static" / "memory-mailbox.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/future-letters")
async def future_letters_page():
    return FileResponse(
        BASE_DIR / "static" / "future-letters.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )

@app.get("/schedule")
async def schedule_page():
    return FileResponse(BASE_DIR / "static" / "schedule.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/camera")
async def camera_page():
    return FileResponse(BASE_DIR / "static" / "camera.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/monitor-logs")
async def monitor_logs_page():
    return FileResponse(BASE_DIR / "static" / "monitor-logs.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/location")
async def location_page():
    return FileResponse(BASE_DIR / "static" / "location.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/heart-whispers")
async def heart_whispers_page():
    return FileResponse(BASE_DIR / "static" / "heart-whispers.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/moments")
async def moments_page():
    return FileResponse(BASE_DIR / "static" / "moments.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/rooms")
@app.get("/diary")
async def diary_page():
    return FileResponse(BASE_DIR / "static" / "rooms.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/river")
async def river_page():
    return FileResponse(BASE_DIR / "static" / "river.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/activity-logs")
async def activity_logs_page():
    return FileResponse(BASE_DIR / "static" / "activity-logs.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/family-dynamics")
async def family_dynamics_page():
    return FileResponse(BASE_DIR / "static" / "family-dynamics.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/theater")
async def theater_page():
    return FileResponse(BASE_DIR / "static" / "theater.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/date-theater")
async def date_theater_page():
    return FileResponse(BASE_DIR / "static" / "date_theater.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/ghost-forest")
async def ghost_forest_page():
    return FileResponse(BASE_DIR / "static" / "ghost-forest.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/gift")
async def gift_page():
    return FileResponse(BASE_DIR / "static" / "gift.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/fund")
async def fund_page():
    return FileResponse(BASE_DIR / "static" / "fund.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/wallpaper")
async def wallpaper_page():
    return FileResponse(BASE_DIR / "static" / "wallpaper.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/playground")
async def playground_page():
    lobby = BASE_DIR / "entertainment" / "lobby.html"
    return FileResponse(lobby if lobby.is_file() else BASE_DIR / "static" / "playground.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/playground/explore")
async def playground_explore_page():
    return FileResponse(BASE_DIR / "static" / "playground.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/chatroom")
async def chatroom_page():
    return FileResponse(BASE_DIR / "static" / "chatroom.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/doudizhu")
async def doudizhu_page():
    return FileResponse(BASE_DIR / "static" / "doudizhu.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/liars-dice")
@app.get("/texas-holdem")
async def table_games_page():
    return FileResponse(BASE_DIR / "static" / "table-games.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/seeky")
@app.get("/hearttree")
async def seeky_page():
    return FileResponse(BASE_DIR / "static" / "seeky.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/wishes")
async def wishes_page():
    return FileResponse(BASE_DIR / "static" / "wishes.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/xhs-lite")
async def xhs_lite_page():
    return FileResponse(BASE_DIR / "static" / "xhs-lite.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/xhs-lite-logs")
async def xhs_lite_logs_page():
    return FileResponse(BASE_DIR / "static" / "xhs-lite-logs.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/health")
async def health_page():
    return FileResponse(BASE_DIR / "static" / "health.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/hug")
async def hug_page():
    return FileResponse(BASE_DIR / "static" / "hug.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/pet")
async def pet_page():
    return FileResponse(BASE_DIR / "static" / "pet.html", headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

# PWA：Service Worker 必须从根路径提供，作用域才能覆盖所有页面
@app.get("/sw.js")
async def service_worker():
    return FileResponse(BASE_DIR / "static" / "sw.js", media_type="application/javascript")

@app.get("/manifest.json")
async def manifest():
    return FileResponse(BASE_DIR / "static" / "manifest.json", media_type="application/manifest+json")

# WebSocket
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await manager.connect(ws)
    try:
        while manager.is_connected(ws):
            text = await manager.receive_text(ws)
            if text is None or not manager.is_connected(ws):
                break
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            msg_type = msg.get("type")
            if msg_type == "ping":
                if not manager.is_connected(ws):
                    break
                try:
                    await manager._send_with_timeout(ws, json.dumps({"type": "pong"}))
                except Exception as exc:
                    logging.getLogger("ws").warning("WS pong failed: %s", exc)
                    manager.evict(ws, reason="pong failed")
                    break
            elif msg_type == "tts_state":
                try:
                    active_at = float(msg.get("active_at")) if msg.get("active_at") is not None else None
                except (TypeError, ValueError):
                    active_at = None
                manager.set_tts_state(
                    ws,
                    msg.get("enabled", False),
                    msg.get("voice", ""),
                    can_play=msg.get("can_play", True),
                    active_at=active_at,
                )
            elif msg_type == "tts_played":
                data = msg.get("data", msg)
                if not isinstance(data, dict):
                    continue
                msg_id = str(data.get("msg_id") or "").strip()
                try:
                    seq = int(data.get("seq"))
                except (TypeError, ValueError, OverflowError):
                    continue
                if msg_id and seq >= 0:
                    ack_message_tts_played(msg_id, seq)
            elif msg_type == "register_client":
                manager.register_client_id(ws, msg.get("client_id", ""))
            elif msg_type == "pet_state":
                manager.set_pet_state(ws, msg.get("enabled", False))
            elif msg_type == "step_diag":
                # 手机回传的步数传感器诊断 → 转发给所有浏览器客户端
                await manager.broadcast(msg, exclude=ws)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logging.getLogger("ws").warning("WS endpoint error: %s", e)
    finally:
        manager.disconnect(ws)


if __name__ == "__main__":
    import uvicorn
    import sys
    if "--reload" in sys.argv:
        uvicorn.run("main:app", host="0.0.0.0", port=8080, reload=True)
    else:
        uvicorn.run("main:app", host="0.0.0.0", port=8080, reload=False)
