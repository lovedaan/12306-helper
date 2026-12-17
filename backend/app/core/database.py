"""SQLite 异步数据库"""
import json
import os
from datetime import datetime
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase

from .config import settings

INTERVAL_FIX_KEY = "interval_fix_v2"  # 标记"查询间隔翻倍修正"已执行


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
            "ALTER TABLE ticket_tasks ADD COLUMN candidate_delay INTEGER DEFAULT 10",
            "ALTER TABLE ticket_tasks ADD COLUMN time_start VARCHAR(5) DEFAULT ''",
            "ALTER TABLE ticket_tasks ADD COLUMN time_end VARCHAR(5) DEFAULT ''",
            "ALTER TABLE ticket_tasks ADD COLUMN extend_destination BOOLEAN DEFAULT 0",
        ]
        for stmt in migrations:
            try:
                await conn.execute(text(stmt))
            except Exception:
                pass
        # WAL 模式：多任务并发读写时避免 "database is locked"（持久化设置，只需执行一次）
        try:
            await conn.execute(text("PRAGMA journal_mode=WAL"))
        except Exception:
            pass
        # 一次性修正：旧版轮询在全局节流之后又额外睡眠一个间隔，实际查询间隔是设定值的两倍。
        # 新版去掉了多余的等待，为保持升级前已有任务的真实查询频率不变，把它们的间隔设置翻倍。
        done = (
            await conn.execute(text("SELECT value FROM system_configs WHERE key = :k"), {"k": INTERVAL_FIX_KEY})
        ).first()
        if done is None:
            await conn.execute(text("UPDATE ticket_tasks SET query_interval = query_interval * 2"))
            await conn.execute(
                text("INSERT INTO system_configs (key, value, updated_at) VALUES (:k, :v, :now)"),
                {"k": INTERVAL_FIX_KEY, "v": json.dumps("done"), "now": datetime.now()},
            )


async def get_db() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        yield session
