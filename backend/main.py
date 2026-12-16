"""12306 购票助手 - FastAPI 后端入口

启动: python main.py  或  uvicorn main:app --reload --port 8000
API 文档: http://127.0.0.1:8000/docs
"""
import contextlib

import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import auth, ip, notify, orders, tasks, trains
from app.core.database import init_db
from app.services.ip_manager import ip_manager
from app.services.login_service import login_service
from app.tasks.scheduler import scheduler


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await ip_manager.start_background()  # IP 管理器：加载配置 + 后台 CDN 优选/复检
    restored = await login_service.restore_session()
    if restored:
        user = await login_service.current_user()
        client = login_service.get_client()
        try:
            await client.load_stations()
        except Exception:
            pass
        if user:
            print(f"[启动] 已恢复 {user.username} 的 12306 登录会话")
    else:
        print("[启动] 未找到有效的 12306 登录会话，请扫码登录")
    # 恢复运行中任务：未开售的准点任务自动续跑，其余改为 paused 等用户确认
    await scheduler.resume_tasks()
    yield
    await scheduler.shutdown()


app = FastAPI(title="12306 购票助手", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router, prefix="/api/v1")
app.include_router(ip.router, prefix="/api/v1")
app.include_router(trains.router, prefix="/api/v1")
app.include_router(tasks.router, prefix="/api/v1")
app.include_router(orders.router, prefix="/api/v1")
app.include_router(notify.router, prefix="/api/v1")


@app.get("/health")
async def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=False)
