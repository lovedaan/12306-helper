"""ORM 模型"""
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def now_cn() -> datetime:
    from app.core.clock import TZ_SH

    return datetime.now(TZ_SH)


class User(Base):
    """12306 登录用户（单账号系统，一般只有一条记录）"""
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    cookies: Mapped[str] = mapped_column(Text, default="{}")
    uamtk: Mapped[str] = mapped_column(String(128), default="")
    apptk: Mapped[str] = mapped_column(String(128), default="")
    is_logged_in: Mapped[bool] = mapped_column(Boolean, default=False)
    login_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_cn)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now_cn, onupdate=now_cn)


class TicketTask(Base):
    """抢票任务"""
    __tablename__ = "ticket_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    # 模式：poll=轮询刷票；at_release=准点抢票
    mode: Mapped[str] = mapped_column(String(16), default="poll")
    from_station: Mapped[str] = mapped_column(String(10))       # 电报码
    from_station_name: Mapped[str] = mapped_column(String(32), default="")
    to_station: Mapped[str] = mapped_column(String(10))
    to_station_name: Mapped[str] = mapped_column(String(32), default="")
    train_date: Mapped[str] = mapped_column(String(10))         # YYYY-MM-DD
    release_time: Mapped[str | None] = mapped_column(String(19), nullable=True)  # YYYY-MM-DD HH:MM:SS
    stop_time: Mapped[str | None] = mapped_column(String(19), nullable=True)     # 截止时间 STOP_AT，到点自动停止
    train_codes: Mapped[list] = mapped_column(JSON, default=list)   # 车次优先级 ["G101","G103"]；为空时按发车时间段匹配
    seat_types: Mapped[list] = mapped_column(JSON, default=list)    # 席别代码优先级 ["M","O"]
    time_start: Mapped[str] = mapped_column(String(5), default="")  # 发车时间段起 HH:MM（未指定车次时生效）
    time_end: Mapped[str] = mapped_column(String(5), default="")    # 发车时间段止 HH:MM
    extend_destination: Mapped[bool] = mapped_column(Boolean, default=False)  # 买长乘短：直达到站无票时尝试买到更远的车站
    passengers: Mapped[list] = mapped_column(JSON, default=list)    # [{"name","id_no","id_type_code","mobile","ticket_type"}]
    auto_submit: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_candidate: Mapped[bool] = mapped_column(Boolean, default=False)  # 无票时自动转候补（兜底）
    candidate_delay: Mapped[int] = mapped_column(Integer, default=10)      # 无票多少分钟后才提交候补
    query_interval: Mapped[float] = mapped_column(Float, default=2.0)
    purpose_codes: Mapped[str] = mapped_column(String(16), default="ADULT")
    max_retry: Mapped[int] = mapped_column(Integer, default=0)  # 0=无限
    # 状态：pending/running/paused/success/failed/stopped
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_cn)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now_cn, onupdate=now_cn)


class OrderRecord(Base):
    """下单成功记录"""
    __tablename__ = "order_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    order_id: Mapped[str] = mapped_column(String(64))
    train_code: Mapped[str] = mapped_column(String(32), default="")
    train_date: Mapped[str] = mapped_column(String(10), default="")
    from_station_name: Mapped[str] = mapped_column(String(32), default="")
    to_station_name: Mapped[str] = mapped_column(String(32), default="")
    seat_types: Mapped[list] = mapped_column(JSON, default=list)
    passengers: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="paid_pending")  # 待支付
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_cn)


class SystemConfig(Base):
    """系统配置（键值对，如通知设置）"""
    __tablename__ = "system_configs"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now_cn, onupdate=now_cn)
