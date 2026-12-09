"""抢票任务 CRUD / 启停 / 日志"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.auth import get_current_user
from app.core.database import get_db
from app.models.models import TicketTask, User
from app.tasks.scheduler import scheduler

router = APIRouter(prefix="/tasks", tags=["tasks"])


class PassengerIn(BaseModel):
    name: str
    id_no: str
    id_type_code: str = "1"
    mobile: str = ""
    ticket_type: str = "1"  # 1成人 3学生


class TaskCreate(BaseModel):
    name: str = ""
    mode: str = Field("poll", pattern="^(poll|at_release)$")
    from_station: str
    from_station_name: str = ""
    to_station: str
    to_station_name: str = ""
    train_date: str
    release_time: str | None = None
    stop_time: str | None = None  # 截止时间，到点自动停止
    train_codes: list[str] = []
    seat_types: list[str] = []          # 席别 key: business/first/second/hard_sleep...
    passengers: list[PassengerIn] = []
    auto_submit: bool = True
    allow_candidate: bool = False
    query_interval: float = 2.0
    purpose_codes: str = "ADULT"
    max_retry: int = 0


def _to_dict(t: TicketTask) -> dict:
    return {
        "id": t.id,
        "name": t.name or f"{t.from_station_name}→{t.to_station_name} {t.train_date}",
        "mode": t.mode,
        "from_station": t.from_station,
        "from_station_name": t.from_station_name,
        "to_station": t.to_station,
        "to_station_name": t.to_station_name,
        "train_date": t.train_date,
        "release_time": t.release_time,
        "stop_time": t.stop_time,
        "train_codes": t.train_codes or [],
        "seat_types": t.seat_types or [],
        "passengers": t.passengers or [],
        "auto_submit": t.auto_submit,
        "allow_candidate": t.allow_candidate,
        "query_interval": t.query_interval,
        "purpose_codes": t.purpose_codes,
        "max_retry": t.max_retry,
        "status": t.status,
        "retry_count": t.retry_count,
        "order_id": t.order_id,
        "message": t.message,
        "created_at": str(t.created_at or ""),
    }


@router.get("")
async def list_tasks(user: User = Depends(get_current_user), db=Depends(get_db)):
    tasks = (await db.execute(select(TicketTask).order_by(TicketTask.id.desc()))).scalars().all()
    return {"success": True, "data": [_to_dict(t) for t in tasks]}


@router.post("")
async def create_task(body: TaskCreate, user: User = Depends(get_current_user), db=Depends(get_db)):
    if body.mode == "at_release" and not body.release_time:
        raise HTTPException(status_code=400, detail="准点抢票模式必须填写开售时间")
    if not body.train_codes:
        raise HTTPException(status_code=400, detail="请至少选择一个车次")
    if not body.seat_types:
        raise HTTPException(status_code=400, detail="请至少选择一个席别")
    if not body.passengers:
        raise HTTPException(status_code=400, detail="请至少选择一个乘车人")
    task = TicketTask(
        user_id=user.id,
        name=body.name,
        mode=body.mode,
        from_station=body.from_station,
        from_station_name=body.from_station_name,
        to_station=body.to_station,
        to_station_name=body.to_station_name,
        train_date=body.train_date,
        release_time=body.release_time,
        stop_time=body.stop_time,
        train_codes=body.train_codes,
        seat_types=body.seat_types,
        passengers=[p.model_dump() for p in body.passengers],
        auto_submit=body.auto_submit,
        allow_candidate=body.allow_candidate,
        query_interval=body.query_interval,
        purpose_codes=body.purpose_codes,
        max_retry=body.max_retry,
        status="pending",
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return {"success": True, "data": _to_dict(task)}


@router.put("/{task_id}")
async def update_task(task_id: int, body: TaskCreate, user: User = Depends(get_current_user), db=Depends(get_db)):
    task = await db.get(TicketTask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status == "running":
        raise HTTPException(status_code=400, detail="运行中的任务不能修改，请先停止")
    for field in (
        "name", "mode", "from_station", "from_station_name", "to_station", "to_station_name",
        "train_date", "release_time", "stop_time", "train_codes", "seat_types", "auto_submit",
        "allow_candidate", "query_interval", "purpose_codes", "max_retry",
    ):
        setattr(task, field, getattr(body, field))
    task.passengers = [p.model_dump() for p in body.passengers]
    await db.commit()
    return {"success": True, "data": _to_dict(task)}


@router.delete("/{task_id}")
async def delete_task(task_id: int, user: User = Depends(get_current_user), db=Depends(get_db)):
    task = await db.get(TicketTask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status == "running":
        raise HTTPException(status_code=400, detail="运行中的任务不能删除，请先停止")
    await scheduler.stop_task(task_id)
    await db.delete(task)
    await db.commit()
    return {"success": True}


@router.post("/{task_id}/start")
async def start_task(task_id: int, user: User = Depends(get_current_user)):
    try:
        await scheduler.start_task(task_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True}


@router.post("/{task_id}/stop")
async def stop_task(task_id: int, user: User = Depends(get_current_user)):
    await scheduler.stop_task(task_id)
    return {"success": True}


@router.get("/{task_id}/logs")
async def task_logs(task_id: int, user: User = Depends(get_current_user)):
    return {"success": True, "data": scheduler.get_logs(task_id)}


@router.get("/clock/status")
async def clock_status(user: User = Depends(get_current_user)):
    return {"success": True, "data": scheduler.clock_status()}
