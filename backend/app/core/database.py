"""SQLite 异步数据库"""
import os
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase

from .config import settings


class Base(DeclarativeBase):
    pass


engine = create_async_engine(settings.DB_URL, echo=False)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def init_db():
    os.makedirs(settings.DATA_DIR, exist_ok=True)
    # 确保 models 已导入以注册表
    from app.models import models  # noqa: F401

    from sqlalchemy import text

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # 轻量迁移：为旧库补充新增列（失败说明已存在，忽略）
        migrations = [
            "ALTER TABLE ticket_tasks ADD COLUMN allow_candidate BOOLEAN DEFAULT 0",
            "ALTER TABLE ticket_tasks ADD COLUMN stop_time VARCHAR(19)",
        ]
        for stmt in migrations:
            try:
                await conn.execute(text(stmt))
            except Exception:
                pass


async def get_db() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        yield session
