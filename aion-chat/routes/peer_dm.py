"""双人对话的邀请和只读窗口。

正式允许桌面与手机端发起岚与 Lumi 双人交流（与不知归酒窖对饮入口保持一致），
统一沿用全站访问认证中间件及原有的开门/闭门隐私与并发防重约束。
"""

from fastapi import APIRouter, HTTPException, Query, Response

from peer_dm import list_exchanges, start_exchange

router = APIRouter(prefix="/peer-dm")


@router.get("")
async def list_peer_dm(response: Response, before: float | None = Query(None, gt=0)):
    response.headers["Cache-Control"] = "no-store"
    return await list_exchanges(before)


@router.post("", status_code=202)
async def invite_peer_dm():
    exchange_id = await start_exchange()
    if exchange_id is None:
        raise HTTPException(409, "他们正在聊，等这次聊完再邀请吧。")
    return {"id": exchange_id}
