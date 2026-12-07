"""全局配置"""
import os
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    APP_NAME: str = "12306 购票助手"

    # 安全
    SECRET_KEY: str = "12306-helper-please-change-in-production"
    TOKEN_EXPIRE_DAYS: int = 7

    # 数据
    BASE_DIR: str = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    DB_URL: str = "sqlite+aiosqlite:///./data/12306.db"
    DATA_DIR: str = os.path.join(BASE_DIR, "data")

    # 12306
    BASE_URL: str = "https://kyfw.12306.cn"
    LOGIN_REFERER: str = "https://kyfw.12306.cn/otn/resources/login.html"
    TICKET_REFERER: str = "https://kyfw.12306.cn/otn/leftTicket/init?linktypeid=dc"
    USER_AGENT: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )

    # 时区（12306 为北京时间）
    TZ_OFFSET_HOURS: int = 8


settings = Settings()
