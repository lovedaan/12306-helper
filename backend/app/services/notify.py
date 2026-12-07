"""邮件通知服务（SMTP）"""
import asyncio
import json
import smtplib
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal
from app.models.models import SystemConfig

NOTIFY_KEY = "notification_settings"

DEFAULT_SETTINGS = {
    "enabled": False,
    "smtp_host": "",
    "smtp_port": 465,
    "use_ssl": True,
    "username": "",
    "password": "",
    "sender": "",
    "receiver": "",
}


async def load_settings(session: AsyncSession | None = None) -> dict:
    own = False
    if session is None:
        session = AsyncSessionLocal()
        own = True
    try:
        row = (await session.execute(select(SystemConfig).where(SystemConfig.key == NOTIFY_KEY))).scalar_one_or_none()
        data = dict(DEFAULT_SETTINGS)
        if row:
            try:
                data.update(json.loads(row.value))
            except Exception:
                pass
        return data
    finally:
        if own:
            await session.close()


async def save_settings(data: dict, session: AsyncSession) -> dict:
    row = (await session.execute(select(SystemConfig).where(SystemConfig.key == NOTIFY_KEY))).scalar_one_or_none()
    if not row:
        row = SystemConfig(key=NOTIFY_KEY)
        session.add(row)
    row.value = json.dumps(data, ensure_ascii=False)
    await session.commit()
    return data


def _send_sync(cfg: dict, subject: str, content: str):
    msg = MIMEText(content, "plain", "utf-8")
    sender = cfg.get("sender") or cfg.get("username")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr(("12306 购票助手", sender))
    msg["To"] = formataddr(("", cfg.get("receiver") or sender))
    if cfg.get("use_ssl", True):
        server = smtplib.SMTP_SSL(cfg["smtp_host"], int(cfg.get("smtp_port") or 465), timeout=15)
    else:
        server = smtplib.SMTP(cfg["smtp_host"], int(cfg.get("smtp_port") or 25), timeout=15)
    try:
        server.login(cfg["username"], cfg["password"])
        server.sendmail(sender, [cfg.get("receiver") or sender], msg.as_string())
    finally:
        server.quit()


async def send_mail(subject: str, content: str) -> bool:
    """发送通知邮件；未启用或配置不全时静默跳过"""
    cfg = await load_settings()
    if not cfg.get("enabled"):
        return False
    required = ("smtp_host", "username", "password", "receiver")
    if not all(cfg.get(k) for k in required):
        return False
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _send_sync, cfg, subject, content)
    return True
