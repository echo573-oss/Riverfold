"""
数据库初始化与连接
"""

from schedule_history import migrate_schedule_history
from config import DB_PATH, RESTORE_PENDING_DIR
from db_connection import DB_BUSY_TIMEOUT_SECONDS, connect_db
from message_dedup import ensure_message_ingress_dedupe_table

# 数据库结构版本。写在 SQLite 的 PRAGMA user_version 里，
# 以后新增迁移时按版本号顺序推进，而不是继续堆裸 ALTER TABLE。
# 现有表结构都是「幂等迁移」写出来的，改结构时顺手把这里往上加一。
# 4：聊天室成员表与全局消息序号（scene_migration），并开始记录最低兼容读者版本。
SCHEMA_VERSION = 4


async def _require_compatible_reader(db) -> None:
    """库里已有本版代码读不懂的新格式数据时拒绝启动，不让幂等迁移改动它。"""
    import schema_meta

    required = await schema_meta.min_reader(db)
    if required > SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库要求结构版本不低于 {required} 的代码读取，当前代码为 {SCHEMA_VERSION}；"
            "请改用兼容版本或按回退与恢复说明处理，不要直接打开这份库。"
        )


async def read_schema_version(db) -> int:
    row = await (await db.execute("PRAGMA user_version")).fetchone()
    if row is None:
        raise RuntimeError("未能读取 SQLite 结构版本")
    return int(row[0])


async def _stamp_schema_version(db) -> None:
    """把当前结构版本写进 PRAGMA user_version。

    库里版本比当前代码新时（用旧代码开新库）只警告不阻断——
    宁可让旧代码多跑一次幂等迁移，也不要让服务起不来。
    """
    try:
        current = await read_schema_version(db)
        if current > SCHEMA_VERSION:
            print(
                f"[db] 数据库结构版本 {current} 高于当前代码的 {SCHEMA_VERSION}，"
                "可能是用更新的代码创建的；幂等迁移会照常执行。",
                flush=True,
            )
            return
        if current != SCHEMA_VERSION:
            await db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[db] 写入结构版本失败（不影响使用）：{exc!r}", flush=True)


async def _recover_lounge_runtime_state(db):
    """Converge locally persisted visits and their temporary UI status lines."""
    from lounge_visit_repository import LoungeVisitRepository
    from lounge_visit_status import recover_stale_statuses

    await LoungeVisitRepository(db).interrupt_stale_running("service_restarted")
    return await recover_stale_statuses(db)


async def _table_has_rows(db, table_name: str) -> bool:
    cursor = await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    )
    if await cursor.fetchone() is None:
        return False
    cursor = await db.execute(f"SELECT 1 FROM {table_name} LIMIT 1")
    return await cursor.fetchone() is not None


async def _bootstrap_english_corner_schema(
    db,
    *,
    settings=None,
    persist_settings=None,
) -> bool:
    cursor = await db.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table' AND name = 'english_learning_packs'
        """
    )
    schema_already_existed = await cursor.fetchone() is not None

    from english_corner import ensure_english_corner_tables

    await ensure_english_corner_tables(db)
    if schema_already_existed:
        return False

    if settings is None or persist_settings is None:
        from config import SETTINGS, save_settings

        if settings is None:
            settings = SETTINGS
        if persist_settings is None:
            persist_settings = save_settings

    capability_settings = settings.get("ai_prompt_capabilities")
    existing_capabilities = (
        capability_settings if isinstance(capability_settings, dict) else {}
    )
    if "english_corner_reminder" in existing_capabilities:
        return False

    has_existing_history = await _table_has_rows(db, "conversations")
    if not has_existing_history:
        has_existing_history = await _table_has_rows(db, "chatroom_messages")
    if not has_existing_history:
        return False

    updated_capabilities = dict(existing_capabilities)
    updated_capabilities["english_corner_reminder"] = True
    settings["ai_prompt_capabilities"] = updated_capabilities
    persist_settings(settings)
    return True


async def ensure_sync_events(db):
    # WebSocket 负责低延迟；此表负责设备休眠、断网或重连后的可靠补齐。
    await db.execute("""
        CREATE TABLE IF NOT EXISTS sync_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            entity_type TEXT NOT NULL DEFAULT '',
            entity_id TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL
        )
    """)
    await db.execute("CREATE INDEX IF NOT EXISTS idx_sync_events_created ON sync_events(created_at)")


async def init_db():
    if DB_PATH.with_name(RESTORE_PENDING_DIR).exists():
        raise RuntimeError("数据恢复未完成，已阻止启动。请按《发布、回退与恢复》核对完整副本，勿直接删除恢复标记。")
    async with connect_db(DB_PATH) as db:
        await _require_compatible_reader(db)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                model TEXT NOT NULL DEFAULT 'gemini-3-flash',
                include_group_messages INTEGER NOT NULL DEFAULT 1,
                include_peer_dm INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        try:
            await db.execute("ALTER TABLE conversations ADD COLUMN include_group_messages INTEGER NOT NULL DEFAULT 1")
        except Exception:
            pass
        conv_cols = {row[1] for row in await (await db.execute("PRAGMA table_info(conversations)")).fetchall()}
        if "include_peer_dm" not in conv_cols:
            await db.execute("ALTER TABLE conversations ADD COLUMN include_peer_dm INTEGER NOT NULL DEFAULT 1")
            await db.execute("UPDATE conversations SET include_peer_dm = COALESCE(include_group_messages, 1)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                conv_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL,
                FOREIGN KEY (conv_id) REFERENCES conversations(id) ON DELETE CASCADE
            )
        """)
        await db.execute("PRAGMA foreign_keys = ON")
        try:
            await db.execute("ALTER TABLE messages ADD COLUMN attachments TEXT DEFAULT ''")
        except:
            pass
        try:
            await db.execute("ALTER TABLE messages ADD COLUMN starred INTEGER DEFAULT 0")
        except:
            pass
        for col, defn in [
            ("reasoning_content", "TEXT DEFAULT ''"),
            ("ai_feedback_rating", "TEXT DEFAULT ''"),
            ("ai_feedback_reason", "TEXT DEFAULT ''"),
            ("ai_feedback_created_at", "REAL"),
            ("ai_feedback_updated_at", "REAL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE messages ADD COLUMN {col} {defn}")
            except:
                pass
        # 性能索引
        await db.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv_id ON messages(conv_id, created_at)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at DESC)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_messages_ai_feedback ON messages(ai_feedback_updated_at)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_conversations_updated ON conversations(updated_at DESC)")
        await ensure_message_ingress_dedupe_table(db)
        from rps import ensure_rps_tables
        await ensure_rps_tables(db)
        from app_supervision_ai import ensure_app_supervision_tables
        await ensure_app_supervision_tables(db)
        from lounge_visit_repository import ensure_lounge_visit_tables
        await ensure_lounge_visit_tables(db)
        from autonomy_state import ensure_autonomy_tables, expire_overdue_packets
        await ensure_autonomy_tables(db)
        await expire_overdue_packets(db)
        from autonomy_niches import ensure_autonomy_niche_tables
        await ensure_autonomy_niche_tables(db)
        await _bootstrap_english_corner_schema(db)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                type TEXT DEFAULT 'event',
                created_at REAL NOT NULL,
                source_conv TEXT,
                embedding BLOB
            )
        """)
        # memories 表新增字段（向后兼容迁移）
        for col, defn in [
            ("keywords", "TEXT DEFAULT ''"),
            ("importance", "REAL DEFAULT 0.5"),
            ("source_start_ts", "REAL"),
            ("source_end_ts", "REAL"),
            ("unresolved", "INTEGER DEFAULT 0"),
            ("source_msg_id", "TEXT"),
            ("compression_stage", "INTEGER DEFAULT 0"),
            ("evidence_summary", "TEXT DEFAULT ''"),
            ("evidence_detail_level", "TEXT DEFAULT 'summary'"),
            ("archive_state", "TEXT DEFAULT 'active'"),
            ("archived_at", "REAL"),
            ("period_kind", "TEXT DEFAULT ''"),
            ("period_start_ts", "REAL"),
            ("period_end_ts", "REAL"),
            ("compression_batch_id", "TEXT DEFAULT ''"),
            ("source_memory_ids", "TEXT"),
            ("review_state", "TEXT DEFAULT ''"),
            ("reviewed_at", "REAL"),
            ("thought_edit_times", "TEXT DEFAULT '[]'"),
            ("embedding_model", "TEXT DEFAULT ''"),
            ("superseded_by", "TEXT DEFAULT ''"),
        ]:
            try:
                await db.execute(f"ALTER TABLE memories ADD COLUMN {col} {defn}")
            except:
                pass
        await db.execute("UPDATE memories SET compression_stage=1 WHERE type='seeky_compressed' AND COALESCE(compression_stage,0)=0")
        # 记忆库列表按时间倒序翻页、按下钻取来源会话，此前只有主键索引，
        # 每次翻页都会全表扫描后再排序。索引补齐后按 created_at 倒序直接取。
        await db.execute("CREATE INDEX IF NOT EXISTS idx_memories_created ON memories(created_at DESC)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_memories_source_conv ON memories(source_conv)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_memories_unresolved ON memories(unresolved)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_memories_superseded ON memories(superseded_by)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS daily_memory_compress_reviews (
                id TEXT PRIMARY KEY,
                target TEXT NOT NULL DEFAULT 'both',
                status TEXT NOT NULL DEFAULT 'draft',
                days INTEGER NOT NULL DEFAULT 14,
                cutoff_ts REAL NOT NULL,
                model_main TEXT DEFAULT '',
                model_chatroom TEXT DEFAULT '',
                candidate_count INTEGER NOT NULL DEFAULT 0,
                payload TEXT NOT NULL DEFAULT '{}',
                raw_response TEXT DEFAULT '',
                error TEXT DEFAULT '',
                apply_result TEXT DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                applied_at REAL,
                discarded_at REAL
            )
        """)
        try:
            await db.execute("ALTER TABLE daily_memory_compress_reviews ADD COLUMN target TEXT NOT NULL DEFAULT 'both'")
        except:
            pass
        await db.execute("CREATE INDEX IF NOT EXISTS idx_daily_memory_compress_reviews_created ON daily_memory_compress_reviews(created_at DESC)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS daily_memory_compress_log (
                id TEXT PRIMARY KEY,
                actor TEXT NOT NULL,
                old_ids TEXT DEFAULT '[]',
                new_ids TEXT DEFAULT '[]',
                important_ids TEXT DEFAULT '[]',
                message TEXT DEFAULT '',
                created_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS memory_compression_batches (
                id TEXT PRIMARY KEY,
                target TEXT NOT NULL,
                level TEXT NOT NULL,
                model_key TEXT NOT NULL,
                status TEXT NOT NULL,
                period_start_ts REAL,
                period_end_ts REAL,
                input_count INTEGER DEFAULT 0,
                output_count INTEGER DEFAULT 0,
                error TEXT DEFAULT '',
                created_at REAL NOT NULL,
                completed_at REAL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS memory_compression_batch_inputs (
                batch_id TEXT NOT NULL,
                store TEXT NOT NULL,
                memory_id TEXT NOT NULL,
                PRIMARY KEY (batch_id, store, memory_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS memory_compression_batch_outputs (
                batch_id TEXT NOT NULL,
                store TEXT NOT NULL,
                memory_id TEXT NOT NULL,
                PRIMARY KEY (batch_id, store, memory_id)
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory_compression_inputs_memory "
            "ON memory_compression_batch_inputs(store, memory_id)"
        )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS memory_compression_jobs (
                id TEXT PRIMARY KEY,
                target TEXT NOT NULL,
                level TEXT NOT NULL,
                model_key TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                progress_json TEXT NOT NULL DEFAULT '{}',
                result_json TEXT NOT NULL DEFAULT '{}',
                error TEXT DEFAULT '',
                created_at REAL NOT NULL,
                started_at REAL,
                updated_at REAL NOT NULL,
                completed_at REAL
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory_compression_jobs_target "
            "ON memory_compression_jobs(target, level, created_at DESC)"
        )
        # ── 日程/闹铃表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                trigger_at TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                ended_at REAL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_schedules_status ON schedules(status, trigger_at)")
        # schedules 表新增字段（向后兼容迁移）
        for col, defn in [
            ("origin", "TEXT DEFAULT 'aion'"),        # 'aion' | 'connor'
            ("origin_room_id", "TEXT DEFAULT ''"),     # 创建时所在的群聊/Connor私聊 room_id（空=Aion私聊）
        ]:
            try:
                await db.execute(f"ALTER TABLE schedules ADD COLUMN {col} {defn}")
            except:
                pass
        # ── 快捷备忘录（与长期 AI 记忆隔离） ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS private_memos (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                source TEXT NOT NULL DEFAULT 'app',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_private_memos_status "
            "ON private_memos(status, updated_at DESC)"
        )
        # ── 心语表（保留兼容，不再写入新数据） ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS heart_whispers (
                id TEXT PRIMARY KEY,
                conv_id TEXT,
                msg_id TEXT,
                content TEXT NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_heart_whispers_created ON heart_whispers(created_at DESC)")
        # ── 朋友圈表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS moments (
                id TEXT PRIMARY KEY,
                author TEXT NOT NULL,
                content TEXT NOT NULL,
                attachments TEXT DEFAULT '[]',
                source_conv TEXT,
                source_msg_id TEXT,
                expect_reply INTEGER DEFAULT 0,
                created_at REAL NOT NULL
            )
        """)
        try:
            await db.execute("ALTER TABLE moments ADD COLUMN attachments TEXT DEFAULT '[]'")
        except:
            pass
        await db.execute("CREATE INDEX IF NOT EXISTS idx_moments_created ON moments(created_at DESC)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS moment_comments (
                id TEXT PRIMARY KEY,
                moment_id TEXT NOT NULL,
                author TEXT NOT NULL,
                content TEXT NOT NULL,
                reply_to_id TEXT,
                created_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_moment_comments_moment ON moment_comments(moment_id, created_at)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS moment_reactions (
                id TEXT PRIMARY KEY,
                moment_id TEXT NOT NULL,
                author TEXT NOT NULL,
                type TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE(moment_id, author)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_moment_reactions_moment ON moment_reactions(moment_id)")
        # ── 朋友圈已读锚点 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS moment_read_anchor (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_read_at REAL NOT NULL DEFAULT 0
            )
        """)
        # ── AI 日记本 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS diary_entries (
                id TEXT PRIMARY KEY,
                author TEXT NOT NULL,
                title TEXT DEFAULT '',
                content TEXT NOT NULL,
                mood TEXT DEFAULT '',
                source_type TEXT DEFAULT '',
                source_ref TEXT DEFAULT '',
                source_start_ts REAL,
                source_end_ts REAL,
                created_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_diary_entries_created ON diary_entries(created_at DESC)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_diary_entries_author ON diary_entries(author, created_at DESC)")
        # ── 书籍表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS books (
                book_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                author TEXT DEFAULT '未知作者',
                cover_path TEXT,
                total_chapters INTEGER DEFAULT 0,
                current_chapter INTEGER DEFAULT 0,
                current_paragraph INTEGER DEFAULT 0,
                import_time REAL NOT NULL
            )
        """)
        # ── 书籍章节表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS book_chapters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id TEXT NOT NULL,
                chapter_index INTEGER NOT NULL,
                title TEXT,
                html_content TEXT,
                text_content TEXT,
                paragraphs TEXT,
                char_count INTEGER DEFAULT 0,
                segment_count INTEGER DEFAULT 0,
                segments_meta TEXT DEFAULT '[]',
                FOREIGN KEY (book_id) REFERENCES books(book_id) ON DELETE CASCADE,
                UNIQUE(book_id, chapter_index)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_book_chapters_book ON book_chapters(book_id, chapter_index)")
        # ── 书籍批注表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS book_annotations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id TEXT NOT NULL,
                chapter_index INTEGER NOT NULL,
                segment_index INTEGER NOT NULL,
                annotations TEXT DEFAULT '[]',
                summary TEXT DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL,
                FOREIGN KEY (book_id) REFERENCES books(book_id) ON DELETE CASCADE,
                UNIQUE(book_id, chapter_index, segment_index)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_book_annotations_ch ON book_annotations(book_id, chapter_index)")
        # 迁移：为 book_annotations 添加 annotator 字段（aion/connor）
        try:
            await db.execute("ALTER TABLE book_annotations ADD COLUMN annotator TEXT DEFAULT 'aion'")
        except:
            pass
        # 迁移：去掉旧的 UNIQUE(book_id, chapter_index, segment_index) 约束
        # SQLite 不支持 DROP CONSTRAINT，需要重建表
        try:
            cur = await db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='book_annotations'")
            row = await cur.fetchone()
            if row:
                create_sql = row[0] if isinstance(row, (list, tuple)) else row['sql']
                if 'UNIQUE(book_id,chapter_index,segment_index)' in create_sql.replace(' ', ''):
                    await db.execute("PRAGMA foreign_keys = OFF")
                    await db.commit()
                    await db.execute("ALTER TABLE book_annotations RENAME TO _book_annotations_old")
                    await db.execute("""
                        CREATE TABLE book_annotations (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            book_id TEXT NOT NULL,
                            chapter_index INTEGER NOT NULL,
                            segment_index INTEGER NOT NULL,
                            annotations TEXT DEFAULT '[]',
                            summary TEXT DEFAULT '',
                            created_at REAL NOT NULL,
                            updated_at REAL,
                            annotator TEXT DEFAULT 'aion',
                            FOREIGN KEY (book_id) REFERENCES books(book_id) ON DELETE CASCADE
                        )
                    """)
                    await db.execute("""
                        INSERT INTO book_annotations (id, book_id, chapter_index, segment_index,
                            annotations, summary, created_at, updated_at, annotator)
                        SELECT id, book_id, chapter_index, segment_index,
                            annotations, summary, created_at, updated_at, COALESCE(annotator, 'aion')
                        FROM _book_annotations_old
                    """)
                    await db.execute("DROP TABLE _book_annotations_old")
                    await db.execute("CREATE INDEX IF NOT EXISTS idx_book_annotations_ch ON book_annotations(book_id, chapter_index)")
                    await db.commit()
                    await db.execute("PRAGMA foreign_keys = ON")
        except Exception:
            pass
        await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_book_anno_unique ON book_annotations(book_id, chapter_index, segment_index, annotator)")
        # ── 书籍高亮（用户框选提问）表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS book_highlights (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id TEXT NOT NULL,
                chapter_index INTEGER NOT NULL,
                selected_text TEXT NOT NULL,
                start_p INTEGER NOT NULL,
                start_offset INTEGER NOT NULL,
                end_p INTEGER NOT NULL,
                end_offset INTEGER NOT NULL,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                created_at REAL NOT NULL,
                FOREIGN KEY (book_id) REFERENCES books(book_id) ON DELETE CASCADE
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_book_highlights_ch ON book_highlights(book_id, chapter_index)")
        # 迁移：为 book_highlights 添加 annotator 和 connor_answer 字段
        try:
            await db.execute("ALTER TABLE book_highlights ADD COLUMN annotator TEXT DEFAULT 'aion'")
        except:
            pass
        try:
            await db.execute("ALTER TABLE book_highlights ADD COLUMN connor_answer TEXT DEFAULT ''")
        except:
            pass
        # ── 小剧场对话表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS theater_conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                persona_id TEXT,
                model TEXT NOT NULL DEFAULT 'gemini-3-flash',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_theater_conv_updated ON theater_conversations(updated_at DESC)")
        # 迁移：小剧场挂载的关键词世界书（JSON 数组）及文风预设（'' = 跟随默认，'__none__' = 停用，或 preset_id）
        cur_tc = await db.execute("PRAGMA table_info(theater_conversations)")
        tc_cols = {row[1] for row in await cur_tc.fetchall()}
        if "lorebook_ids" not in tc_cols:
            await db.execute("ALTER TABLE theater_conversations ADD COLUMN lorebook_ids TEXT DEFAULT '[]'")
        if "preset_id" not in tc_cols:
            await db.execute("ALTER TABLE theater_conversations ADD COLUMN preset_id TEXT DEFAULT ''")
        # ── 小剧场消息表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS theater_messages (
                id TEXT PRIMARY KEY,
                conv_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL,
                attachments TEXT DEFAULT '[]',
                reasoning_content TEXT DEFAULT '',
                FOREIGN KEY (conv_id) REFERENCES theater_conversations(id) ON DELETE CASCADE
            )
        """)
        try:
            await db.execute("ALTER TABLE theater_messages ADD COLUMN reasoning_content TEXT DEFAULT ''")
        except:
            pass
        # 迁移：重新生成多版本（swipes）。variants 为空 = 旧消息只有一版，content 永远是当前选中版本
        for col, defn in (("variants", "TEXT DEFAULT ''"), ("variant_index", "INTEGER DEFAULT 0"), ("lore_hits", "TEXT DEFAULT ''")):
            try:
                await db.execute(f"ALTER TABLE theater_messages ADD COLUMN {col} {defn}")
            except:
                pass
        await db.execute("CREATE INDEX IF NOT EXISTS idx_theater_msg_conv ON theater_messages(conv_id, created_at)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS date_sessions (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                summary TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'draft',
                prompt TEXT DEFAULT '',
                outline TEXT DEFAULT '',
                opening TEXT DEFAULT '',
                partner_name TEXT DEFAULT '',
                persona TEXT DEFAULT '',
                model TEXT NOT NULL DEFAULT 'gemini-3-flash',
                ending_trigger TEXT DEFAULT '',
                outline_usage TEXT DEFAULT '{}',
                end_usage TEXT DEFAULT '{}',
                current_background TEXT DEFAULT '背景-客厅',
                current_state TEXT DEFAULT '平静',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                ended_at REAL,
                synced_at REAL,
                synced_target TEXT DEFAULT ''
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_date_sessions_updated ON date_sessions(updated_at DESC)")
        for col_name, ddl in (
            ("prompt", "ALTER TABLE date_sessions ADD COLUMN prompt TEXT DEFAULT ''"),
            ("outline", "ALTER TABLE date_sessions ADD COLUMN outline TEXT DEFAULT ''"),
            ("opening", "ALTER TABLE date_sessions ADD COLUMN opening TEXT DEFAULT ''"),
            ("partner_name", "ALTER TABLE date_sessions ADD COLUMN partner_name TEXT DEFAULT ''"),
            ("outline_usage", "ALTER TABLE date_sessions ADD COLUMN outline_usage TEXT DEFAULT '{}'"),
            ("end_usage", "ALTER TABLE date_sessions ADD COLUMN end_usage TEXT DEFAULT '{}'"),
        ):
            try:
                await db.execute(ddl)
            except:
                pass
        await migrate_schedule_history(db)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS date_messages (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL,
                attachments TEXT DEFAULT '[]',
                FOREIGN KEY (session_id) REFERENCES date_sessions(id) ON DELETE CASCADE
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_date_messages_session ON date_messages(session_id, created_at)")
        # ── 礼物表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS gifts (
                id TEXT PRIMARY KEY,
                image_path TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at REAL NOT NULL,
                status TEXT DEFAULT 'pending',
                received_at REAL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_gifts_status ON gifts(status)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_gifts_created ON gifts(created_at DESC)")
        # gifts 表新增字段（向后兼容迁移）
        try:
            await db.execute("ALTER TABLE gifts ADD COLUMN sender TEXT DEFAULT 'aion'")
        except:
            pass
        # ── 基金持仓表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS fund_holdings (
                id TEXT PRIMARY KEY,
                fund_code TEXT NOT NULL,
                fund_name TEXT DEFAULT '',
                shares REAL DEFAULT 0,
                avg_cost REAL DEFAULT 0,
                total_cost REAL DEFAULT 0,
                warn_down REAL DEFAULT -3.0,
                warn_up REAL DEFAULT 15.0,
                created_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_fund_holdings_code ON fund_holdings(fund_code)")
        # ── 娱乐室日志表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS playground_logs (
                id TEXT PRIMARY KEY,
                server TEXT NOT NULL,
                instruction TEXT NOT NULL,
                events TEXT NOT NULL DEFAULT '[]',
                summary TEXT DEFAULT '',
                created_at REAL NOT NULL
            )
        """)
        try:
            await db.execute("ALTER TABLE playground_logs ADD COLUMN summary TEXT DEFAULT ''")
        except:
            pass
        await db.execute("CREATE INDEX IF NOT EXISTS idx_playground_logs_created ON playground_logs(created_at DESC)")
        # ── 聊天室房间表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chatroom_rooms (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT 'group',
                aion_persona TEXT DEFAULT '',
                connor_persona TEXT DEFAULT '',
                context_minutes INTEGER DEFAULT 30,
                ai_chat_rounds INTEGER DEFAULT 3,
                include_cross_messages INTEGER NOT NULL DEFAULT 1,
                include_peer_dm INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_chatroom_rooms_updated ON chatroom_rooms(updated_at DESC)")
        for col, defn in [
            ("aion_model", "TEXT DEFAULT ''"),
            ("connor_model", "TEXT DEFAULT ''"),
            ("include_cross_messages", "INTEGER NOT NULL DEFAULT 1"),
        ]:
            try:
                await db.execute(f"ALTER TABLE chatroom_rooms ADD COLUMN {col} {defn}")
            except Exception:
                pass
        room_cols = {row[1] for row in await (await db.execute("PRAGMA table_info(chatroom_rooms)")).fetchall()}
        if "include_peer_dm" not in room_cols:
            await db.execute("ALTER TABLE chatroom_rooms ADD COLUMN include_peer_dm INTEGER NOT NULL DEFAULT 1")
            await db.execute("UPDATE chatroom_rooms SET include_peer_dm = COALESCE(include_cross_messages, 1)")
        # ── 聊天室消息表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chatroom_messages (
                id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL,
                sender TEXT NOT NULL,
                content TEXT NOT NULL,
                attachments TEXT DEFAULT '[]',
                created_at REAL NOT NULL,
                FOREIGN KEY (room_id) REFERENCES chatroom_rooms(id) ON DELETE CASCADE
            )
        """)
        for col, defn in [
            ("reasoning_content", "TEXT DEFAULT ''"),
            ("starred", "INTEGER DEFAULT 0"),
            ("ai_feedback_rating", "TEXT DEFAULT ''"),
            ("ai_feedback_reason", "TEXT DEFAULT ''"),
            ("ai_feedback_created_at", "REAL"),
            ("ai_feedback_updated_at", "REAL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE chatroom_messages ADD COLUMN {col} {defn}")
            except:
                pass
        await db.execute("CREATE INDEX IF NOT EXISTS idx_chatroom_msg_room ON chatroom_messages(room_id, created_at)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_chatroom_msg_created ON chatroom_messages(created_at DESC)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_chatroom_ai_feedback ON chatroom_messages(ai_feedback_updated_at)")
        from peer_dm import init_storage as init_peer_dm
        await init_peer_dm(db)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS persona_evolution_runs (
                id TEXT PRIMARY KEY,
                actor TEXT NOT NULL DEFAULT 'main_ai',
                trigger TEXT NOT NULL DEFAULT 'manual',
                status TEXT NOT NULL DEFAULT 'draft',
                model TEXT DEFAULT '',
                window_start_ts REAL NOT NULL,
                window_end_ts REAL NOT NULL,
                window_label TEXT DEFAULT '',
                feedback_count INTEGER NOT NULL DEFAULT 0,
                summary TEXT DEFAULT '',
                patch_json TEXT DEFAULT '{}',
                user_message TEXT DEFAULT '',
                raw_response TEXT DEFAULT '',
                error TEXT DEFAULT '',
                auto_applied INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                applied_at REAL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_persona_evolution_runs_actor_created ON persona_evolution_runs(actor, created_at DESC)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_persona_evolution_runs_window ON persona_evolution_runs(actor, window_start_ts, window_end_ts)")
        for col, defn in [
            ("before_json", "TEXT DEFAULT '{}'"),
            ("after_json", "TEXT DEFAULT '{}'"),
            ("diff_json", "TEXT DEFAULT '[]'"),
            ("feedback_fingerprint", "TEXT DEFAULT ''"),
            ("daily_memory_json", "TEXT DEFAULT '[]'"),
            ("run_kind", "TEXT NOT NULL DEFAULT 'sections'"),
            ("rolled_back_at", "REAL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE persona_evolution_runs ADD COLUMN {col} {defn}")
            except:
                pass
        await db.execute("""
            CREATE TABLE IF NOT EXISTS persona_evolution_items (
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                source TEXT NOT NULL,
                message_id TEXT NOT NULL,
                conv_id TEXT DEFAULT '',
                room_id TEXT DEFAULT '',
                room_title TEXT DEFAULT '',
                speaker TEXT DEFAULT '',
                rating TEXT NOT NULL,
                reason TEXT DEFAULT '',
                message_content TEXT DEFAULT '',
                context_json TEXT DEFAULT '[]',
                message_created_at REAL,
                feedback_updated_at REAL,
                created_at REAL NOT NULL,
                FOREIGN KEY (run_id) REFERENCES persona_evolution_runs(id) ON DELETE CASCADE
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_persona_evolution_items_run ON persona_evolution_items(run_id)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS persona_traits (
                id TEXT PRIMARY KEY,
                actor TEXT NOT NULL,
                text TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'habit',
                status TEXT NOT NULL DEFAULT 'observing',
                evidence_count INTEGER NOT NULL DEFAULT 1,
                evidence_json TEXT NOT NULL DEFAULT '[]',
                last_seen_at REAL NOT NULL,
                confirmed_at REAL,
                retired_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_persona_traits_actor_status ON persona_traits(actor, status, updated_at DESC)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS persona_micro_anchors (
                actor TEXT PRIMARY KEY,
                content TEXT NOT NULL DEFAULT '',
                updated_by TEXT NOT NULL DEFAULT 'manual',
                last_reason TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL,
                version INTEGER NOT NULL DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS persona_micro_anchor_runs (
                id TEXT PRIMARY KEY,
                actor TEXT NOT NULL,
                trigger TEXT NOT NULL DEFAULT 'manual',
                status TEXT NOT NULL DEFAULT 'reviewed',
                model TEXT NOT NULL DEFAULT '',
                window_start_ts REAL NOT NULL,
                window_end_ts REAL NOT NULL,
                window_label TEXT NOT NULL DEFAULT '',
                summary_count INTEGER NOT NULL DEFAULT 0,
                feedback_count INTEGER NOT NULL DEFAULT 0,
                before_content TEXT NOT NULL DEFAULT '',
                after_content TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                user_message TEXT NOT NULL DEFAULT '',
                raw_response TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                input_fingerprint TEXT NOT NULL DEFAULT '',
                before_version INTEGER,
                after_version INTEGER,
                created_at REAL NOT NULL,
                rolled_back_at REAL
            )
        """)
        from persona_micro_anchor import ensure_persona_micro_anchor_tables
        await ensure_persona_micro_anchor_tables(db)
        # ── 聊天室记忆表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chatroom_memories (
                id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL,
                scope TEXT DEFAULT 'group',
                content TEXT NOT NULL,
                keywords TEXT DEFAULT '',
                importance REAL DEFAULT 0.5,
                embedding BLOB,
                source_start_ts REAL,
                source_end_ts REAL,
                created_at REAL NOT NULL,
                unresolved INTEGER DEFAULT 0
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_chatroom_mem_room ON chatroom_memories(room_id, created_at)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_chatroom_mem_scope ON chatroom_memories(scope)")
        from memory_observability import init_recall_stats

        await init_recall_stats(db)
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN source_msg_id TEXT")
        except:
            pass
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN memory_kind TEXT DEFAULT 'long_term'")
        except:
            pass
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN compression_stage INTEGER DEFAULT 0")
        except:
            pass
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN evidence_summary TEXT DEFAULT ''")
        except:
            pass
        try:
            await db.execute("ALTER TABLE chatroom_memories ADD COLUMN evidence_detail_level TEXT DEFAULT 'summary'")
        except:
            pass
        for col, defn in [
            ("archive_state", "TEXT DEFAULT 'active'"),
            ("archived_at", "REAL"),
            ("period_kind", "TEXT DEFAULT ''"),
            ("period_start_ts", "REAL"),
            ("period_end_ts", "REAL"),
            ("compression_batch_id", "TEXT DEFAULT ''"),
            ("source_memory_ids", "TEXT"),
            ("review_state", "TEXT DEFAULT ''"),
            ("reviewed_at", "REAL"),
            ("thought_edit_times", "TEXT DEFAULT '[]'"),
            ("embedding_model", "TEXT DEFAULT ''"),
            ("superseded_by", "TEXT DEFAULT ''"),
        ]:
            try:
                await db.execute(f"ALTER TABLE chatroom_memories ADD COLUMN {col} {defn}")
            except:
                pass
        await db.execute("CREATE INDEX IF NOT EXISTS idx_chatroom_mem_superseded ON chatroom_memories(superseded_by)")
        await db.execute(
            "UPDATE chatroom_memories SET memory_kind='daily' "
            "WHERE (memory_kind IS NULL OR memory_kind='' OR memory_kind='long_term') "
            "AND source_start_ts IS NOT NULL AND source_end_ts IS NOT NULL "
            "AND (source_msg_id IS NULL OR TRIM(source_msg_id)='') "
            "AND COALESCE(review_state,'')=''"
        )
        # ── 聊天室总结锚点表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS idle_events (
                id TEXT PRIMARY KEY,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                title TEXT NOT NULL,
                detail TEXT DEFAULT '',
                target_type TEXT DEFAULT '',
                target_id TEXT DEFAULT '',
                result_type TEXT DEFAULT '',
                result_id TEXT DEFAULT '',
                metadata TEXT DEFAULT '{}',
                created_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_idle_events_created ON idle_events(created_at DESC)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_idle_events_actor ON idle_events(actor, created_at DESC)")
        from autonomy_niches import backfill_album_niche_cards
        await backfill_album_niche_cards(db)
        # 鈹€鈹€ 许愿池 鈹€鈹€
        await db.execute("""
            CREATE TABLE IF NOT EXISTS wishes (
                id TEXT PRIMARY KEY,
                author TEXT NOT NULL,
                author_name TEXT DEFAULT '',
                content TEXT NOT NULL,
                category TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                visibility TEXT DEFAULT 'shared',
                origin TEXT DEFAULT 'manual',
                source_type TEXT DEFAULT '',
                source_ref TEXT DEFAULT '',
                source_start_ts REAL,
                source_end_ts REAL,
                pulled_count INTEGER NOT NULL DEFAULT 0,
                last_pulled_at REAL,
                fulfilled_at REAL,
                released_at REAL,
                last_mentioned_at REAL,
                metadata TEXT DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        for col, defn in [
            ("author_name", "TEXT DEFAULT ''"),
            ("category", "TEXT DEFAULT ''"),
            ("visibility", "TEXT DEFAULT 'shared'"),
            ("origin", "TEXT DEFAULT 'manual'"),
            ("source_type", "TEXT DEFAULT ''"),
            ("source_ref", "TEXT DEFAULT ''"),
            ("source_start_ts", "REAL"),
            ("source_end_ts", "REAL"),
            ("pulled_count", "INTEGER NOT NULL DEFAULT 0"),
            ("last_pulled_at", "REAL"),
            ("fulfilled_at", "REAL"),
            ("released_at", "REAL"),
            ("last_mentioned_at", "REAL"),
            ("metadata", "TEXT DEFAULT '{}'"),
            ("updated_at", "REAL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE wishes ADD COLUMN {col} {defn}")
            except:
                pass
        await db.execute("CREATE INDEX IF NOT EXISTS idx_wishes_status ON wishes(status, created_at DESC)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_wishes_author_status ON wishes(author, status, created_at DESC)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_wishes_pulled ON wishes(last_pulled_at)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chatroom_digest_anchors (
                room_id TEXT PRIMARY KEY,
                anchor_ts REAL NOT NULL DEFAULT 0
            )
        """)
        # ── 活动轨迹表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS life_trajectory (
                id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_life_trajectory_created ON life_trajectory(created_at DESC)")
        # ── 记账与生理期表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS bookkeeping (
                id TEXT PRIMARY KEY,
                record_type TEXT NOT NULL,
                amount REAL DEFAULT 0,
                description TEXT DEFAULT '',
                created_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_bookkeeping_created ON bookkeeping(created_at DESC)")
        # ── 健康数据表 ──
        await db.execute("""
            CREATE TABLE IF NOT EXISTS health_ring_latest (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                device_name TEXT DEFAULT '',
                heart_rate INTEGER,
                systolic_bp INTEGER,
                diastolic_bp INTEGER,
                spo2 INTEGER,
                hrv REAL,
                measured_at REAL,
                sleep_start_at REAL,
                sleep_end_at REAL,
                sleep_total_min INTEGER,
                sleep_deep_min INTEGER,
                sleep_light_min INTEGER,
                sleep_rem_min INTEGER,
                sleep_wake_min INTEGER,
                sleep_wake_count INTEGER,
                raw_json TEXT DEFAULT '',
                synced_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS health_ring_heart_rates (
                id TEXT PRIMARY KEY,
                device_name TEXT DEFAULT '',
                heart_rate INTEGER NOT NULL,
                measured_at REAL NOT NULL,
                source TEXT DEFAULT '',
                raw_json TEXT DEFAULT '',
                created_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_health_ring_heart_rates_measured ON health_ring_heart_rates(measured_at DESC)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS health_miband_activity (
                source TEXT NOT NULL,
                measured_at REAL NOT NULL,
                device_name TEXT DEFAULT '',
                raw_kind INTEGER NOT NULL DEFAULT 0,
                intensity INTEGER NOT NULL DEFAULT 0,
                steps INTEGER NOT NULL DEFAULT 0,
                heart_rate INTEGER NOT NULL DEFAULT 0,
                unknown_value INTEGER NOT NULL DEFAULT 0,
                sleep_value INTEGER NOT NULL DEFAULT 0,
                deep_sleep_value INTEGER NOT NULL DEFAULT 0,
                rem_sleep_value INTEGER NOT NULL DEFAULT 0,
                sleep_stage TEXT DEFAULT '',
                synced_at REAL NOT NULL,
                PRIMARY KEY (source, measured_at)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_health_miband_activity_measured ON health_miband_activity(measured_at DESC)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS health_miband_commands (
                id TEXT PRIMARY KEY,
                pattern TEXT NOT NULL CHECK (pattern IN ('single','call')),
                source_type TEXT NOT NULL DEFAULT '',
                source_id TEXT NOT NULL DEFAULT '',
                source_msg_id TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                sender_name TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                acknowledged_at REAL
            )
        """)
        for col, definition in [
            ("note", "TEXT NOT NULL DEFAULT ''"),
            ("sender_name", "TEXT NOT NULL DEFAULT ''"),
        ]:
            try:
                await db.execute(
                    f"ALTER TABLE health_miband_commands ADD COLUMN {col} {definition}"
                )
            except Exception:
                pass
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_health_miband_commands_pending "
            "ON health_miband_commands(acknowledged_at, expires_at, created_at)"
        )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS health_heart_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                sleep_low_max INTEGER NOT NULL DEFAULT 65,
                normal_min INTEGER NOT NULL DEFAULT 70,
                normal_max INTEGER NOT NULL DEFAULT 95,
                elevated_min INTEGER NOT NULL DEFAULT 96,
                exercise_min INTEGER NOT NULL DEFAULT 100,
                attention_low INTEGER NOT NULL DEFAULT 45,
                attention_high INTEGER NOT NULL DEFAULT 135,
                large_delta INTEGER NOT NULL DEFAULT 25,
                night_start_hour INTEGER NOT NULL DEFAULT 0,
                night_end_hour INTEGER NOT NULL DEFAULT 6,
                stale_minutes INTEGER NOT NULL DEFAULT 30,
                updated_at REAL NOT NULL DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS health_heart_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                current_category TEXT DEFAULT '',
                last_heart_rate INTEGER,
                last_measured_at REAL,
                sleep_candidate_since REAL,
                high_candidate_since REAL,
                last_event_type TEXT DEFAULT '',
                last_event_at REAL,
                updated_at REAL NOT NULL DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS health_heart_events (
                id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'info',
                heart_rate INTEGER NOT NULL,
                previous_heart_rate INTEGER,
                delta INTEGER,
                category TEXT DEFAULT '',
                previous_category TEXT DEFAULT '',
                measured_at REAL NOT NULL,
                summary TEXT NOT NULL,
                details_json TEXT DEFAULT '{}',
                created_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_health_heart_events_created ON health_heart_events(created_at DESC)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_health_heart_events_measured ON health_heart_events(measured_at DESC)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS health_weight_entries (
                date TEXT PRIMARY KEY,
                weight_kg REAL NOT NULL,
                note TEXT DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_health_weight_date ON health_weight_entries(date DESC)")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS health_period_entries (
                id TEXT PRIMARY KEY,
                start_date TEXT NOT NULL,
                end_date TEXT DEFAULT '',
                flow TEXT DEFAULT '',
                symptoms TEXT DEFAULT '',
                note TEXT DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_health_period_start ON health_period_entries(start_date DESC)")
        # ── 跨端增量同步事件 ──
        await ensure_sync_events(db)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS runtime_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        await _recover_lounge_runtime_state(db)
        from music_presence import ensure_music_presence_schema
        await ensure_music_presence_schema(db)
        from rooms import ensure_rooms_schema
        await ensure_rooms_schema(db)
        from window_toc import ensure_window_toc_schema
        await ensure_window_toc_schema(db)
        from chatroom_image_retry import init_storage as init_image_retries
        await init_image_retries(db)
        await _ensure_memory_governance_schema(db)
        await ensure_memory_topics_schema(db)
        from persona_lab_core import ensure_persona_lab_schema
        await ensure_persona_lab_schema(db)
        try:
            from cellar import ensure_cellar_tables
            await ensure_cellar_tables(db)
        except Exception as exc:
            print(f"[cellar] schema init skipped: {type(exc).__name__}", flush=True)
        await db.commit()
        import scene_migration
        result = await scene_migration.migrate(db)
        if result["status"] == "halted":
            # 有异常房时不写任何成员，所有聊天室按“成员未知”拒绝；私聊不受影响。
            print(f"[db] 聊天室成员回填已停止，差异：{result['anomalies']}", flush=True)
        await _stamp_schema_version(db)


async def ensure_memory_topics_schema(db) -> None:
    """主题记忆整理与个人思想演化图谱共享基础设施（5 张独立新表，不改动老表）。"""
    await db.execute("""
        CREATE TABLE IF NOT EXISTS memory_topics (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            mode TEXT NOT NULL DEFAULT 'collection',
            scope_mode TEXT NOT NULL DEFAULT 'shared_per_store',
            description TEXT NOT NULL DEFAULT '',
            compression_enabled INTEGER NOT NULL DEFAULT 1,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS memory_topic_cards (
            id TEXT PRIMARY KEY,
            topic_id TEXT NOT NULL,
            store TEXT NOT NULL,
            volume_index INTEGER NOT NULL DEFAULT 1,
            version INTEGER NOT NULL DEFAULT 1,
            title TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',
            keywords_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'active',
            embedding BLOB,
            embedding_model TEXT NOT NULL DEFAULT '',
            allow_recall INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    card_cols = {
        row[1]
        for row in await (await db.execute("PRAGMA table_info(memory_topic_cards)")).fetchall()
    }
    if card_cols and "version" not in card_cols:
        await db.execute("ALTER TABLE memory_topic_cards ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_topic_cards_lookup "
        "ON memory_topic_cards(topic_id, store, status, volume_index)"
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS memory_thought_nodes (
            id TEXT PRIMARY KEY,
            topic_id TEXT NOT NULL,
            origin_store TEXT NOT NULL,
            author_role TEXT NOT NULL DEFAULT 'user',
            viewpoint_date TEXT NOT NULL DEFAULT '',
            stance_title TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            keywords_json TEXT NOT NULL DEFAULT '[]',
            source_kind TEXT NOT NULL DEFAULT 'memory_card',
            external_ref TEXT NOT NULL DEFAULT '',
            allow_main INTEGER NOT NULL DEFAULT 0,
            allow_chatroom INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            embedding BLOB,
            embedding_model TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_thought_nodes_topic "
        "ON memory_thought_nodes(topic_id, status, created_at)"
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS memory_thought_edges (
            id TEXT PRIMARY KEY,
            topic_id TEXT NOT NULL,
            from_node_id TEXT NOT NULL,
            to_node_id TEXT NOT NULL,
            relation TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            evidence_ref TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'suggested',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_thought_edges_uniq "
        "ON memory_thought_edges(from_node_id, to_node_id, relation)"
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS memory_topic_links (
            id TEXT PRIMARY KEY,
            topic_id TEXT NOT NULL,
            target_kind TEXT NOT NULL,
            target_id TEXT NOT NULL,
            source_store TEXT NOT NULL,
            source_type TEXT NOT NULL DEFAULT 'memory',
            source_id TEXT NOT NULL,
            source_status TEXT NOT NULL DEFAULT 'valid',
            excerpt TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_topic_links_target "
        "ON memory_topic_links(target_kind, target_id, status)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_topic_links_source "
        "ON memory_topic_links(source_store, source_type, source_id, status)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_topic_links_topic_store "
        "ON memory_topic_links(topic_id, source_store, target_kind, status)"
    )
    scan_mark_uniq = await (await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_memory_topic_links_scan_mark_uniq'"
    )).fetchone()
    if not scan_mark_uniq:
        await db.execute(
            "DELETE FROM memory_topic_links "
            "WHERE target_kind='scan_mark' AND status='active' "
            "AND rowid NOT IN ("
            "  SELECT MIN(rowid) FROM memory_topic_links "
            "  WHERE target_kind='scan_mark' AND status='active' "
            "  GROUP BY topic_id, source_store, source_id"
            ")"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_topic_links_scan_mark_uniq "
            "ON memory_topic_links(topic_id, source_store, source_id) "
            "WHERE target_kind='scan_mark' AND status='active'"
        )


async def _ensure_memory_governance_schema(db) -> None:
    """记忆索引代际、向量缺口审计与原生 FTS5 同步基础设施。"""
    await db.execute("""
        CREATE TABLE IF NOT EXISTS memory_index_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS memory_index_generations (
            key TEXT PRIMARY KEY,
            gen INTEGER NOT NULL DEFAULT 0
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS memory_pending_vectors (
            store TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            reason TEXT DEFAULT '',
            retry_count INTEGER NOT NULL DEFAULT 0,
            last_attempt_at REAL NOT NULL,
            PRIMARY KEY (store, memory_id)
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS memory_fts_dirty (
            source_table TEXT NOT NULL,
            row_id TEXT NOT NULL,
            op TEXT NOT NULL,
            updated_at REAL NOT NULL,
            dirty_seq INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (source_table, row_id)
        )
    """)
    dirty_cols = {
        row[1]
        for row in await (await db.execute("PRAGMA table_info(memory_fts_dirty)")).fetchall()
    }
    if dirty_cols and "dirty_seq" not in dirty_cols:
        await db.execute("ALTER TABLE memory_fts_dirty ADD COLUMN dirty_seq INTEGER NOT NULL DEFAULT 0")
    await db.execute(
        "INSERT OR IGNORE INTO memory_index_generations(key, gen) "
        "SELECT 'fts_dirty_seq', COALESCE(MAX(dirty_seq), 0) FROM memory_fts_dirty"
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS memory_fts_docmap (
            source_table TEXT NOT NULL,
            row_id TEXT NOT NULL,
            fts_rowid INTEGER NOT NULL,
            PRIMARY KEY (source_table, row_id)
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_fts_docmap_fts ON memory_fts_docmap(source_table, fts_rowid)"
    )

    try:
        await db.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts_messages USING fts5(
                source_kind UNINDEXED,
                raw_id UNINDEXED,
                window_id UNINDEXED,
                speaker UNINDEXED,
                body
            )
        """)
        await db.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts_records USING fts5(
                store UNINDEXED,
                memory_id UNINDEXED,
                body
            )
        """)
    except Exception:
        pass

    triggers = [
        ("trg_memories_insert", """
        CREATE TRIGGER trg_memories_insert AFTER INSERT ON memories
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('main', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            VALUES (
                'memories',
                COALESCE(NEW.id, '__rowid:' || NEW.rowid),
                'upsert',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            )
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='upsert', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
        ("trg_memories_gen_update", """
        CREATE TRIGGER trg_memories_gen_update AFTER UPDATE ON memories
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('main', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
        END
        """),
        ("trg_memories_fts_update", """
        CREATE TRIGGER trg_memories_fts_update AFTER UPDATE ON memories
        WHEN OLD.content IS NOT NEW.content
          OR COALESCE(OLD.keywords,'') IS NOT COALESCE(NEW.keywords,'')
          OR COALESCE(OLD.archive_state,'active') IS NOT COALESCE(NEW.archive_state,'active')
          OR OLD.source_start_ts IS NOT NEW.source_start_ts
          OR OLD.source_end_ts IS NOT NEW.source_end_ts
          OR OLD.created_at IS NOT NEW.created_at
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            VALUES (
                'memories',
                COALESCE(NEW.id, '__rowid:' || NEW.rowid),
                'upsert',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            )
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='upsert', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
        ("trg_memories_delete", """
        CREATE TRIGGER trg_memories_delete AFTER DELETE ON memories
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('main', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            VALUES (
                'memories',
                COALESCE(OLD.id, '__rowid:' || OLD.rowid),
                'delete',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            )
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='delete', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
        ("trg_chatroom_memories_insert", """
        CREATE TRIGGER trg_chatroom_memories_insert AFTER INSERT ON chatroom_memories
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('chatroom', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            VALUES (
                'chatroom_memories',
                COALESCE(NEW.id, '__rowid:' || NEW.rowid),
                'upsert',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            )
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='upsert', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
        ("trg_chatroom_memories_gen_update", """
        CREATE TRIGGER trg_chatroom_memories_gen_update AFTER UPDATE ON chatroom_memories
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('chatroom', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
        END
        """),
        ("trg_chatroom_memories_fts_update", """
        CREATE TRIGGER trg_chatroom_memories_fts_update AFTER UPDATE ON chatroom_memories
        WHEN OLD.content IS NOT NEW.content
          OR COALESCE(OLD.keywords,'') IS NOT COALESCE(NEW.keywords,'')
          OR COALESCE(OLD.archive_state,'active') IS NOT COALESCE(NEW.archive_state,'active')
          OR COALESCE(OLD.scope,'') IS NOT COALESCE(NEW.scope,'')
          OR OLD.source_start_ts IS NOT NEW.source_start_ts
          OR OLD.source_end_ts IS NOT NEW.source_end_ts
          OR OLD.created_at IS NOT NEW.created_at
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            VALUES (
                'chatroom_memories',
                COALESCE(NEW.id, '__rowid:' || NEW.rowid),
                'upsert',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            )
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='upsert', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
        ("trg_chatroom_memories_delete", """
        CREATE TRIGGER trg_chatroom_memories_delete AFTER DELETE ON chatroom_memories
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('chatroom', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            VALUES (
                'chatroom_memories',
                COALESCE(OLD.id, '__rowid:' || OLD.rowid),
                'delete',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            )
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='delete', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
        ("trg_messages_fts_insert", """
        CREATE TRIGGER trg_messages_fts_insert AFTER INSERT ON messages
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            VALUES (
                'messages',
                COALESCE(NEW.id, '__rowid:' || NEW.rowid),
                'upsert',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            )
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='upsert', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
        ("trg_messages_fts_update", """
        CREATE TRIGGER trg_messages_fts_update AFTER UPDATE OF content, created_at ON messages
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            VALUES (
                'messages',
                COALESCE(NEW.id, '__rowid:' || NEW.rowid),
                'upsert',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            )
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='upsert', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
        ("trg_messages_fts_delete", """
        CREATE TRIGGER trg_messages_fts_delete AFTER DELETE ON messages
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            VALUES (
                'messages',
                COALESCE(OLD.id, '__rowid:' || OLD.rowid),
                'delete',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            )
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='delete', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
        ("trg_conversations_fts_delete", """
        CREATE TRIGGER trg_conversations_fts_delete BEFORE DELETE ON conversations
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            SELECT
                'messages',
                COALESCE(id, '__rowid:' || rowid),
                'delete',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            FROM messages WHERE conv_id = OLD.id
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='delete', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
        ("trg_chatroom_messages_fts_insert", """
        CREATE TRIGGER trg_chatroom_messages_fts_insert AFTER INSERT ON chatroom_messages
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            VALUES (
                'chatroom_messages',
                COALESCE(NEW.id, '__rowid:' || NEW.rowid),
                'upsert',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            )
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='upsert', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
        ("trg_chatroom_messages_fts_update", """
        CREATE TRIGGER trg_chatroom_messages_fts_update AFTER UPDATE OF content, created_at ON chatroom_messages
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            VALUES (
                'chatroom_messages',
                COALESCE(NEW.id, '__rowid:' || NEW.rowid),
                'upsert',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            )
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='upsert', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
        ("trg_chatroom_messages_fts_delete", """
        CREATE TRIGGER trg_chatroom_messages_fts_delete AFTER DELETE ON chatroom_messages
        BEGIN
            INSERT INTO memory_index_generations(key, gen) VALUES ('fts_dirty_seq', 1)
            ON CONFLICT(key) DO UPDATE SET gen = gen + 1;
            INSERT INTO memory_fts_dirty(source_table, row_id, op, updated_at, dirty_seq)
            VALUES (
                'chatroom_messages',
                COALESCE(OLD.id, '__rowid:' || OLD.rowid),
                'delete',
                CAST(strftime('%s','now') AS REAL),
                (SELECT gen FROM memory_index_generations WHERE key='fts_dirty_seq')
            )
            ON CONFLICT(source_table, row_id) DO UPDATE SET op='delete', updated_at=excluded.updated_at, dirty_seq=excluded.dirty_seq;
        END
        """),
    ]
    for name, ddl in triggers:
        await db.execute(f"DROP TRIGGER IF EXISTS {name}")
        await db.execute(ddl)


def get_db():
    # 显式传本模块的 DB_PATH，测试里 patch database.DB_PATH 才会生效。
    return connect_db(DB_PATH)
