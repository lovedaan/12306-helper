"""候补已满状态记忆。

12306 余票行数据不含"候补排队是否已满"的标志（实测 D863/D927 与可候补车次
行结构完全一致），只有提交候补时才会返回"候补订单较多，可更换车次、席别"。
因此把提交时发现的"已满"状态记录下来（默认 30 分钟过期，排队会动态变化），
供列表展示置灰与调度器跳过无效提交。
"""
import json
import os
import re
import time

from app.core.config import settings

STATE_FILE = os.path.join(settings.DATA_DIR, "candidate_full.json")
TTL_SECONDS = 30 * 60  # 已满状态有效期（30 分钟后自动允许重试）

_full: dict[str, float] = {}   # key: f"{train_date}|{train_no}|{seat_code}" -> 记录时间戳
_mtime = 0.0                   # 状态文件 mtime（跨进程同步：文件变化时自动重载）
_loaded = False


def _load():
    global _full, _loaded, _mtime
    try:
        mtime = os.path.getmtime(STATE_FILE)
    except OSError:
        mtime = 0
    if _loaded and mtime == _mtime:
        return
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.loads(f.read())
        now = time.time()
        _full = {k: v for k, v in data.items() if now - v < TTL_SECONDS}
    except Exception:
        _full = {}
    _mtime = mtime
    _loaded = True


def _save():
    global _mtime
    try:
        os.makedirs(settings.DATA_DIR, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(_full, f)
        _mtime = os.path.getmtime(STATE_FILE)
    except Exception:
        pass


def _key(train_date: str, train_no: str, seat_code: str) -> str:
    return f"{train_date}|{train_no}|{seat_code}"


def is_full_message(msg: str) -> bool:
    """12306 返回的消息是否表示候补排队已满"""
    return "候补订单较多" in msg or "更换车次" in msg or "排队人数" in msg


def extract_full_train_code(msg: str) -> str:
    """从 12306 错误消息中提取具体车次号，用于精确标记"该车次已满"，避免连坐其他车次。

    例："提交候补需求失败: 当前K7346车次二等座席别提交的候补订单较多" -> "K7346"
    解析不出时返回空串（调用方退化为不标记或保守处理）。
    """
    m = re.search(r"([GDCZTKLY]\d{1,4})车次", msg or "")
    return m.group(1).upper() if m else ""


def record_full(train_date: str, train_no: str, seat_code: str):
    _load()
    _full[_key(train_date, train_no, seat_code)] = time.time()
    _save()


def is_full(train_date: str, train_no: str, seat_code: str) -> bool:
    _load()
    ts = _full.get(_key(train_date, train_no, seat_code))
    if ts is None:
        return False
    if time.time() - ts >= TTL_SECONDS:
        # 过期清理
        _full.pop(_key(train_date, train_no, seat_code), None)
        _save()
        return False
    return True
