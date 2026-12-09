"""IP 管理 API：CDN 优选池 / 代理池 / 全局节流的状态与配置。

仅校验平台 JWT（不依赖 12306 登录态，避免 12306 会话过期导致无法管理 IP 配置）。
"""
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import decode_token
from app.models.models import SystemConfig
from app.services.ip_manager import IP_SETTINGS_KEY, DEFAULT_SETTINGS, ip_manager

router = APIRouter(prefix="/ip", tags=["ip"])


async def require_jwt(request: Request) -> int:
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else request.query_params.get("token", "")
    payload = decode_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="未登录")
    return int(payload["sub"])


class IpSettings(BaseModel):
    cdn_enabled: bool = True
    proxy_enabled: bool = False
    proxies: list[str] = []
    query_interval_min: float = 1.0
    cdn_ready_min: int = 5
    probe_batch: int = 60


async def _save_settings(db: AsyncSession, data: dict):
    row = (await db.execute(select(SystemConfig).where(SystemConfig.key == IP_SETTINGS_KEY))).scalar_one_or_none()
    if not row:
        row = SystemConfig(key=IP_SETTINGS_KEY)
        db.add(row)
    row.value = json.dumps(data, ensure_ascii=False)
    await db.commit()


@router.get("/status")
async def status(user_id: int = Depends(require_jwt)):
    return {"success": True, "data": ip_manager.status()}


@router.get("/settings")
async def get_settings(user_id: int = Depends(require_jwt), db: AsyncSession = Depends(get_db)):
    row = (await db.execute(select(SystemConfig).where(SystemConfig.key == IP_SETTINGS_KEY))).scalar_one_or_none()
    data = dict(DEFAULT_SETTINGS)
    if row:
        try:
            data.update(json.loads(row.value))
        except Exception:
            pass
    return {"success": True, "data": data}


@router.post("/settings")
async def save_settings(body: IpSettings, user_id: int = Depends(require_jwt), db: AsyncSession = Depends(get_db)):
    if body.proxy_enabled and not body.proxies:
        raise HTTPException(status_code=400, detail="开启代理前请先填写代理列表")
    data = {
        **DEFAULT_SETTINGS,
        "cdn_enabled": body.cdn_enabled,
        "proxy_enabled": body.proxy_enabled,
        "proxies": [p.strip() for p in body.proxies if p.strip()],
        "query_interval_min": max(body.query_interval_min, 0.2),
        "cdn_ready_min": max(body.cdn_ready_min, 1),
        "probe_batch": max(body.probe_batch, 10),
    }
    await _save_settings(db, data)
    ip_manager.apply_settings(data)
    return {"success": True}


@router.post("/probe")
async def probe_cdn(user_id: int = Depends(require_jwt)):
    """立即对一批 CDN 种子测速（后台进行，用 /ip/status 轮询进度）"""
    import asyncio

    batch = int(ip_manager.cfg.get("probe_batch", 60))
    asyncio.get_event_loop().create_task(ip_manager.probe_cdn(batch))
    return {"success": True, "data": {"started": True}}


@router.post("/probe_proxy")
async def probe_proxy(user_id: int = Depends(require_jwt)):
    results = await ip_manager.proxy.probe()
    return {"success": True, "data": results}
