"""通知（邮件）配置 API"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.api.auth import get_current_user
from app.core.database import get_db
from app.models.models import User
from app.services import notify

router = APIRouter(prefix="/notify", tags=["notify"])


class NotifySettings(BaseModel):
    enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 465
    use_ssl: bool = True
    username: str = ""
    password: str = ""
    sender: str = ""
    receiver: str = ""


@router.get("/settings")
async def get_settings(user: User = Depends(get_current_user)):
    data = await notify.load_settings()
    # 脱敏
    if data.get("password"):
        data["password"] = "******"
    return {"success": True, "data": data}


@router.post("/settings")
async def save_settings(body: NotifySettings, user: User = Depends(get_current_user), db=Depends(get_db)):
    data = body.model_dump()
    # 密码未修改则保留旧值
    if data.get("password") == "******":
        old = await notify.load_settings(db)
        data["password"] = old.get("password", "")
    await notify.save_settings(data, db)
    return {"success": True}


@router.post("/test")
async def test_send(user: User = Depends(get_current_user)):
    try:
        sent = await notify.send_mail(
            "【12306助手】测试邮件", "这是一封测试邮件，收到即代表邮件通知配置正确。"
        )
        if not sent:
            raise HTTPException(status_code=400, detail="邮件通知未启用或配置不完整")
        return {"success": True}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"发送失败: {e}")
