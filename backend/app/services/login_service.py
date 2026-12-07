"""扫码登录服务 + 会话管理（单账号）"""
import asyncio
import json
import os
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import TZ_SH
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.security import create_access_token
from app.models.models import User
from app.services.railway_client import RailwayClient, RailwayError


class LoginService:
    """管理扫码挑战与 12306 会话"""

    QR_EXPIRE_SECONDS = 180

    def __init__(self):
        self.challenges: dict[str, dict] = {}  # challenge_id -> {client, uuid, created}
        self._current_client: RailwayClient | None = None

    # ----- 客户端管理 -----

    def get_client(self) -> RailwayClient:
        """当前会话客户端（登录后复用同一组 Cookie）"""
        if self._current_client is None:
            self._current_client = RailwayClient()
        return self._current_client

    async def new_client(self) -> RailwayClient:
        """丢弃旧会话，创建新客户端"""
        if self._current_client:
            try:
                await self._current_client.close()
            except Exception:
                pass
        self._current_client = RailwayClient()
        return self._current_client

    # ----- 扫码登录 -----

    async def create_challenge(self) -> dict:
        client = await self.new_client()
        qr = await client.create_qr64()
        challenge_id = qr["uuid"]
        self.challenges[challenge_id] = {
            "client": client,
            "uuid": qr["uuid"],
            "created": datetime.now(TZ_SH),
        }
        # 清理过期挑战
        now = datetime.now(TZ_SH)
        expired = [k for k, v in self.challenges.items() if now - v["created"] > timedelta(seconds=self.QR_EXPIRE_SECONDS)]
        for k in expired:
            self.challenges.pop(k, None)
        return {"challenge_id": challenge_id, "image": qr["image"]}

    async def get_challenge_status(self, challenge_id: str) -> dict:
        ch = self.challenges.get(challenge_id)
        if not ch:
            return {"status": "expired"}
        client: RailwayClient = ch["client"]
        try:
            r = await client.check_qr(ch["uuid"])
        except Exception:
            return {"status": "error", "message": "查询扫码状态异常"}
        code = str(r.get("result_code"))
        if code == "0":
            return {"status": "waiting"}
        if code == "1":
            return {"status": "scanned"}
        if code == "2":
            # 确认成功 → 完成 uamtk/uamauthclient 认证
            try:
                token_user = await self._finish_login(client)
            except RailwayError as e:
                return {"status": "error", "message": str(e)}
            self.challenges.pop(challenge_id, None)
            self._current_client = client
            return {"status": "confirmed", **token_user}
        if code == "3":
            self.challenges.pop(challenge_id, None)
            return {"status": "expired"}
        return {"status": "error", "message": "系统异常，请重试"}

    async def _finish_login(self, client: RailwayClient) -> dict:
        newapptk = await client.auth_uamtk()
        auth = await client.auth_uamauthclient(newapptk)
        username = auth["username"]
        # 持久化用户会话
        async with AsyncSessionLocal() as session:
            user = (await session.execute(select(User).where(User.username == username))).scalar_one_or_none()
            if not user:
                user = User(username=username)
                session.add(user)
            user.cookies = json.dumps(client.get_cookies(), ensure_ascii=False)
            user.uamtk = newapptk
            user.apptk = auth["apptk"]
            user.is_logged_in = True
            user.login_time = datetime.now(TZ_SH)
            await session.commit()
            await session.refresh(user)
        token = create_access_token(user.id, username)
        return {"user_id": user.id, "username": username, "token": token}

    # ----- 会话恢复 / 登录态 -----

    async def restore_session(self) -> bool:
        """启动时从 DB 恢复最近登录的会话"""
        async with AsyncSessionLocal() as session:
            user = (
                await session.execute(
                    select(User).where(User.is_logged_in == True).order_by(User.login_time.desc())  # noqa: E712
                )
            ).scalars().first()
        if not user:
            return False
        try:
            cookies = json.loads(user.cookies or "{}")
        except Exception:
            return False
        if not cookies:
            return False
        client = await self.new_client()
        client.set_cookies(cookies)
        ok = await client.check_user()
        if not ok:
            user.is_logged_in = False
            async with AsyncSessionLocal() as session:
                db_user = await session.get(User, user.id)
                db_user.is_logged_in = False
                await session.commit()
            return False
        return True

    async def current_user(self) -> User | None:
        async with AsyncSessionLocal() as session:
            return (
                await session.execute(
                    select(User).where(User.is_logged_in == True).order_by(User.login_time.desc())  # noqa: E712
                )
            ).scalars().first()

    async def verify_login(self) -> bool:
        client = self.get_client()
        return await client.check_user()

    async def logout(self):
        if self._current_client:
            try:
                await self._current_client.close()
            except Exception:
                pass
        self._current_client = None
        async with AsyncSessionLocal() as session:
            users = (await session.execute(select(User).where(User.is_logged_in == True))).scalars().all()  # noqa: E712
            for u in users:
                u.is_logged_in = False
            await session.commit()


login_service = LoginService()
