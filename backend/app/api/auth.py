"""认证相关 API：扫码登录、会话状态、乘车人"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from app.core.database import get_db
from app.core.security import decode_token
from app.models.models import User
from app.services.login_service import login_service
from app.services.railway_client import RailwayError

from fastapi import Request

router = APIRouter(prefix="/auth", tags=["auth"])


async def get_current_user(request: Request, db=Depends(get_db)) -> User:
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else request.query_params.get("token", "")
    payload = decode_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    user = await db.get(User, int(payload["sub"]))
    if not user or not user.is_logged_in:
        raise HTTPException(status_code=401, detail="12306 未登录")
    return user


@router.post("/qrcode")
async def create_qrcode():
    """创建扫码登录二维码"""
    try:
        r = await login_service.create_challenge()
        return {"success": True, "data": r}
    except RailwayError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取二维码失败: {e}")


@router.get("/qrcode/{challenge_id}/status")
async def qrcode_status(challenge_id: str):
    r = await login_service.get_challenge_status(challenge_id)
    return {"success": True, "data": r}


@router.get("/me")
async def me(user: User = Depends(get_current_user)):
    return {
        "success": True,
        "data": {"id": user.id, "username": user.username, "login_time": str(user.login_time or "")},
    }


@router.get("/status")
async def login_status(db=Depends(get_db)):
    """当前登录状态（前端启动时查询）"""
    user = (
        await db.execute(select(User).where(User.is_logged_in == True).order_by(User.login_time.desc()))  # noqa: E712
    ).scalars().first()
    if not user:
        return {"success": True, "data": {"logged_in": False}}
    ok = await login_service.verify_login()
    return {
        "success": True,
        "data": {
            "logged_in": ok,
            "username": user.username if ok else None,
            "user_id": user.id if ok else None,
        },
    }


@router.post("/logout")
async def logout():
    await login_service.logout()
    return {"success": True}


@router.get("/passengers")
async def get_passengers(user: User = Depends(get_current_user)):
    """常用乘车人列表"""
    try:
        passengers = await login_service.get_client().query_passengers()
        return {"success": True, "data": passengers}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"获取乘车人失败: {e}")
