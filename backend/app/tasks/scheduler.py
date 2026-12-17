"""抢票调度器。

两种模式：
- poll       轮询刷票：按固定间隔轮询余票，命中即下单
- at_release 准点抢票：围绕开售时刻预热（前3分钟复查登录+预热查询、前1分钟校时、
             前30秒预取乘车人），开售前 1.5s 进入热身窗口高频查询（0.25s），
             开售后 10s 内保持高频，之后转常态间隔轮询（借鉴 12306FairTicket 策略）

提高成功率的几项约定：
- 下单所需的乘车人信息在开售前预取，下单链路少一次请求；下单时首选失败属于瞬时失败，
  同一轮内紧接着尝试下一个车次/席别。
- 下单失败按原因区分：余票不足、排队拥挤只短暂跳过该车次该席别；其他失败黑屋 10 分钟；
  登录失效、确认订单后结果未知 → 暂停任务，避免重复下单。
- 自动候补只作兜底：开售前后的关键窗口内不提交候补；无票持续达到设定时长后才提交；
  候补提交成功后任务继续刷直接购票。
- 关键窗口内查询使用短超时，普通轮询任务给准点任务让路。
- 买长乘短（可选）：直达到站无票时，按同车次更远的到站查询并购票。
"""
import asyncio
import json
import time
from collections import deque
from datetime import datetime

from sqlalchemy import select

from app.core.clock import TZ_SH, ServerClock
from app.core.database import AsyncSessionLocal
from app.models.models import OrderRecord, TicketTask, User
from app.services import notify
from app.services.ip_manager import ip_manager
from app.services.login_service import login_service
from app.services.order_service import OrderError, buy_candidate_ticket, buy_ticket
from app.services.query_service import (
    SEAT_CODES,
    SEAT_KEY_LABELS,
    collect_candidates,
    match_seats,
    query_trains,
)

# 12306 服务时段（夜间维护不可查询）：23:00 - 次日 06:30 自动暂停轮询
NIGHT_START_HOUR = 23
NIGHT_END_HOUR = 6
NIGHT_END_MINUTE = 30

HOT_QUERY_INTERVAL = 0.25      # 热身窗口查询间隔
HOT_QUERY_TIMEOUT = 2.0        # 热身窗口单次查询超时（秒），避免单个请求卡住耗尽窗口
PRE_QUERY_SECONDS = 1.5        # 开售前热身查询起点
HOT_WINDOW_SECONDS = 10.0      # 开售后热身窗口时长
MIN_QUERY_INTERVAL = 1.0       # 常态查询最小间隔
DEFAULT_QUERY_INTERVAL = 4.0   # 任务未设置间隔时的默认值
DEFAULT_CANDIDATE_DELAY = 10   # 无票多少分钟后才提交候补（默认值，分钟）
MAX_ORDER_ATTEMPTS_PER_ROUND = 3  # 单轮查询最多尝试的车次+席别组合数
EXTEND_QUERY_EVERY = 3         # 买长乘短：每多少轮查询一次更远到站（控制查询频率）

# 开售前登录复查：只有"连续多次明确返回未登录"才暂停任务。
# 网络异常/超时/unknown 一律继续抢票，避免一次抖动就放弃整个抢票窗口。
LOGIN_CHECK_RETRIES = 3         # 复查尝试次数
LOGIN_CHECK_RETRY_GAP = 0.4     # 两次复查间隔（秒）
LOGIN_INVALID_CONFIRM = 2       # 需连续多少次明确 invalid 才判定失效

# 候补兜底时机：准点抢票开售后先专心直接抢票，避免开售瞬间票额分批放出时过早候补。
CANDIDATE_GRACE_SECONDS = 180       # 开售后最短观察期（秒），期间只直接抢票（用户填 0 也至少等这么久）
PURE_CANDIDATE_EARLIEST_SECONDS = 90  # "纯候补车次"最早可在开售后多少秒提前候补
PURE_CANDIDATE_MIN_ROUNDS = 20       # 判定纯候补车次需连续多少轮无票（每轮约数秒，20 轮≈1~2 分钟）

# 下单失败后跳过"该车次+该席别"的时长（秒），按失败原因区分；其他原因沿用 10 分钟
BLACKLIST_SECONDS = {
    "ticket_gone": 30,     # 余票不足：余票随时可能回滚放出
    "queue_busy": 60,      # 排队拥挤/系统繁忙
    "other": 600,
}
BLACKLIST_REASON = {
    "ticket_gone": "余票不足",
    "queue_busy": "排队拥挤",
    "other": "其他原因",
}


def _status_label(status: str) -> str:
    return {
        "pending": "待启动", "running": "运行中", "paused": "已暂停",
        "success": "已成功", "failed": "已失败", "stopped": "已停止",
    }.get(status, status)


class _RunState:
    """一个任务在一次运行期间的内存状态（任务重启时重置）"""

    def __init__(self):
        self.enc_map: dict[str, dict] | None = None   # 预取的乘车人缓存 {证件号: 乘车人信息}
        self.login_checked = False
        self.synced = False
        self.passengers_prefetched = False
        self.candidate_submitted = False   # 候补已提交（每个任务只提交一次）
        self.no_ticket_since: float | None = None   # 首次无票的时刻，候补等待时长从此起算
        self.candidate_announced = False   # "多久后提交候补"是否已提示
        self.no_ticket_rounds = 0          # 连续无票轮数（用于识别"从无放票迹象"的纯候补车次）
        self.candidate_early_announced = False  # 观察期内"暂不候补"是否已提示
        self.round = 0
        # 买长乘短的目标到站 (电报码, 站名)；False 表示对本任务不可用
        self.extend_to: tuple[str, str] | bool | None = None


class GrabScheduler:
    CANDIDATE_COOLDOWN_SECONDS = 60      # 候补提交失败后的初始冷却时间，防止高频重试触发风控
    CANDIDATE_COOLDOWN_MAX_SECONDS = 600  # 连续失败时指数退避的上限（10 分钟）

    def __init__(self):
        self.jobs: dict[int, asyncio.Task] = {}
        self.logs: dict[int, deque] = {}
        self.clock = ServerClock("https://kyfw.12306.cn/otn/leftTicket/init")
        self._state: dict[int, _RunState] = {}
        self._cand_cooldown_until: dict[int, float] = {}  # task_id -> 冷却截止时间戳
        self._cand_fail_count: dict[int, int] = {}        # task_id -> 连续候补失败次数（指数退避用）
        self._cand_cool_logged: dict[int, float] = {}     # task_id -> 上次"冷却中仍在抢票"提示时间
        self._query_fail: dict[int, int] = {}             # task_id -> 连续查询失败次数（退避用）
        # task_id -> {(车次号, 席别key): 黑屋截止}
        self._train_blacklist: dict[int, dict[tuple[str, str], float]] = {}
        self._night_logged: dict[int, bool] = {}          # task_id -> 夜间提示是否已打印
        # 全局下单互斥锁：所有任务共用同一个 12306 登录会话，initDc/afterNate 的
        # 订单上下文存在服务端会话里，并发下单会互相覆盖 → 必须串行
        self.order_lock = asyncio.Lock()

    async def _refresh_pacer(self):
        """全局查询节流：取所有运行中任务的最小间隔（FairTicket 全局起点限速思路）。

        单个任务不再直接改写全局间隔，避免慢任务的间隔覆盖掉其他任务或关键窗口的高频设置。
        """
        try:
            async with AsyncSessionLocal() as session:
                tasks = (
                    await session.execute(select(TicketTask).where(TicketTask.status == "running"))
                ).scalars().all()
            intervals = [max(t.query_interval or DEFAULT_QUERY_INTERVAL, MIN_QUERY_INTERVAL) for t in tasks]
            ip_manager.pacer.set_min_interval(min(intervals or [MIN_QUERY_INTERVAL]))
        except Exception:
            pass

    # ---------- 日志 ----------

    def log(self, task_id: int, level: str, message: str):
        entry = {
            "time": datetime.now(TZ_SH).strftime("%H:%M:%S"),
            "level": level,
            "message": message,
        }
        self.logs.setdefault(task_id, deque(maxlen=300)).append(entry)

    def get_logs(self, task_id: int) -> list[dict]:
        return list(self.logs.get(task_id, []))

    def clock_status(self) -> dict:
        return self.clock.status()

    # ---------- 任务管理 ----------

    async def start_task(self, task_id: int) -> bool:
        if task_id in self.jobs and not self.jobs[task_id].done():
            return False
        async with AsyncSessionLocal() as session:
            task = await session.get(TicketTask, task_id)
            if not task:
                raise ValueError("任务不存在")
            user = await session.get(User, task.user_id)
            if not user or not user.is_logged_in:
                raise ValueError("请先完成 12306 扫码登录")
            task.status = "running"
            task.message = ""
            task.retry_count = 0
            await session.commit()
        self.logs.setdefault(task_id, deque(maxlen=300)).clear()
        self._cand_cooldown_until.pop(task_id, None)
        self._cand_fail_count.pop(task_id, None)
        self._cand_cool_logged.pop(task_id, None)
        self._query_fail[task_id] = 0
        self._train_blacklist.pop(task_id, None)
        self.log(task_id, "info", "任务已启动")
        self.jobs[task_id] = asyncio.create_task(self._run(task_id))
        await self._refresh_pacer()
        return True

    async def stop_task(self, task_id: int, status: str = "stopped") -> bool:
        t = self.jobs.pop(task_id, None)
        if t and not t.done():
            t.cancel()
        self._query_fail.pop(task_id, None)
        self._train_blacklist.pop(task_id, None)
        async with AsyncSessionLocal() as session:
            task = await session.get(TicketTask, task_id)
            if task and task.status == "running":
                task.status = status
                await session.commit()
        self.log(task_id, "info", "任务已停止")
        await self._refresh_pacer()
        return True

    async def resume_tasks(self):
        """重启后恢复运行中的任务。

        - 准点抢票且开售窗口未过：保留 running 并重新拉起协程，从预热阶段续跑，
          避免服务重启/发版导致错过开售瞬间（这是准点任务最不能接受的）。
        - 轮询任务、已过开售窗口的准点任务：改为 paused，交由用户确认后再启动，
          避免重启后用旧状态在后台静默下单。
        """
        async with AsyncSessionLocal() as session:
            tasks = (await session.execute(select(TicketTask).where(TicketTask.status == "running"))).scalars().all()
            resume_ids: list[int] = []
            for t in tasks:
                release_ts = self._release_ts(t) if t.mode == "at_release" else None
                window_open = release_ts is not None and self.clock.now_ts() < release_ts + HOT_WINDOW_SECONDS
                if window_open:
                    resume_ids.append(t.id)
                    self.log(t.id, "info", "服务已重启，准点抢票窗口未到，自动恢复抢票协程")
                else:
                    t.status = "paused"
                    t.message = "服务重启后任务已暂停，请在页面确认后重新启动"
            await session.commit()
        # 协程在 session 关闭后统一拉起，避免 _run 内部再开会话时与当前事务交错
        for task_id in resume_ids:
            self.jobs[task_id] = asyncio.create_task(self._run(task_id))
        if resume_ids:
            await self._refresh_pacer()

    async def shutdown(self):
        for task_id in list(self.jobs.keys()):
            await self.stop_task(task_id)

    async def _set_status(self, task_id: int, status: str, message: str = ""):
        async with AsyncSessionLocal() as session:
            task = await session.get(TicketTask, task_id)
            if not task:
                return
            task.status = status
            if message:
                task.message = message
            await session.commit()

    # ---------- 运行主循环 ----------

    async def _run(self, task_id: int):
        state = _RunState()
        self._state[task_id] = state
        try:
            async with AsyncSessionLocal() as session:
                task = await session.get(TicketTask, task_id)
            if not task:
                return
            if task.mode == "at_release" and task.release_time:
                if not await self._run_release_phase(task_id, task, state):
                    return
            await self._run_poll_phase(task_id, task, state)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.log(task_id, "error", f"任务异常退出: {e}")
            await self._set_status(task_id, "failed", str(e))
        finally:
            self._state.pop(task_id, None)

    async def _ensure_client(self, task: TicketTask):
        """确保登录会话客户端有效（恢复 Cookie）"""
        client = login_service.get_client()
        if client.station_name_to_code:
            return client
        async with AsyncSessionLocal() as session:
            user = await session.get(User, task.user_id)
        try:
            cookies = json.loads(user.cookies or "{}")
        except Exception:
            cookies = {}
        if cookies:
            client.set_cookies(cookies)
        await client.load_stations()
        return client

    async def _check_login(self, task_id: int) -> bool:
        """开售前登录复查：仅当 12306 连续明确返回未登录才判定失效。

        返回 True 表示可以继续抢票（已登录，或只是网络异常/unknown 无法确认）；
        返回 False 表示已确认失效，需要暂停任务。
        """
        client = login_service.get_client()
        invalid_streak = 0
        last_state = "unknown"
        for attempt in range(LOGIN_CHECK_RETRIES):
            try:
                state = await client.check_user_state()
            except Exception:
                state = "unknown"
            last_state = state
            if state == "valid":
                return True
            if state == "invalid":
                invalid_streak += 1
                if invalid_streak >= LOGIN_INVALID_CONFIRM:
                    self.log(task_id, "error", "12306 明确返回登录态已失效，任务暂停，请重新扫码登录后再启动")
                    return False
            # unknown / 单次 invalid：短暂等待后再确认，避免把网络抖动当成失效
            if attempt + 1 < LOGIN_CHECK_RETRIES:
                await asyncio.sleep(LOGIN_CHECK_RETRY_GAP)
        # 重试结束仍无法确认（或只有零星 invalid）→ 当作未失效，继续抢票
        if last_state != "valid":
            self.log(
                task_id, "warn",
                "登录态复查未能确认（网络异常或 12306 返回不明确），继续抢票；下单链路会强校验登录",
            )
        return True

    @staticmethod
    def _release_ts(task: TicketTask) -> float | None:
        """开售时间戳；未设置或格式不正确返回 None"""
        raw = (task.release_time or "").strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(raw, fmt).replace(tzinfo=TZ_SH).timestamp()
            except ValueError:
                continue
        return None

    # ----- 准点抢票：预热阶段 -----

    async def _warmup(self, task_id: int, task: TicketTask, client):
        """开售前完整查询一次：提前探测查询路径并建立连接，避免开售后的第一次查询多绕路"""
        try:
            await client.prepare_query()
            await query_trains(
                client, task.train_date, task.from_station, task.to_station,
                purpose_codes=task.purpose_codes or "ADULT",
            )
            self.log(task_id, "info", "预热查询完成，查询通道已就绪")
        except Exception as e:
            self.log(task_id, "warn", f"预热查询失败（不影响后续抢票）: {e}")

    async def _prefetch_passengers(self, task_id: int, task: TicketTask, state: _RunState, client):
        """提前获取乘车人加密串，下单时无需再查询乘车人（失败则下单时再获取）"""
        try:
            people = await client.query_passengers()
            enc_map = {p["id_no"]: p for p in people}
            missing = [p.get("name") for p in (task.passengers or []) if p.get("id_no") not in enc_map]
            if missing:
                self.log(task_id, "warn", f"乘车人不在账号常用乘车人列表中: {','.join(missing)}，下单时将重新获取")
                return
            state.enc_map = enc_map
            self.log(task_id, "info", "已预取乘车人信息，下单时无需再查询")
        except Exception as e:
            self.log(task_id, "warn", f"预取乘车人失败（下单时会重新获取）: {e}")

    async def _run_release_phase(self, task_id: int, task: TicketTask, state: _RunState) -> bool:
        release_ts = self._release_ts(task)
        if release_ts is None:
            raise ValueError(f"开售时间格式不正确: {task.release_time}")

        client = await self._ensure_client(task)
        release_text = datetime.fromtimestamp(release_ts, TZ_SH).strftime("%Y-%m-%d %H:%M:%S")
        self.log(task_id, "info", f"准点抢票模式，目标开售时间 {release_text}")

        # 校准服务器时间
        if not self.clock.has_synced:
            self.log(task_id, "info", "正在校准 12306 服务器时间...")
            await self.clock.sync(client.client)
            if self.clock.has_synced:
                self.log(task_id, "info", f"时间校准完成，本机偏差 {self.clock.offset:+.3f}s")
            else:
                self.log(task_id, "warn", "时间校准失败，改用本机时间")

        login_at = release_ts - 180
        sync_at = release_ts - 60
        passenger_at = release_ts - 30
        hot_start = release_ts - PRE_QUERY_SECONDS

        # 等待 + 预热
        while True:
            now_ts = self.clock.now_ts()
            if now_ts >= login_at and not state.login_checked:
                state.login_checked = True
                self.log(task_id, "info", "开售前预热：复查登录状态")
                if not await self._check_login(task_id):
                    await self._set_status(task_id, "paused", "登录失效，任务在预热阶段暂停")
                    return False
                await self._warmup(task_id, task, client)
            if now_ts >= sync_at and not state.synced:
                state.synced = True
                self.log(task_id, "info", "开售前预热：二次校准服务器时间")
                await self.clock.sync(client.client)
                if self.clock.has_synced:
                    self.log(task_id, "info", f"最终偏差 {self.clock.offset:+.3f}s")
            if now_ts >= passenger_at and not state.passengers_prefetched:
                state.passengers_prefetched = True
                self.log(task_id, "info", "开售前预热：预取乘车人信息")
                await self._prefetch_passengers(task_id, task, state, client)
            if now_ts >= hot_start:
                break
            await asyncio.sleep(min(max(hot_start - self.clock.now_ts(), 0.05), 1.0))

        # 热身窗口高频查询（开售前 1.5s ~ 开售后 10s）
        hot_end = release_ts + HOT_WINDOW_SECONDS
        self.log(task_id, "info", "进入热身窗口，高频查询中...")
        real_start = time.monotonic()
        max_real_seconds = HOT_WINDOW_SECONDS + PRE_QUERY_SECONDS + 3  # 本机时间偏差过大时防止无限高频
        pacer = ip_manager.pacer
        pacer.set_hot(HOT_QUERY_INTERVAL)  # 关键窗口：临时提速，并让普通轮询查询让路
        try:
            while self.clock.now_ts() < hot_end and time.monotonic() - real_start < max_real_seconds:
                # 关键窗口内不提交候补：把查询和下单机会全部留给直接购票
                found = await self._query_once(task_id, task, client, state, auto_submit=True, urgent=True)
                if found:
                    return True
                await pacer.wait(urgent=True)
        finally:
            pacer.clear_hot()
            await self._refresh_pacer()

        self.log(task_id, "info", "热身窗口结束，转入常态轮询")
        return True

    # ----- 轮询阶段（两种模式共用）-----

    async def _run_poll_phase(self, task_id: int, task: TicketTask, state: _RunState):
        client = await self._ensure_client(task)
        # 不在此处按单个任务设置全局间隔：统一由 _refresh_pacer 取所有运行中任务的最小值
        await self._refresh_pacer()
        retry_count = 0
        stop_dt = self._parse_stop_time(task)
        release_ts = self._release_ts(task) if task.mode == "at_release" else None
        while True:
            async with AsyncSessionLocal() as session:
                t = await session.get(TicketTask, task_id)
                if not t or t.status != "running":
                    self.log(task_id, "info", "任务状态已变更，退出轮询")
                    return
            # 乘车人配置防呆：无乘车人的任务无法下单，直接暂停并给出明确指引
            if not t.passengers:
                self.log(task_id, "warn", "任务未配置乘车人，已自动暂停。请删除该任务并重新创建（创建时需选择乘车人）")
                await self._set_status(task_id, "paused", "未配置乘车人，已自动暂停，请重建任务并选择乘车人")
                return
            # 截止时间（FairTicket STOP_AT 思路）：到点自动停止，防止任务无限跑
            if stop_dt and datetime.now(TZ_SH) >= stop_dt:
                self.log(task_id, "warn", f"已到达任务截止时间 {stop_dt.strftime('%m-%d %H:%M')}，任务自动停止")
                await self._set_status(task_id, "stopped", f"到达截止时间 {stop_dt.strftime('%m-%d %H:%M')} 自动停止")
                await notify.send_all(
                    f"【12306助手】任务已到截止时间",
                    f"{task.train_date} {task.name} 已到截止时间自动停止，未抢到车票。",
                )
                return
            # 12306 夜间维护时段（23:00-06:30）自动静默，避免无效请求
            now_cn = datetime.now(TZ_SH)
            if now_cn.hour >= NIGHT_START_HOUR or (now_cn.hour < NIGHT_END_HOUR) or (
                now_cn.hour == NIGHT_END_HOUR and now_cn.minute < NIGHT_END_MINUTE
            ):
                if not self._night_logged.get(task_id):
                    self.log(task_id, "info", "当前为 12306 夜间维护时段（23:00-06:30），轮询已暂停，服务恢复后自动继续")
                    self._night_logged[task_id] = True
                await asyncio.sleep(60)
                continue
            if self._night_logged.get(task_id):
                self.log(task_id, "info", "12306 服务已恢复，轮询继续")
                self._night_logged[task_id] = False

            # 全局节流 + 随机抖动（节流间隔即任务的查询间隔，不再额外睡眠一个间隔）
            await ip_manager.pacer.wait()
            found = await self._query_once(
                task_id, task, client, state, auto_submit=task.auto_submit, release_ts=release_ts,
            )
            if found:
                return
            retry_count += 1
            if task.max_retry and retry_count >= task.max_retry:
                self.log(task_id, "warn", f"已达最大重试次数 {task.max_retry}，任务结束")
                await self._set_status(task_id, "failed", f"已达最大重试次数 {task.max_retry}")
                return
            # 查询连续失败退避（py12306 思路）：失败越多等得越久，上限 10s
            extra = min(self._query_fail.get(task_id, 0) * 1.0, 10.0)
            if extra:
                await asyncio.sleep(extra)

    @staticmethod
    def _parse_stop_time(task: TicketTask) -> datetime | None:
        """解析任务截止时间（STOP_AT，FairTicket 思路）"""
        raw = (task.stop_time or "").strip()
        if not raw:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(raw, fmt).replace(tzinfo=TZ_SH)
            except ValueError:
                continue
        return None

    # ----- 单轮查询 -----

    async def _query(self, task_id: int, task: TicketTask, client, to_station: str, urgent: bool):
        """查询余票并解析；失败返回 None。关键窗口内使用短超时。"""
        try:
            trains = await query_trains(
                client, task.train_date, task.from_station, to_station,
                purpose_codes=task.purpose_codes or "ADULT",
                timeout=HOT_QUERY_TIMEOUT if urgent else None,
            )
            self._query_fail[task_id] = 0  # 查询成功，清零退避计数
            return trains
        except Exception as e:
            fails = self._query_fail.get(task_id, 0) + 1
            self._query_fail[task_id] = fails
            # 关键窗口内查询很密集，只提示第一次失败，避免刷屏
            if not urgent or fails == 1:
                self.log(task_id, "warn", f"查询失败: {e}")
            return None

    def _not_blacklisted(self, task_id: int, matched: list[tuple]) -> list[tuple]:
        """过滤掉处于失败黑屋中的 (车次, 席别) 组合"""
        black = self._train_blacklist.get(task_id, {})
        now = time.time()
        return [m for m in matched if black.get((m[0].train_no, m[1]), 0) < now]

    async def _resolve_extend_to(self, task_id: int, task: TicketTask, client, trains) -> tuple[str, str] | None:
        """买长乘短：取首选车次（未指定车次时取最早发车的车次）的终到站作为更远的到站"""
        if task.train_codes:
            ref = next((t for t in trains if t.train_code == task.train_codes[0]), None)
        else:
            ref = min(trains, key=lambda t: t.start_time) if trains else None
        if not ref:
            return None
        try:
            route = await client.query_train_route(ref.train_no, task.train_date)
        except Exception as e:
            self.log(task_id, "warn", f"查询经停线路失败，买长乘短暂不可用: {e}")
            return None
        names = [s.get("station_name") for s in route if s.get("station_name")]
        if not names:
            return None
        terminal = names[-1]
        code = client.station_name_to_code.get(terminal)
        return (code, terminal) if code else None

    async def _match_extended(
        self, task_id: int, task: TicketTask, client, trains, state: _RunState, urgent: bool,
    ) -> tuple[list[tuple], tuple[str, str] | None]:
        """直达到站无票时，按同车次更远的到站再查一次余票。

        为控制查询频率，每 EXTEND_QUERY_EVERY 轮才查询一次。
        返回 (命中的组合, 实际购票的到站 (电报码, 站名))。
        """
        if state.extend_to is False or state.round % EXTEND_QUERY_EVERY:
            return [], None
        if state.extend_to is None:
            state.extend_to = await self._resolve_extend_to(task_id, task, client, trains)
            if not state.extend_to:
                state.extend_to = False
                self.log(task_id, "info", "买长乘短：未找到更远的可用到站，该功能对本任务不生效")
                return [], None
        code, name = state.extend_to
        if code == client.resolve_station_code(task.to_station):
            state.extend_to = False
            return [], None
        ext_trains = await self._query(task_id, task, client, code, urgent)
        if ext_trains is None:
            return [], None
        matched = self._not_blacklisted(
            task_id,
            match_seats(
                ext_trains, task.train_codes or [], task.seat_types or [],
                task.time_start or "", task.time_end or "",
            ),
        )
        if matched:
            self.log(task_id, "info", f"直达到站无票，发现可买到更远车站 {name} 的余票（买长乘短，按该到站购票）")
        return matched, (code, name)

    async def _query_once(
        self, task_id: int, task: TicketTask, client, state: _RunState,
        auto_submit: bool, urgent: bool = False, release_ts: float | None = None,
    ) -> bool:
        """单轮查询；命中有票→下单；无票且达到等待时长→提交候补（兜底）。

        返回 True 表示任务应结束（抢到票，或任务被暂停）。
        """
        trains = await self._query(task_id, task, client, task.to_station, urgent)
        if trains is None:
            return False
        state.round += 1
        train_codes = task.train_codes or []
        seat_types = task.seat_types or []
        time_start = task.time_start or ""
        time_end = task.time_end or ""

        matched = self._not_blacklisted(task_id, match_seats(trains, train_codes, seat_types, time_start, time_end))
        # 每轮查询都打一条，明确告诉用户任务在刷票（避免无票静默时看起来像卡死）
        self.log(
            task_id, "info",
            f"第 {state.round} 轮查询：查到 {len(trains)} 个车次，"
            + (f"命中 {len(matched)} 个有票组合" if matched else "目标车次暂无符合条件的余票"),
        )
        buy_to: tuple[str, str] | None = None  # 买长乘短时实际购票到的 (电报码, 站名)

        if not matched and task.extend_destination and auto_submit:
            matched, buy_to = await self._match_extended(task_id, task, client, trains, state, urgent)

        if matched:
            state.no_ticket_rounds = 0  # 本轮有票，重置"连续无票"计数
            if not auto_submit:
                train, seat_key, count = matched[0]
                seat_label = SEAT_KEY_LABELS.get(seat_key, seat_key)
                self.log(task_id, "info", "已关闭自动提交，请前往 12306 手动购票")
                await self._set_status(task_id, "success", f"发现余票: {train.train_code} {seat_label}")
                await notify.send_all(
                    "【12306助手】发现余票",
                    f"{task.train_date} {train.train_code} {task.from_station_name}->{task.to_station_name} "
                    f"{seat_label} 余票 {count}，请尽快手动购票。",
                )
                return True

            # 自动下单：首选失败且属于瞬时失败时，同一轮内紧接着尝试下一个组合
            for train, seat_key, count in matched[:MAX_ORDER_ATTEMPTS_PER_ROUND]:
                seat_label = SEAT_KEY_LABELS.get(seat_key, seat_key)
                self.log(
                    task_id, "success",
                    f"发现余票！{train.train_code} {seat_label} 余{count} "
                    f"({train.start_time}-{train.arrive_time})",
                )
                try:
                    # 全局下单锁：同账号订单上下文串行，防止多任务并发下单互相覆盖
                    async with self.order_lock:
                        result = await buy_ticket(
                            client,
                            train_date=task.train_date,
                            secret_str=train.secret_str,
                            from_name=task.from_station_name or train.from_station,
                            to_name=buy_to[1] if buy_to else (task.to_station_name or train.to_station),
                            train_no=train.train_no,
                            train_code=train.train_code,
                            from_code=client.resolve_station_code(task.from_station),
                            to_code=buy_to[0] if buy_to else client.resolve_station_code(task.to_station),
                            left_ticket=train.secret_str,  # leftTicketStr 以 initDc 为准，此处兜底
                            location_code=train.location_code,
                            seat_type=SEAT_CODES[seat_key],
                            passengers=task.passengers or [],
                            on_progress=lambda step, msg: self.log(task_id, "info", f"[下单] {msg}"),
                            enc_map=state.enc_map,
                        )
                except OrderError as e:
                    if "乘车人" in str(e):
                        state.enc_map = None  # 乘车人信息可能已变化，下次下单重新获取
                    if await self._handle_order_error(task_id, task, train, seat_key, e):
                        return True
                    if e.kind == "other":
                        break  # 非瞬时失败：换其他车次大概率同样失败，等下一轮
                    continue
                else:
                    state.enc_map = result.get("enc_map") or state.enc_map
                    order_id = result["order_id"]
                    self.log(task_id, "success", f"🎉 抢票成功！订单号 {order_id}，请 30 分钟内到 12306 支付")
                    if state.candidate_submitted:
                        self.log(task_id, "info", "本任务此前已提交候补单，如不再需要请到 12306 取消候补")
                    await self._set_status(task_id, "success", f"抢票成功，订单号 {order_id}")
                    await self._save_order(task, train, seat_key, order_id, buy_to)
                    await notify.send_all(
                        "【12306助手】抢票成功！",
                        f"{task.train_date} {train.train_code} {task.from_station_name}->{buy_to[1] if buy_to else task.to_station_name} "
                        f"{seat_label} 抢票成功！\n订单号: {order_id}\n请在 30 分钟内登录 12306 完成支付。",
                    )
                    return True

        # ---------- 候补路径（兜底：无票持续达到设定时长后才提交）----------
        return await self._try_candidate(task_id, task, client, state, trains, urgent, release_ts)

    async def _try_candidate(
        self, task_id: int, task: TicketTask, client, state: _RunState, trains,
        urgent: bool, release_ts: float | None,
    ) -> bool:
        """尝试提交候补。返回 True 表示任务应结束。

        时机规则：
        - 轮询任务：从首次无票起算 candidate_delay 分钟后提交。
        - 准点任务：开售后先专心直接抢票 CANDIDATE_GRACE_SECONDS 秒（票额常分批放出），
          之后仍无票才提交；用户填 0 也至少等观察期。例外：若连续多轮无票且候选车次
          一直开放候补、从无放票迹象（疑似纯候补车次），可在开售后满
          PURE_CANDIDATE_EARLIEST_SECONDS 且连续轮数达标时提前提交。
        """
        if not task.allow_candidate or state.candidate_submitted:
            return False
        if urgent:
            return False  # 开售前后的关键窗口内不提交候补，不占用查询和下单机会
        now = time.time()
        if state.no_ticket_since is None:
            state.no_ticket_since = now
        state.no_ticket_rounds += 1  # 走到这里说明本轮无票（有票分支在 _query_once 已重置）

        # 先收集候选（"无票 + 开放候补"的车次席别），供纯候补识别与最终提交共用
        candidates = collect_candidates(
            trains, task.train_codes or [], task.seat_types or [],
            train_date=task.train_date, time_start=task.time_start or "", time_end=task.time_end or "",
        )
        black = self._train_blacklist.get(task_id, {})
        candidates = [c for c in candidates if black.get((c["train_no"], c["seat_key"]), 0) < now]
        if not candidates:
            return False

        is_release = release_ts is not None
        delay = task.candidate_delay
        delay = DEFAULT_CANDIDATE_DELAY if delay is None else max(int(delay), 0)

        if is_release:
            elapsed = now - release_ts
            grace = CANDIDATE_GRACE_SECONDS
            # 纯候补车次：开售后已过最早时间 + 连续多轮无票 + 候选持续开放候补
            pure_candidate = (
                elapsed >= PURE_CANDIDATE_EARLIEST_SECONDS
                and state.no_ticket_rounds >= PURE_CANDIDATE_MIN_ROUNDS
            )
            wait_until = release_ts + max(delay * 60, grace)
            if now < wait_until and not pure_candidate:
                if not state.candidate_early_announced:
                    state.candidate_early_announced = True
                    remain = max(int((wait_until - now) / 60), 0)
                    self.log(
                        task_id, "info",
                        f"开售后票额分批放出中，先专心直接抢票；约 {remain} 分钟后仍无票将提交候补"
                        f"（确认永不放票的车次会更早提交）",
                    )
                return False
            if pure_candidate and now < wait_until:
                self.log(
                    task_id, "info",
                    "候选车次持续无票且一直开放候补，疑似纯候补车次，提前提交候补",
                )
        else:
            base = state.no_ticket_since
            if now < base + delay * 60:
                if not state.candidate_announced:
                    state.candidate_announced = True
                    remain = max(int((base + delay * 60 - now) / 60), 0)
                    self.log(task_id, "info", f"当前无票，{remain} 分钟后仍无票将自动提交候补")
                return False

        if now < self._cand_cooldown_until.get(task_id, 0):
            # 冷却期间不提交候补，但直接抢票照常进行；节流提示避免"看起来像停了"
            if now - self._cand_cool_logged.get(task_id, 0) >= 60:
                self._cand_cool_logged[task_id] = now
                remain = int(self._cand_cooldown_until[task_id] - now)
                self.log(
                    task_id, "info",
                    f"候补冷却中（约 {remain}s 后重试）——任务仍在正常运行，持续刷余票并直接下单，未停止",
                )
            return False
        cand_desc = ",".join(f"{c['train_code']}({c['seat_code']})" for c in candidates)
        self.log(task_id, "info", f"无票，发现可候补车次: {cand_desc}，提交候补订单")
        try:
            # 全局下单锁：候补确认同样占用同账号订单上下文，与直接下单互斥
            async with self.order_lock:
                result = await buy_candidate_ticket(
                    client,
                    candidates=candidates,
                    passengers=task.passengers or [],
                    on_progress=lambda step, msg: self.log(task_id, "info", f"[候补] {msg}"),
                    enc_map=None,  # 候补是低频关键操作：强制取新鲜乘车人数据，避免预取缓存的 allEncStr 过期
                )
        except Exception as e:
            await self._on_candidate_fail(task_id, str(e))
            if self._is_login_expired(str(e)):
                return True  # 已暂停，任务结束
            return False
        self._cand_cooldown_until.pop(task_id, None)
        self._cand_fail_count.pop(task_id, None)  # 候补成功，重置退避计数
        state.candidate_submitted = True
        trains_str = ",".join(result["trains"])
        reserve_no = result.get("reserve_no") or result.get("order_id") or ""
        self.log(
            task_id, "success",
            f"🎉 候补下单成功！候补单号: {reserve_no}，车次: {trains_str}，"
            f"请 30 分钟内到 12306 支付预付款。任务继续刷直接购票，刷到票后可直接购买；"
            f"如不再需要候补请到 12306 取消",
        )
        await self._set_status(task_id, "running", f"候补已提交（{reserve_no}），继续刷直接购票")
        await self._save_candidate_order(task, result)
        await notify.send_all(
            "【12306助手】候补下单成功！",
            f"{task.train_date} {task.from_station_name}->{task.to_station_name}\n"
            f"候补单号: {reserve_no}\n"
            f"候补车次: {trains_str}\n"
            f"请在 30 分钟内登录 12306 支付预付款，12306 有票后将自动兑现出票。\n"
            f"任务会继续刷直接购票，刷到票后请在 12306 处理不再需要的候补单。",
        )
        return False

    async def _handle_order_error(
        self, task_id: int, task: TicketTask, train, seat_key: str, err: OrderError,
    ) -> bool:
        """处理一次下单失败。返回 True 表示任务应结束（任务已被暂停）。"""
        msg = str(err)
        kind = getattr(err, "kind", "other")
        if kind == "login":
            self.log(task_id, "error", "12306 登录已失效，任务已自动暂停。请重新扫码登录后再启动任务")
            await self._set_status(task_id, "paused", "登录已失效，请重新扫码登录")
            return True
        if kind == "queued_unknown":
            # 确认订单已发出但结果未知：继续抢可能重复下单，暂停任务等人工核对
            self.log(
                task_id, "error",
                f"{msg}。任务已暂停：请先到 12306「未完成订单」核对，确认没有待支付订单后再重新启动任务",
            )
            await self._set_status(task_id, "paused", "下单结果未知，请先到 12306 核对订单后再启动")
            await notify.send_all(
                "【12306助手】下单结果待确认",
                f"{task.train_date} {train.train_code} 下单后未收到明确结果，任务已暂停。\n"
                f"请先到 12306 核对是否有待支付订单，确认后再决定是否重新启动任务。",
            )
            return True
        seconds = BLACKLIST_SECONDS.get(kind, BLACKLIST_SECONDS["other"])
        self._train_blacklist.setdefault(task_id, {})[(train.train_no, seat_key)] = time.time() + seconds
        reason = BLACKLIST_REASON.get(kind, "其他原因")
        if seconds >= 600:
            self.log(task_id, "error", f"下单失败（{reason}）: {msg}，10 分钟内不再尝试 {train.train_code} 该席别")
        else:
            self.log(task_id, "warn", f"下单失败（{reason}）: {msg}，{seconds} 秒后恢复尝试 {train.train_code} 该席别")
        return False

    @staticmethod
    def _is_login_expired(msg: str) -> bool:
        return "登录" in msg and ("失效" in msg or "过期" in msg or "未登录" in msg)

    async def _on_candidate_fail(self, task_id: int, msg: str):
        """候补失败分类提示 + 进入冷却；登录失效则自动暂停任务。"""
        if self._is_login_expired(msg):
            self.log(task_id, "error", "12306 登录已失效，任务已自动暂停。请重新扫码登录后再启动任务")
            await self._set_status(task_id, "paused", "登录已失效，请重新扫码登录")
            return
        if "冲突" in msg:
            # 账号已有同行程车票时 12306 直接拒绝生成候补单，重试无意义
            self.log(
                task_id, "error",
                f"候补未生成：{msg}。12306 未创建候补单；账号已有同行程车票时会持续拒绝候补。"
                f"任务未停止，继续直接抢票；候补 10 分钟内不再重试",
            )
            self._cand_cooldown_until[task_id] = time.time() + self.CANDIDATE_COOLDOWN_MAX_SECONDS
            self._cand_cool_logged.pop(task_id, None)
            return
        # 连续失败指数退避：60s → 120s → 240s → ... 封顶 600s，避免容量限制反复重试触发风控
        fails = self._cand_fail_count.get(task_id, 0) + 1
        self._cand_fail_count[task_id] = fails
        cooldown = min(
            self.CANDIDATE_COOLDOWN_SECONDS * (2 ** (fails - 1)),
            self.CANDIDATE_COOLDOWN_MAX_SECONDS,
        )
        if "候补订单较多" in msg or "更换车次" in msg or "排队人数" in msg:
            self.log(
                task_id, "warn",
                f"候补排队拥挤（非账号问题）：{msg}"
                f"——已进入 {cooldown}s 冷却（连续第 {fails} 次，冷却自动延长），之后自动重试；"
                f"任务未停止，继续正常刷余票并直接下单；建议增加备选车次/席别提高成功率",
            )
        else:
            self.log(
                task_id, "error",
                f"候补下单失败: {msg}（{cooldown}s 后自动重试，任务继续直接抢票）",
            )
        self._cand_cooldown_until[task_id] = time.time() + cooldown
        self._cand_cool_logged.pop(task_id, None)  # 冷却状态变化，允许立即给出一次提示

    async def _save_candidate_order(self, task: TicketTask, result: dict):
        async with AsyncSessionLocal() as session:
            seat_labels = [
                SEAT_KEY_LABELS.get(k, k) for k in result.get("seat_keys", [])
            ]
            reserve_no = result.get("reserve_no") or result.get("order_id") or ""
            record = OrderRecord(
                user_id=task.user_id,
                task_id=task.id,
                order_id=reserve_no,
                train_code=",".join(result["trains"]),
                train_date=task.train_date,
                from_station_name=task.from_station_name,
                to_station_name=task.to_station_name,
                seat_types=seat_labels,
                passengers=[p.get("name") for p in (task.passengers or [])],
                status="候补待支付",
                message=f"候补单号 {reserve_no} 已提交，请及时支付预付款，12306 有票后自动兑现出票",
            )
            session.add(record)
            await session.commit()

    async def _save_order(self, task: TicketTask, train, seat_key: str, order_id: str, buy_to=None):
        async with AsyncSessionLocal() as session:
            record = OrderRecord(
                user_id=task.user_id,
                task_id=task.id,
                order_id=order_id,
                train_code=train.train_code,
                train_date=task.train_date,
                from_station_name=task.from_station_name,
                to_station_name=buy_to[1] if buy_to else task.to_station_name,
                seat_types=[SEAT_KEY_LABELS.get(seat_key, seat_key)],
                passengers=[p.get("name") for p in (task.passengers or [])],
                status="待支付",
                message=(
                    f"买长乘短：车票到站 {buy_to[1]}，实际在 {task.to_station_name} 下车。" if buy_to else ""
                ) + f"{train.start_time} 开车，历时 {train.duration}",
            )
            session.add(record)
            await session.commit()


scheduler = GrabScheduler()
