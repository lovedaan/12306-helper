"""余票查询 / 中转查询 / 站名搜索 API"""
from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.auth import get_current_user
from app.models.models import User
from app.services.login_service import login_service
from app.services.query_service import (
    SEAT_KEY_LABELS,
    parse_interline_item,
    query_trains,
)
from app.services.railway_client import RailwayError

router = APIRouter(prefix="/trains", tags=["trains"])


@router.get("/stations/search")
async def search_stations(keyword: str = "", limit: int = 20, user: User = Depends(get_current_user)):
    client = login_service.get_client()
    if not client.station_list:
        await client.load_stations()
    return {"success": True, "data": client.search_stations(keyword, limit)}


@router.get("/seats")
async def seat_labels(user: User = Depends(get_current_user)):
    """席别 key → 展示名映射（key 与查询结果的 seats 字典对齐）"""
    return {"success": True, "data": SEAT_KEY_LABELS}


@router.get("/query")
async def query_tickets(
    from_station: str = Query(..., description="出发站（站名或电报码）"),
    to_station: str = Query(..., description="到达站"),
    train_date: str = Query(..., description="日期 YYYY-MM-DD"),
    only_can_buy: bool = False,
    only_has_ticket: bool = False,
    user: User = Depends(get_current_user),
):
    client = login_service.get_client()
    if not client.station_list:
        try:
            await client.load_stations()
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"加载站名数据失败: {e}")
    try:
        trains = await query_trains(
            client, train_date, from_station, to_station,
            only_can_buy=only_can_buy, only_has_ticket=only_has_ticket,
        )
    except RailwayError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查询失败: {e}")
    return {
        "success": True,
        "data": [t.to_dict() for t in trains],
    }


@router.get("/transfer")
async def query_transfer(
    from_station: str = Query(..., description="出发站（站名或电报码）"),
    to_station: str = Query(..., description="到达站"),
    train_date: str = Query(..., description="日期 YYYY-MM-DD"),
    user: User = Depends(get_current_user),
):
    """中转换乘查询（官方 lcquery 接口）"""
    client = login_service.get_client()
    if not client.station_list:
        try:
            await client.load_stations()
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"加载站名数据失败: {e}")
    try:
        from_code = client.resolve_station_code(from_station)
        to_code = client.resolve_station_code(to_station)
        items = await client.query_transfers(train_date, from_code, to_code)
    except RailwayError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"中转查询失败: {e}")
    return {"success": True, "data": [parse_interline_item(i) for i in items]}
