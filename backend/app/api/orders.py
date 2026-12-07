"""订单记录 API"""
from fastapi import APIRouter, Depends
from sqlalchemy import select

from app.api.auth import get_current_user
from app.core.database import get_db
from app.models.models import OrderRecord, User

router = APIRouter(prefix="/orders", tags=["orders"])


@router.get("")
async def list_orders(user: User = Depends(get_current_user), db=Depends(get_db)):
    orders = (
        await db.execute(select(OrderRecord).order_by(OrderRecord.id.desc()).limit(100))
    ).scalars().all()
    return {
        "success": True,
        "data": [
            {
                "id": o.id,
                "order_id": o.order_id,
                "train_code": o.train_code,
                "train_date": o.train_date,
                "from_station_name": o.from_station_name,
                "to_station_name": o.to_station_name,
                "seat_types": o.seat_types,
                "passengers": o.passengers,
                "status": o.status,
                "message": o.message,
                "created_at": str(o.created_at or ""),
            }
            for o in orders
        ],
    }
