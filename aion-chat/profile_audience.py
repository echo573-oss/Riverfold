"""按原始消息发生时的受众划分近期生活，不从摘要正文或模型输出猜收件人。"""
import resident_scenes as scenes
import residents

AION = 'aion'
CONNOR = 'connor'
GROUP = 'group'
AUDIENCES = (AION, CONNOR, GROUP)


def chat_lane(room_type, aion_in, connor_in, outsider_in):
    """聊天室消息按写下时在场的成员归入受众：原两人都在且没有别人才是共享群聊；只一位在场就只归
    这一位；有主人与原两人之外的成员在场的不进画像。Lumi 单聊归 Lumi。"""
    if outsider_in:
        return None
    if room_type == scenes.DIRECT:
        return CONNOR if connor_in else None
    if room_type != scenes.GROUP:
        return None
    if aion_in and connor_in:
        return GROUP
    return AION if aion_in else CONNOR if connor_in else None


def record_audience(record, sources):
    """有缺失、混合或无法确认的来源时，不自动发送。"""
    if not record or record.get('audience_unverified'):
        return None
    ids = record.get('sources') or []
    if not isinstance(ids, list) or any(not isinstance(s, str) for s in ids):
        return None
    lanes = {sources.get(s) for s in ids if s != 'manual'}
    if len(lanes) != 1 or None in lanes:
        return None
    lane = next(iter(lanes))
    return lane if record.get('verified_audience', lane) == lane else None


def document_source_ids(document):
    records = [*document['entries'].values(), document.get('current_state') or {}]
    return {s for record in records if not record.get('deleted')
            for s in (record.get('sources') or []) if isinstance(s, str)}


async def source_audiences(db, source_ids, *, user_only=True):
    """确认消息实际存在；聊天室消息按写下时在场的成员归入受众（见 chat_lane）。"""
    ids = {'private': set(), 'chatroom': set()}
    for sid in source_ids:
        scope, _, mid = sid.partition(':')
        if scope in ids and mid:
            ids[scope].add(mid)
    result = {}
    # 成员表还没建的旧库：每个房间都是默认名单（原两人在场、没有别人）。
    presence = (f'{scenes.present_sql(residents.PRIMARY)},{scenes.present_sql(residents.COMPANION)},'
                f'{scenes.outsider_present_sql()}' if await scenes.has_members(db) else '1,1,0')
    msg_has_att = "attachments" in {
        r[1] for r in await (await db.execute("PRAGMA table_info(messages)")).fetchall()
    }
    cr_has_att = "attachments" in {
        r[1] for r in await (await db.execute("PRAGMA table_info(chatroom_messages)")).fetchall()
    }
    for scope, values in ids.items():
        mids = sorted(values)
        for start in range(0, len(mids), 400):
            chunk = mids[start:start+400]
            placeholders = ','.join('?' for _ in chunk)
            if scope == 'private':
                if user_only:
                    clause = " AND role='user'"
                elif msg_has_att:
                    clause = " AND (role IN ('user','assistant') OR (role='system' AND (attachments LIKE '%\"cellar_session_open\"%' OR attachments LIKE '%\"cellar_session_close\"%')))"
                else:
                    clause = " AND role IN ('user','assistant')"
                sql = f'SELECT id FROM messages WHERE id IN ({placeholders})' + clause
            else:
                if user_only:
                    clause = " AND m.sender='user'"
                elif cr_has_att:
                    clause = " AND (m.sender IN ('user','aion','connor') OR (m.sender='system' AND (m.attachments LIKE '%\"cellar_session_open\"%' OR m.attachments LIKE '%\"cellar_session_close\"%')))"
                else:
                    clause = " AND m.sender IN ('user','aion','connor')"
                sql = (f'SELECT m.id,r.type,{presence} '
                       'FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id '
                       f'WHERE m.id IN ({placeholders})' + clause)
            for row in await (await db.execute(sql, chunk)).fetchall():
                lane = AION if scope == 'private' else chat_lane(*row[1:5])
                if lane:
                    result[f'{scope}:{row[0]}'] = lane
    return result


def view_for(document, sources, lanes):
    lanes = set(lanes).intersection(AUDIENCES)
    return {**document, 'entries': {key: value for key, value in document['entries'].items()
                                    if record_audience(value, sources) in lanes},
            'current_state': (document.get('current_state')
                              if record_audience(document.get('current_state'), sources) in lanes else None)}
