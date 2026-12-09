"""余票查询 / 中转查询 / 经停线路 / 站名搜索 API"""
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.auth import get_current_user
from app.core.security import decode_token
from app.models.models import User
from app.services.login_service import login_service
from app.services.query_service import (
    SEAT_KEY_CODES,
    SEAT_KEY_LABELS,
    parse_interline_item,
    query_trains,
)
from app.services.railway_client import RailwayError

router = APIRouter(prefix="/trains", tags=["trains"])


async def require_jwt(request: Request) -> int:
    """线路查询是公开接口，仅需平台 JWT，不依赖 12306 登录态"""
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else request.query_params.get("token", "")
    payload = decode_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="未登录")
    return int(payload["sub"])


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

    # 注入"候补已满"状态：可候补但排队已满的席别代码（列表置灰显示候补文案）
    from app.services import candidate_state

    known_codes = {c for codes in SEAT_KEY_CODES.values() for c in codes}
    data = []
    for t in trains:
        d = t.to_dict()
        if d["can_candidate"]:
            d["full_seats"] = sorted(
                {
                    code
                    for code in set(d.get("candidate_seat_codes") or "") & known_codes
                    if candidate_state.is_full(train_date, d["train_no"], code)
                }
            )
        else:
            d["full_seats"] = []
        data.append(d)
    return {
        "success": True,
        "data": data,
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


@router.get("/route")
async def train_route(
    train_no: str = Query(..., description="车次内部编号 train_no"),
    train_date: str = Query(..., description="乘车日期 YYYY-MM-DD"),
    from_station: str = Query("", description="查询出发站名（用于区间高亮）"),
    to_station: str = Query("", description="查询到达站名"),
    user_id: int = Depends(require_jwt),
):
    """车次完整经停线路 + 用户查询区间标记（区间内高亮，区间外置灰）"""
    client = login_service.get_client()
    try:
        datas = await client.query_train_route(train_no, train_date)
    except RailwayError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"经停线路查询失败: {e}")

    # 定位用户查询区间的起止位置
    start_idx = end_idx = None
    for i, d in enumerate(datas):
        name = d.get("station_name", "")
        if from_station and name == from_station:
            start_idx = i
        if to_station and name == to_station:
            end_idx = i

    route = []
    for i, d in enumerate(datas):
        in_range = start_idx is not None and end_idx is not None and start_idx <= i <= end_idx
        role = ""
        if i == start_idx:
            role = "上车"
        elif i == end_idx:
            role = "下车"
        route.append(
            {
                "station_name": d.get("station_name", ""),
                "arrive_time": d.get("arrive_time", "--"),
                "start_time": d.get("start_time", "--"),
                "stopover": d.get("stopover_time", "--"),
                "lishi": d.get("lishi", "--"),
                "arrive_day": d.get("arrive_day_str", ""),
                "station_no": d.get("station_no", ""),
                "in_range": in_range,
                "role": role,
            }
        )
    return {
        "success": True,
        "data": {
            "route": route,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "total": len(route),
        },
    }
