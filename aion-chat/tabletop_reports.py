"""One public summary per closed table; hidden cards and dice stay at the table."""
import resident_scenes as scenes
import tabletop


async def last_active_group():
    """战报落到最近有主人发言的群聊；有其他居民的房间不接（钱包与牌局结果是生活内容）。"""
    from database import get_db
    async with get_db() as db:
        life = await scenes.life_room_filter(db)
        cur = await db.execute(f"""
            SELECT r.id FROM chatroom_rooms r JOIN chatroom_messages m ON m.room_id=r.id
            WHERE r.type='group' AND m.sender='user' AND r.id NOT GLOB 'billiards_*' AND {life}
            ORDER BY m.created_at DESC LIMIT 1
        """)
        row = await cur.fetchone()
        if not row:
            cur = await db.execute("SELECT r.id FROM chatroom_rooms r WHERE r.type='group' AND r.id NOT GLOB 'billiards_*' "
                                   f"AND {life} ORDER BY r.updated_at DESC LIMIT 1")
            row = await cur.fetchone()
        return {'type': 'chatroom', 'id': row[0]} if row else None


def result_card(state, names):
    wallet = state.get('wallet')
    title = tabletop.KINDS[state['kind']]
    dice = state['kind'] == 'liars-dice'
    rounds = len(state.get('rounds', [])) or state['round']
    unit = '轮' if dice else '手'
    outcome = f"{state.get('end_reason') or '已收桌'} · 共完成 {rounds} {unit}"
    lines, rows = [], []
    for p in state['players']:
        if wallet:
            net = wallet['net'][p]
            returned = wallet['returned'].get(p, 0)
            lines.append(f'{names[p]}：本场 {net / 100:+.2f} 元 · 收桌余额 {returned / 100:.2f} 元')
            rows.append(dict(actor=p, name=names[p], delta=net, net=f'{net / 100:+.2f} 元', balance=f'{returned / 100:.2f} 元'))
        elif dice and 'dice_net' not in state:
            lines.append(f'{names[p]}：剩余 {state["counts"][p]} 颗骰子' + (' · 本场赢家' if state.get('winner') == p else ''))
            rows.append(dict(actor=p, name=names[p], delta=None, net='—', balance=f'{state["counts"][p]} 颗', won=state.get('winner') == p))
        elif dice:
            lines.append(f'{names[p]}：本场 {state.get("dice_net", {}).get(p, 0):+d} 分')
            net = state['dice_net'].get(p, 0)
            rows.append(dict(actor=p, name=names[p], delta=net, net=f'{net:+d} 分', balance='—'))
        elif 'starting_stacks' not in state:
            lines.append(f'{names[p]}：剩余 {state["stacks"][p]} 筹码（旧局未记录起始筹码）')
            rows.append(dict(actor=p, name=names[p], delta=None, net='未记录', balance=f'{state["stacks"][p]} 筹码'))
        else:
            net = state['stacks'][p] - state['starting_stacks'][p]
            lines.append(f'{names[p]}：本场 {net:+d} 筹码 · 剩余 {state["stacks"][p]}')
            rows.append(dict(actor=p, name=names[p], delta=net, net=f'{net:+d} 筹码', balance=f'{state["stacks"][p]} 筹码'))
    note = '免费练习 · 不变动钱包'
    if wallet:
        note = ('约定已取消，伴侣带入金额已全额退回。' if wallet['status'] == 'refunded'
                else '结算金额已从钱包自动扣除')
    card = dict(type='table_game_result', scope='table', title=title, round=state['round'],
                rounds_completed=rounds, outcome=outcome, lines=lines, note=note, rows=rows,
                balanceLabel='收桌余额' if wallet else '剩余骰子' if dice and 'dice_net' not in state else '剩余筹码' if not dice else '—')
    content = f'【{title} · 本场收桌结算】\n{outcome}\n' + '\n'.join(lines) + '\n' + note
    return content, [card, {'type': 'system_model_context'}]
