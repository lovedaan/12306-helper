"""抢票调度器。

两种模式：
- poll       轮询刷票：按固定间隔轮询余票，命中即下单
- at_release 准点抢票：围绕开售时刻预热（前3分钟复查登录、前1分钟校时），
             开售前 1.5s 进入热身高频查询（0.25s），开售后 10s 内热身窗口高频，
             之后转常态间隔轮询（借鉴 12306FairTicket 策略）
"""
import asyncio
import time
from collections import deque
from datetime import datetime, timedelta

from sqlalchemy import select

from app.core.clock import TZ_SH, ServerClock
from app.core.database import AsyncSessionLocal
from app.models.models import OrderRecord, TicketTask, User
from app.services import notify
from app.services.ip_manager import ip_manager
from app.services.login_service import login_service
from app.services.order_service import buy_candidate_ticket, buy_ticket
from app.services.query_service import (
    CODE_LABELS,
    SEAT_CODES,
    collect_candidates,
    match_seats,
    query_trains,
)

# 12306 服务时段（夜间维护不可查询）：23:00 - 次日 06:30 自动暂停轮询
NIGHT_START_HOUR = 23
NIGHT_END_HOUR = 6
NIGHT_END_MINUTE = 30
ORDER_FAIL_BLACKLIST_SECONDS = 600  # 下单失败车次黑屋时长（秒）

HOT_QUERY_INTERVAL = 0.25      # 热身窗口查询间隔
PRE_QUERY_SECONDS = 1.5        # 开售前热身查询起点
HOT_WINDOW_SECONDS = 10.0      # 开售后热身窗口时长
MIN_QUERY_INTERVAL = 1.0       # 常态查询最小间隔


def _status_label(status: str) -> str:
    return {
        "pending": "待启动", "running": "运行中", "paused": "已暂停",
        "success": "已成功", "failed": "已失败", "stopped": "已停止",
    }.get(status, status)


class GrabScheduler:
    CANDIDATE_COOLDOWN_SECONDS = 60  # 候补提交失败后的冷却时间，防止高频重试触发风控

    def __init__(self):
        self.jobs: dict[int, asyncio.Task] = {}
        self.logs: dict[int, deque] = {}
        self.clock = ServerClock("https://kyfw.12306.cn/otn/leftTicket/init")
        self._cand_cooldown_until: dict[int, float] = {}  # task_id -> 冷却截止时间戳
        self._query_fail: dict[int, int] = {}             # task_id -> 连续查询失败次数（退避用）
        self._train_blacklist: dict[int, dict[str, float]] = {}  # task_id -> {train_no: 黑屋截止}
        self._night_logged: dict[int, bool] = {}          # task_id -> 夜间提示是否已打印

    async def _refresh_pacer(self):
        """全局查询节流：取所有运行中任务的最小间隔（FairTicket 全局起点限速思路）"""
        try:
            async with AsyncSessionLocal() as session:
                tasks = (
                    await session.execute(select(TicketTask).where(TicketTask.status == "running"))
                ).scalars().all()
            intervals = [max(t.query_interval or 2.0, MIN_QUERY_INTERVAL) for t in tasks] or [MIN_QUERY_INTERVAL]
            ip_manager.pacer.set_min_interval(min(intervals))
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
        self._query_fail[task_id] = 0
        self.log(task_id, "info", "任务已启动")
        self.jobs[task_id] = asyncio.create_task(self._run(task_id))
        await self._refresh_pacer()
        return True

    async def stop_task(self, task_id: int, status: str = "stopped") -> bool:
        t = self.jobs.pop(task_id, None)
        if t and not t.done():
            t.cancel()
        self._query_fail.pop(task_id, None)
        async with AsyncSessionLocal() as session:
            task = await session.get(TicketTask, task_id)
            if task and task.status == "running":
                task.status = status
                await session.commit()
        self.log(task_id, "info", "任务已停止")
        await self._refresh_pacer()
        return True

    async def resume_tasks(self):
        """重启后恢复运行中的任务"""
        async with AsyncSessionLocal() as session:
            tasks = (await session.execute(select(TicketTask).where(TicketTask.status == "running"))).scalars().all()
            for t in tasks:
                t.status = "paused"
            await session.commit()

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
        try:
            async with AsyncSessionLocal() as session:
                task = await session.get(TicketTask, task_id)
            if not task:
                return
            if task.mode == "at_release" and task.release_time:
                ok = await self._run_release_phase(task_id, task)
                if not ok:
                    return
            await self._run_poll_phase(task_id, task)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.log(task_id, "error", f"任务异常退出: {e}")
            await self._set_status(task_id, "failed", str(e))

    async def _ensure_client(self, task: TicketTask):
        """确保登录会话客户端有效（恢复 Cookie）"""
        client = login_service.get_client()
        if client.station_name_to_code:
            return client
        async with AsyncSessionLocal() as session:
            user = await session.get(User, task.user_id)
        import json
        try:
            cookies = json.loads(user.cookies or "{}")
        except Exception:
            cookies = {}
        if cookies:
            client.set_cookies(cookies)
        await client.load_stations()
        return client

    async def _check_login(self, task_id: int) -> bool:
        client = login_service.get_client()
        ok = await client.check_user()
        if not ok:
            self.log(task_id, "error", "12306 登录态已失效，任务暂停，请重新扫码登录后再启动")
        return ok

    # ----- 准点抢票：预热阶段 -----

    async def _run_release_phase(self, task_id: int, task: TicketTask) -> bool:
        release_str = task.release_time.strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                release_dt = datetime.strptime(release_str, fmt).replace(tzinfo=TZ_SH)
                break
            except ValueError:
                continue
        else:
            raise ValueError(f"开售时间格式不正确: {release_str}")

        release_ts = release_dt.timestamp()
        client = await self._ensure_client(task)
        self.log(task_id, "info", f"准点抢票模式，目标开售时间 {release_dt.strftime('%Y-%m-%d %H:%M:%S')}")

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
        hot_start = release_ts - PRE_QUERY_SECONDS

        # 等待 + 预热
        while True:
            now_ts = self.clock.now_ts()
            if now_ts >= login_at and not getattr(self, f"_login_checked_{task_id}", False):
                setattr(self, f"_login_checked_{task_id}", True)
                self.log(task_id, "info", "开售前预热：复查登录状态")
                if not await self._check_login(task_id):
                    await self._set_status(task_id, "paused", "登录失效，任务在预热阶段暂停")
                    return False
            if now_ts >= sync_at and not getattr(self, f"_synced_{task_id}", False):
                setattr(self, f"_synced_{task_id}", True)
                self.log(task_id, "info", "开售前预热：二次校准服务器时间")
                await self.clock.sync(client.client)
                if self.clock.has_synced:
                    self.log(task_id, "info", f"最终偏差 {self.clock.offset:+.3f}s")
            if now_ts >= hot_start:
                break
            await asyncio.sleep(min(max(release_ts - self.clock.now_ts(), 0.05), 1.0))

        # 热身窗口高频查询（开售前 1.5s ~ 开售后 10s）
        hot_end = release_ts + HOT_WINDOW_SECONDS
        self.log(task_id, "info", "进入热身窗口，高频查询中...")
        ip_manager.pacer.set_min_interval(HOT_QUERY_INTERVAL)  # 热身窗口临时提速
        while self.clock.now_ts() < hot_end:
            found = await self._query_once(task_id, task, client, auto_submit=True)
            if found:
                return True
            await ip_manager.pacer.wait()

        self.log(task_id, "info", "热身窗口结束，转入常态轮询")
        await self._refresh_pacer()
        return True

    # ----- 轮询阶段（两种模式共用）-----

    async def _run_poll_phase(self, task_id: int, task: TicketTask):
        client = await self._ensure_client(task)
        interval = max(task.query_interval or 2.0, MIN_QUERY_INTERVAL)
        ip_manager.pacer.set_min_interval(interval)
        retry_count = 0
        stop_dt = self._parse_stop_time(task)
        while True:
            async with AsyncSessionLocal() as session:
                t = await session.get(TicketTask, task_id)
                if not t or t.status != "running":
                    self.log(task_id, "info", "任务状态已变更，退出轮询")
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

            await ip_manager.pacer.wait()  # 全局节流 + 随机抖动
            found = await self._query_once(task_id, task, client, auto_submit=task.auto_submit)
            if found:
                return
            retry_count += 1
            if task.max_retry and retry_count >= task.max_retry:
                self.log(task_id, "warn", f"已达最大重试次数 {task.max_retry}，任务结束")
                await self._set_status(task_id, "failed", f"已达最大重试次数 {task.max_retry}")
                return
            # 查询连续失败退避（py12306 思路）：失败越多睡得越久，上限 10s
            extra = min(self._query_fail.get(task_id, 0) * 1.0, 10.0)
            await asyncio.sleep(interval + extra)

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

    async def _query_once(self, task_id: int, task: TicketTask, client, auto_submit: bool) -> bool:
        """单轮查询；命中有票→直接下单；无票/下单失败且开启候补→自动提交候补。
        返回 True 表示任务应结束。"""
        try:
            trains = await query_trains(
                client, task.train_date, task.from_station, task.to_station,
                purpose_codes=task.purpose_codes or "ADULT",
            )
            self._query_fail[task_id] = 0  # 查询成功，清零退避计数
        except Exception as e:
            self._query_fail[task_id] = self._query_fail.get(task_id, 0) + 1
            self.log(task_id, "warn", f"查询失败: {e}")
            return False

        matched = match_seats(trains, task.train_codes or [], task.seat_types or [])
        # 下单失败的黑屋车次本轮跳过（testerSunshine 小黑屋思路，10 分钟后自动出屋）
        black = self._train_blacklist.get(task_id, {})
        now_ts = time.time()
        matched = [m for m in matched if black.get(m[0].train_no, 0) < now_ts]
        if matched:
            train, seat_key, count = matched[0]
            seat_label = CODE_LABELS.get(SEAT_CODES.get(seat_key, ""), seat_key)
            self.log(
                task_id, "success",
                f"发现余票！{train.train_code} {seat_label} 余{count} "
                f"({train.start_time}-{train.arrive_time})",
            )

            if not auto_submit:
                self.log(task_id, "info", "已关闭自动提交，请前往 12306 手动购票")
                await self._set_status(task_id, "success", f"发现余票: {train.train_code} {seat_label}")
                await notify.send_all(
                    "【12306助手】发现余票",
                    f"{task.train_date} {train.train_code} {task.from_station_name}->{task.to_station_name} "
                    f"{seat_label} 余票 {count}，请尽快手动购票。",
                )
                return True

            # 自动下单
            try:
                result = await buy_ticket(
                    client,
                    train_date=task.train_date,
                    secret_str=train.secret_str,
                    from_name=task.from_station_name or train.from_station,
                    to_name=task.to_station_name or train.to_station,
                    train_no=train.train_no,
                    train_code=train.train_code,
                    from_code=client.resolve_station_code(task.from_station),
                    to_code=client.resolve_station_code(task.to_station),
                    left_ticket=train.secret_str,  # leftTicketStr 以 initDc 为准，此处兜底
                    location_code=train.location_code,
                    seat_type=SEAT_CODES[seat_key],
                    passengers=task.passengers or [],
                    on_progress=lambda step, msg: self.log(task_id, "info", f"[下单] {msg}"),
                )
            except Exception as e:
                self.log(task_id, "error", f"下单失败: {e}")
                # 下单失败的车次拉入黑屋 10 分钟，避免轮询反复命中反复失败（testerSunshine 小黑屋思路）
                self._train_blacklist.setdefault(task_id, {})[train.train_no] = (
                    time.time() + ORDER_FAIL_BLACKLIST_SECONDS
                )
                if self._is_login_expired(str(e)):
                    self.log(task_id, "error", "12306 登录已失效，任务已自动暂停。请重新扫码登录后再启动任务")
                    await self._set_status(task_id, "paused", "登录已失效，请重新扫码登录")
                    return True
                if not task.allow_candidate:
                    return False
                self.log(task_id, "info", "按任务配置自动转候补...")
            else:
                order_id = result["order_id"]
                self.log(task_id, "success", f"🎉 抢票成功！订单号 {order_id}，请 30 分钟内到 12306 支付")
                await self._set_status(task_id, "success", f"抢票成功，订单号 {order_id}")
                await self._save_order(task, train, seat_key, order_id)
                await notify.send_all(
                    "【12306助手】抢票成功！",
                    f"{task.train_date} {train.train_code} {task.from_station_name}->{task.to_station_name} "
                    f"{seat_label} 抢票成功！\n订单号: {order_id}\n请在 30 分钟内登录 12306 完成支付。",
                )
                return True

        # ---------- 候补路径（无票 / 直接下单失败后转候补）----------
        if task.allow_candidate:
            # 冷却期内跳过候补提交（只继续轮询余票），避免高频重试触发风控
            if time.time() < self._cand_cooldown_until.get(task_id, 0):
                return False
            candidates = collect_candidates(
                trains, task.train_codes or [], task.seat_types or [],
                train_date=task.train_date,
            )
            # 黑屋车次的候补同样跳过
            candidates = [c for c in candidates if black.get(c["train_no"], 0) < now_ts]
            if candidates:
                cand_desc = ",".join(f"{c['train_code']}({c['seat_code']})" for c in candidates)
                self.log(task_id, "info", f"无余票，发现可候补车次: {cand_desc}，提交候补订单")
                try:
                    result = await buy_candidate_ticket(
                        client,
                        candidates=candidates,
                        passengers=task.passengers or [],
                        on_progress=lambda step, msg: self.log(task_id, "info", f"[候补] {msg}"),
                    )
                except Exception as e:
                    await self._on_candidate_fail(task_id, str(e))
                    if self._is_login_expired(str(e)):
                        return True  # 已暂停，任务结束
                    return False
                self._cand_cooldown_until.pop(task_id, None)
                trains_str = ",".join(result["trains"])
                self.log(
                    task_id, "success",
                    f"🎉 候补下单成功！车次: {trains_str}，"
                    f"请 30 分钟内到 12306 支付预付款，之后由 12306 自动兑现出票",
                )
                await self._set_status(task_id, "success", f"候补下单成功: {trains_str}")
                await self._save_candidate_order(task, result)
                await notify.send_all(
                    "【12306助手】候补下单成功！",
                    f"{task.train_date} {task.from_station_name}->{task.to_station_name}\n"
                    f"候补车次: {trains_str}\n"
                    f"请在 30 分钟内登录 12306 支付预付款，12306 有票后将自动兑现出票。",
                )
                return True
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
        if "候补订单较多" in msg or "更换车次" in msg or "排队人数" in msg:
            self.log(
                task_id, "warn",
                f"候补排队拥挤（非账号问题）：{msg}"
                f"——已进入 {self.CANDIDATE_COOLDOWN_SECONDS}s 冷却，之后自动重试；"
                f"建议增加备选车次/席别提高成功率",
            )
        else:
            self.log(task_id, "error", f"候补下单失败: {msg}（{self.CANDIDATE_COOLDOWN_SECONDS}s 后自动重试）")
        self._cand_cooldown_until[task_id] = time.time() + self.CANDIDATE_COOLDOWN_SECONDS

    async def _save_candidate_order(self, task: TicketTask, result: dict):
        async with AsyncSessionLocal() as session:
            seat_labels = [
                CODE_LABELS.get(SEAT_CODES.get(k, ""), k) for k in result.get("seat_keys", [])
            ]
            record = OrderRecord(
                user_id=task.user_id,
                task_id=task.id,
                order_id="",
                train_code=",".join(result["trains"]),
                train_date=task.train_date,
                from_station_name=task.from_station_name,
                to_station_name=task.to_station_name,
                seat_types=seat_labels,
                passengers=[p.get("name") for p in (task.passengers or [])],
                status="候补待支付",
                message="候补订单已提交，请及时支付预付款，12306 有票后自动兑现出票",
            )
            session.add(record)
            await session.commit()

    async def _save_order(self, task: TicketTask, train, seat_key: str, order_id: str):
        async with AsyncSessionLocal() as session:
            record = OrderRecord(
                user_id=task.user_id,
                task_id=task.id,
                order_id=order_id,
                train_code=train.train_code,
                train_date=task.train_date,
                from_station_name=task.from_station_name,
                to_station_name=task.to_station_name,
                seat_types=[CODE_LABELS.get(SEAT_CODES.get(seat_key, ""), seat_key)],
                passengers=[p.get("name") for p in (task.passengers or [])],
                status="待支付",
                message=f"{train.start_time} 开车，历时 {train.duration}",
            )
            session.add(record)
            await session.commit()


scheduler = GrabScheduler()
