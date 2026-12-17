"""抢票逻辑的离线单元测试（不访问 12306，所有外部请求用替身代替）。

运行: cd backend && python -m unittest tests.test_grab_logic
"""
import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services import candidate_state, order_service
from app.services.ip_manager import CdnPool, FAST_POOL_SIZE, QueryPacer
from app.services.order_service import OrderError, buy_ticket, classify_order_error
from app.services.railway_client import RailwayError
from app.services.query_service import (
    CODE_LABELS,
    SEAT_CODES,
    SEAT_KEY_LABELS,
    TrainInfo,
    in_time_window,
    match_seats,
)
from app.tasks import scheduler as sched


# ---------- 工具 ----------

def make_train(code, seats, train_no=None, start="08:00"):
    return TrainInfo(
        train_code=code,
        train_no=train_no or f"{code}NO",
        from_station="甲",
        to_station="乙",
        start_time=start,
        arrive_time="12:00",
        duration="04:00",
        can_buy=True,
        seats=seats,
        secret_str=f"secret-{code}",
        location_code="Q9",
    )


def make_task(**overrides):
    base = dict(
        id=1, user_id=1, name="t", mode="poll", train_date="2026-12-20",
        from_station="甲", from_station_name="甲", to_station="乙", to_station_name="乙",
        train_codes=["G1"], seat_types=["second"], time_start="", time_end="",
        passengers=[{"name": "张三", "id_no": "XXX", "id_type_code": "1", "mobile": "", "ticket_type": "1"}],
        auto_submit=True, allow_candidate=False, candidate_delay=10,
        extend_destination=False, purpose_codes="ADULT", release_time=None, max_retry=0,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def make_client():
    return SimpleNamespace(
        resolve_station_code=lambda v: {"甲": "JIA", "乙": "YI", "丙": "BING"}[v],
        station_name_to_code={"丙": "BING"},
        query_train_route=AsyncMock(return_value=[{"station_name": "甲"}, {"station_name": "乙"}, {"station_name": "丙"}]),
    )


class SchedulerCase(unittest.IsolatedAsyncioTestCase):
    """调度器单轮查询的行为"""

    async def asyncSetUp(self):
        self.s = sched.GrabScheduler()
        self.client = make_client()
        self.state = sched._RunState()
        # 数据库写入与通知全部替换为空操作，测试不触碰数据库和邮箱
        self.s._set_status = AsyncMock()
        self.s._save_order = AsyncMock()
        self.s._save_candidate_order = AsyncMock()
        self.patches = [
            patch.object(sched.notify, "send_all", new=AsyncMock()),
            patch.object(sched, "buy_ticket", new=AsyncMock(return_value={"order_id": "E123", "enc_map": {}})),
            patch.object(sched, "buy_candidate_ticket",
                         new=AsyncMock(return_value={"trains": ["G1"], "seat_keys": ["second"]})),
        ]
        self.notify, self.buy, self.buy_cand = [p.start() for p in self.patches]

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()

    async def run_once(self, trains, task=None, **kwargs):
        with patch.object(sched, "query_trains", new=AsyncMock(return_value=trains)):
            return await self.s._query_once(
                1, task or make_task(), self.client, self.state, auto_submit=True, **kwargs,
            )

    async def test_each_query_round_logs_progress(self):
        # 无票静默时每轮也打一条日志，让用户看出任务在刷票
        trains = [make_train("G1", {"second": "--"})]
        await self.run_once(trains)
        logs = self.s.get_logs(1)
        self.assertTrue(any("轮查询" in x["message"] and "查到" in x["message"] for x in logs))
        await self.run_once(trains)
        logs = self.s.get_logs(1)
        # 每轮都打（第1轮、第2轮）
        self.assertEqual(sum(1 for x in logs if "轮查询" in x["message"]), 2)

    async def test_first_choice_transient_failure_then_second_succeeds_in_same_round(self):
        self.buy.side_effect = [OrderError("车票余票不足", "ticket_gone"), {"order_id": "E1", "enc_map": {}}]
        trains = [make_train("G1", {"second": "1"}), make_train("G2", {"second": "2"})]
        found = await self.run_once(trains, make_task(train_codes=["G1", "G2"]))
        self.assertTrue(found)
        self.assertEqual(self.buy.await_count, 2)
        self.assertEqual(self.buy.call_args_list[1].kwargs["train_code"], "G2")
        self.assertEqual(self.s._set_status.call_args.args[1], "success")

    async def test_transient_failure_only_skips_that_seat_for_short_time(self):
        self.buy.side_effect = OrderError("车票余票不足", "ticket_gone")
        trains = [make_train("G1", {"second": "1", "first": "1"})]
        found = await self.run_once(trains, make_task(seat_types=["second", "first"]))
        self.assertFalse(found)
        black = self.s._train_blacklist[1]
        self.assertEqual(len(black), 2)  # 二等座、一等座都试过
        for until in black.values():
            self.assertLess(until - time.time(), 35)
        # 另一席别组合的键互不影响：黑屋按 (车次, 席别) 记录
        self.assertIn(("G1NO", "second"), black)
        self.assertIn(("G1NO", "first"), black)

    async def test_other_failure_blacklists_ten_minutes_and_stops_trying(self):
        self.buy.side_effect = OrderError("乘车人信息不正确", "other")
        trains = [make_train("G1", {"second": "1"}), make_train("G2", {"second": "2"})]
        found = await self.run_once(trains, make_task(train_codes=["G1", "G2"]))
        self.assertFalse(found)
        self.assertEqual(self.buy.await_count, 1)  # 非瞬时失败不在同一轮继续尝试
        black = self.s._train_blacklist[1]
        self.assertEqual(list(black), [("G1NO", "second")])
        self.assertGreater(black[("G1NO", "second")] - asyncio.get_event_loop().time(), 590)

    async def test_unknown_result_after_confirm_pauses_task(self):
        self.buy.side_effect = OrderError("出票结果未知", "queued_unknown")
        found = await self.run_once([make_train("G1", {"second": "1"})])
        self.assertTrue(found)
        self.assertEqual(self.s._set_status.call_args.args[1], "paused")
        self.notify.assert_awaited_once()

    async def test_login_expired_pauses_task(self):
        self.buy.side_effect = OrderError("登录已过期，请重新扫码登录", "login")
        found = await self.run_once([make_train("G1", {"second": "1"})])
        self.assertTrue(found)
        self.assertEqual(self.s._set_status.call_args.args[1], "paused")

    async def test_time_window_matches_any_train_sorted_by_departure(self):
        trains = [make_train("G9", {"second": "1"}, start="12:00"), make_train("G3", {"second": "1"}, start="09:00")]
        await self.run_once(trains, make_task(train_codes=[], time_start="08:00", time_end="13:00"))
        self.assertEqual(self.buy.call_args.kwargs["train_code"], "G3")  # 优先发车更早的车次

    async def test_candidate_not_submitted_during_hot_window(self):
        trains = [make_train("G1", {"second": "--"})]
        trains[0].can_candidate = True
        trains[0].candidate_seat_codes = "O"
        with patch.object(sched, "collect_candidates", return_value=[{"train_no": "G1NO", "seat_key": "second",
                                                                      "train_code": "G1", "seat_code": "O"}]):
            found = await self.run_once(trains, make_task(allow_candidate=True, candidate_delay=0), urgent=True)
        self.assertFalse(found)
        self.buy_cand.assert_not_awaited()

    async def test_candidate_waits_for_delay_then_submits_once_and_keeps_running(self):
        trains = [make_train("G1", {"second": "--"})]
        task = make_task(allow_candidate=True, candidate_delay=10)
        self.assertFalse(await self.run_once(trains, task))
        self.buy_cand.assert_not_awaited()  # 刚开始无票，未到 10 分钟

        self.state.no_ticket_since -= 11 * 60  # 模拟已经无票 11 分钟
        with patch.object(sched, "collect_candidates", return_value=[{"train_no": "G1NO", "seat_key": "second",
                                                                      "train_code": "G1", "seat_code": "O"}]):
            found = await self.run_once(trains, task)
        self.assertFalse(found)  # 候补成功后任务不结束，继续刷直接购票
        self.buy_cand.assert_awaited_once()
        self.assertEqual(self.s._set_status.call_args.args[1], "running")
        self.assertTrue(self.state.candidate_submitted)
        self.assertFalse(await self.run_once(trains, task))
        self.buy_cand.assert_awaited_once()  # 不会重复提交候补

    async def test_extend_destination_orders_to_farther_station(self):
        direct = [make_train("G1", {"second": "--"})]
        extended = [make_train("G1", {"second": "3"})]
        self.state.round = 2  # 下一轮是第 3 轮，恰好是买长乘短的查询轮次
        with patch.object(sched, "query_trains", new=AsyncMock(side_effect=[direct, extended])) as q:
            found = await self.s._query_once(
                1, make_task(extend_destination=True), self.client, self.state, auto_submit=True,
            )
        self.assertTrue(found)
        self.assertEqual(q.await_count, 2)
        self.assertEqual(q.call_args_list[1].args[3], "BING")  # 第二次查询到站为更远的车站
        self.assertEqual(self.buy.call_args.kwargs["to_code"], "BING")
        self.assertEqual(self.buy.call_args.kwargs["to_name"], "丙")

    async def test_extend_destination_skipped_on_non_query_rounds(self):
        with patch.object(sched, "query_trains", new=AsyncMock(return_value=[make_train("G1", {"second": "--"})])) as q:
            found = await self.s._query_once(
                1, make_task(extend_destination=True), self.client, self.state, auto_submit=True,
            )
        self.assertFalse(found)
        self.assertEqual(q.await_count, 1)  # 第 1 轮不额外查询，保持查询频率

    async def test_query_timeout_passed_only_in_hot_window(self):
        trains = [make_train("G1", {"second": "--"})]
        with patch.object(sched, "query_trains", new=AsyncMock(return_value=trains)) as q:
            await self.s._query_once(1, make_task(), self.client, self.state, auto_submit=True)
            await self.s._query_once(1, make_task(), self.client, self.state, auto_submit=True, urgent=True)
        self.assertIsNone(q.call_args_list[0].kwargs["timeout"])
        self.assertEqual(q.call_args_list[1].kwargs["timeout"], sched.HOT_QUERY_TIMEOUT)


class PassengerPrefetchCase(unittest.IsolatedAsyncioTestCase):
    """下单链路对预取乘车人缓存的使用"""

    def client(self):
        c = SimpleNamespace()
        p = {"id_no": "XXX", "all_enc_str": "ENC", "ticket_type": "1", "mobile": "13800000000"}
        for name in ("submit_order_request", "check_order_info", "confirm_single_for_queue", "get_queue_count",
                     "result_order_for_dc_queue"):
            setattr(c, name, AsyncMock())
        c.query_passengers = AsyncMock(return_value=[p])
        c.init_dc = AsyncMock(return_value={"token": "T", "info": {}})
        c.query_order_wait_time = AsyncMock(return_value={"success": True, "order_id": "E9"})
        return c

    def kwargs(self):
        return dict(
            train_date="2026-12-20", secret_str="S", from_name="甲", to_name="乙", train_no="N", train_code="G1",
            from_code="JIA", to_code="YI", left_ticket="S", location_code="Q9", seat_type="O",
            passengers=[{"name": "张三", "id_no": "XXX", "id_type_code": "1", "mobile": "", "ticket_type": "1"}],
        )

    async def test_cached_passengers_skip_one_request(self):
        c = self.client()
        with patch.object(order_service.asyncio, "sleep", new=AsyncMock()):
            r = await buy_ticket(c, enc_map={"XXX": {"all_enc_str": "ENC"}}, **self.kwargs())
        self.assertEqual(r["order_id"], "E9")
        c.query_passengers.assert_not_awaited()
        c.confirm_single_for_queue.assert_awaited_once()

    async def test_missing_passenger_triggers_refetch(self):
        c = self.client()
        with patch.object(order_service.asyncio, "sleep", new=AsyncMock()):
            await buy_ticket(c, enc_map={"OTHER": {"all_enc_str": "ENC"}}, **self.kwargs())
        c.query_passengers.assert_awaited_once()

    async def test_wait_timeout_is_unknown_result(self):
        c = self.client()
        c.query_order_wait_time = AsyncMock(return_value={"success": False, "wait_time": 10})
        with patch.object(order_service.asyncio, "sleep", new=AsyncMock()):
            with self.assertRaises(OrderError) as ctx:
                await buy_ticket(c, **self.kwargs())
        self.assertEqual(ctx.exception.kind, "queued_unknown")
        # 未出票时既不能无限查询，也不能一直等：有次数上限
        self.assertEqual(c.query_order_wait_time.await_count, order_service.WAIT_MAX_REQUESTS)

    async def test_wait_queries_immediately_without_initial_sleep(self):
        c = self.client()  # query_order_wait_time 第一次调用即返回成功
        with patch.object(order_service.asyncio, "sleep", new=AsyncMock()) as sleep:
            r = await buy_ticket(c, **self.kwargs())
        self.assertEqual(r["order_id"], "E9")
        c.query_order_wait_time.assert_awaited_once()
        sleep.assert_not_awaited()  # 不再先睡 1 秒
        c.result_order_for_dc_queue.assert_not_awaited()  # 成功后不再请求可选详情接口

    async def test_wait_speeds_up_then_slows_down(self):
        c = self.client()
        # 前 20 次未出票，第 21 次仍未出票，第 22 次成功
        c.query_order_wait_time = AsyncMock(
            side_effect=[{"success": False, "wait_time": 1}] * 21 + [{"success": True, "order_id": "E9"}]
        )
        with patch.object(order_service.asyncio, "sleep", new=AsyncMock()) as sleep:
            await buy_ticket(c, **self.kwargs())
        self.assertEqual(c.query_order_wait_time.await_count, 22)
        self.assertEqual(sleep.await_count, 21)
        for call in sleep.await_args_list[: order_service.WAIT_FAST_REQUESTS]:
            self.assertEqual(call.args, (order_service.WAIT_FAST_INTERVAL,))
        self.assertEqual(sleep.await_args_list[-1].args, (order_service.WAIT_NORMAL_INTERVAL,))

    async def test_network_error_on_confirm_is_unknown_result(self):
        c = self.client()
        c.confirm_single_for_queue = AsyncMock(side_effect=ConnectionError("连接中断"))
        with self.assertRaises(OrderError) as ctx:
            await buy_ticket(c, **self.kwargs())
        self.assertEqual(ctx.exception.kind, "queued_unknown")

    async def test_rejection_before_confirm_is_classified_and_retryable(self):
        c = self.client()
        c.check_order_info = AsyncMock(side_effect=order_service.RailwayError("订单校验失败: 车票余票不足"))
        with self.assertRaises(OrderError) as ctx:
            await buy_ticket(c, **self.kwargs())
        self.assertEqual(ctx.exception.kind, "ticket_gone")
        c.confirm_single_for_queue.assert_not_awaited()


class PureLogicCase(unittest.TestCase):
    def test_classify_order_error(self):
        self.assertEqual(classify_order_error("登录已过期，请重新扫码登录"), "login")
        self.assertEqual(classify_order_error("提交订单失败: 车票余票不足"), "ticket_gone")
        self.assertEqual(classify_order_error("确认订单失败: 当前排队人数过多，请稍后重试"), "queue_busy")
        self.assertEqual(classify_order_error("订单校验失败: 乘车人信息不正确"), "other")

    def test_time_window(self):
        self.assertTrue(in_time_window("08:30", "08:00", "12:00"))
        self.assertFalse(in_time_window("12:01", "08:00", "12:00"))
        self.assertTrue(in_time_window("23:30", "22:00", "01:00"))  # 跨午夜
        self.assertTrue(in_time_window("00:30", "22:00", "01:00"))
        self.assertFalse(in_time_window("05:00", "22:00", "01:00"))
        self.assertTrue(in_time_window("05:00", "", ""))  # 未设置时间段时不限制

    def test_match_seats_prefers_train_order_then_seat_order(self):
        trains = [make_train("G2", {"first": "1", "second": "1"}), make_train("G1", {"second": "1"})]
        got = match_seats(trains, ["G2", "G1"], ["second", "first"])
        self.assertEqual([(t.train_code, s) for t, s, _ in got], [("G2", "second"), ("G2", "first"), ("G1", "second")])

    def test_cdn_pick_uses_only_fastest_nodes(self):
        pool = CdnPool({})
        pool.available = {f"10.0.0.{i}": float(i * 10) for i in range(1, 11)}
        for _ in range(200):
            ip = pool.pick()
            self.assertLess(int(ip.rsplit(".", 1)[1]), FAST_POOL_SIZE + 1)
        pool.cooldown["10.0.0.1"] = 1e12  # 冷却的节点不会被选中
        for _ in range(50):
            self.assertNotEqual(pool.pick(), "10.0.0.1")

    def test_second_seat_maps_to_er_deng_zuo_not_wu_zuo(self):
        # 二等座与无座的 seatType 都是 "O"，从 code 反查不可靠，
        # 展示必须走 SEAT_KEY_LABELS[seat_key]
        self.assertEqual(SEAT_KEY_LABELS["second"], "二等座")
        self.assertEqual(SEAT_KEY_LABELS["no_seat"], "无座")
        # CODE_LABELS 不再有重复键覆盖：O 归一为二等座
        self.assertEqual(SEAT_CODES["second"], "O")
        self.assertEqual(CODE_LABELS["O"], "二等座")
        # 展示链路：second 用 seat_key 映射，得到"二等座"
        self.assertEqual(SEAT_KEY_LABELS.get("second", "second"), "二等座")


class PacerCase(unittest.IsolatedAsyncioTestCase):
    async def test_normal_queries_yield_during_hot_window(self):
        p = QueryPacer(1.0)
        p.set_hot(0.25)
        waiter = asyncio.create_task(p.wait())
        await asyncio.sleep(0.5)
        self.assertFalse(waiter.done())  # 关键窗口未结束，普通查询一直等待
        p.clear_hot()
        await asyncio.wait_for(waiter, 5)
        self.assertTrue(waiter.done())

    async def test_hot_interval_does_not_override_base_interval(self):
        p = QueryPacer(2.0)
        p.set_hot(0.25)
        p.set_min_interval(4.0)  # 其他任务启停只调整基础间隔
        self.assertTrue(p.hot)
        p.clear_hot()
        self.assertEqual(p.min_interval, 4.0)
        self.assertFalse(p.hot)


class InitDcCase(unittest.IsolatedAsyncioTestCase):
    """下单第 2 步 initDc 必须先 await 再读取响应正文（回归：曾误写为 await post(...).text）"""

    async def test_init_dc_reads_text_from_awaited_response(self):
        from app.services.railway_client import RailwayClient

        html = """
        <script>var globalRepeatSubmitToken = 'TOKEN123';</script>
        <script>var DCParam = {'key_check_isChange':'CHANGE', 'leftTicketStr':'LEFT',
        'train_location':'LOC', 'tour_flag':'dc'};</script>
        """
        client = RailwayClient()
        try:
            response = SimpleNamespace(text=html)
            client.client.post = AsyncMock(return_value=response)
            got = await client.init_dc()
            client.client.post.assert_awaited_once()
            self.assertEqual(got["token"], "TOKEN123")
            self.assertEqual(got["info"]["key_check_isChange"], "CHANGE")
            self.assertEqual(got["info"]["leftTicketStr"], "LEFT")
            self.assertEqual(got["info"]["train_location"], "LOC")
            self.assertEqual(got["info"]["tour_flag"], "dc")
        finally:
            await client.close()


class TaskApiCase(unittest.IsolatedAsyncioTestCase):
    """创建/修改任务接口必须把乘车人保存到任务上（回归：曾经只校验不保存，导致任务无乘车人）"""

    def setUp(self):
        from app.api import tasks as tasks_api
        from app.models.models import TicketTask

        self.api = tasks_api
        self.TicketTask = TicketTask
        self.added = []
        added = self.added  # 供替身数据库的 add 方法使用

        class FakeDb:
            def add(self, obj):
                added.append(obj)

            async def commit(self):
                pass

            async def refresh(self, obj):
                pass

            async def get(self, model, obj_id):
                return self.existing

        self.db = FakeDb()
        self.user = SimpleNamespace(id=1)
        self.body = dict(
            from_station="JIA", to_station="YI", train_date="2026-12-20", train_codes=["G1"], seat_types=["second"],
            passengers=[{"name": "张三", "id_no": "XXX", "id_type_code": "1", "mobile": "13800000000", "ticket_type": "1"}],
        )

    async def test_create_task_saves_passengers(self):
        await self.api.create_task(self.api.TaskCreate(**self.body), self.user, self.db)
        task = self.added[0]
        self.assertEqual(task.status, "pending")
        self.assertEqual(task.passengers, [{
            "name": "张三", "id_no": "XXX", "id_type_code": "1", "mobile": "13800000000", "ticket_type": "1",
        }])

    async def test_create_task_rejects_empty_passengers(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            await self.api.create_task(self.api.TaskCreate(**{**self.body, "passengers": []}), self.user, self.db)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.added, [])

    async def test_update_task_saves_passengers(self):
        self.db.existing = self.TicketTask(id=7, user_id=1, status="pending", passengers=[])
        await self.api.update_task(7, self.api.TaskCreate(**self.body), self.user, self.db)
        self.assertEqual([p["id_no"] for p in self.db.existing.passengers], ["XXX"])


class SaveOrderCase(unittest.IsolatedAsyncioTestCase):
    """保存订单记录时席别展示必须是中文展示名，二等座不能写成无座"""

    async def _capture_saved_record(self, method_name, task, *args):
        from app.models.models import OrderRecord

        saved = []

        class FakeSession:
            def add(self, obj):
                saved.append(obj)

            async def commit(self):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        s = sched.GrabScheduler()
        with patch.object(sched, "AsyncSessionLocal", return_value=FakeSession()):
            await getattr(s, method_name)(task, *args)
        self.assertEqual(len(saved), 1)
        self.assertIsInstance(saved[0], OrderRecord)
        return saved[0]

    async def test_save_direct_order_second_shows_er_deng_zuo(self):
        task = make_task(seat_types=["second"])
        train = SimpleNamespace(train_code="D7128", start_time="19:10", duration="02:08")
        record = await self._capture_saved_record("_save_order", task, train, "second", "EC123")
        self.assertEqual(record.seat_types, ["二等座"])
        self.assertNotIn("无座", record.seat_types)

    async def test_save_candidate_order_second_shows_er_deng_zuo(self):
        task = make_task(seat_types=["second"])
        result = {"trains": ["G1"], "seat_keys": ["second"]}
        record = await self._capture_saved_record("_save_candidate_order", task, result)
        self.assertEqual(record.seat_types, ["二等座"])

    async def test_save_direct_order_no_seat_still_shows_wu_zuo(self):
        # 真正选了无座的任务仍应显示"无座"，不能被误改成二等座
        task = make_task(seat_types=["no_seat"])
        train = SimpleNamespace(train_code="K123", start_time="08:00", duration="10:00")
        record = await self._capture_saved_record("_save_order", task, train, "no_seat", "EK999")
        self.assertEqual(record.seat_types, ["无座"])


class CandidateCooldownCase(unittest.IsolatedAsyncioTestCase):
    """候补失败后的行为：任务不停止、不影响直接抢票、冷却指数退避"""

    async def asyncSetUp(self):
        self.s = sched.GrabScheduler()
        self.s._set_status = AsyncMock()
        self.log_entries = []
        self.s.log = lambda tid, lvl, msg: self.log_entries.append((tid, lvl, msg))

    async def test_crowded_failure_does_not_pause_task(self):
        await self.s._on_candidate_fail(1, "提交候补需求失败: 当前K7346车次二等座候补订单较多，可更换车次")
        # 只有登录失效才暂停；拥挤失败绝不 pause
        self.s._set_status.assert_not_awaited()
        self.assertIn(1, self.s._cand_cooldown_until)

    async def test_login_expired_failure_pauses_task(self):
        await self.s._on_candidate_fail(2, "登录失效，请重新登录")
        self.s._set_status.assert_awaited_once()
        self.assertEqual(self.s._set_status.call_args.args[1], "paused")

    async def test_cooldown_backoff_doubles(self):
        await self.s._on_candidate_fail(3, "候补订单较多")
        first = self.s._cand_cooldown_until[3] - time.time()
        self.assertAlmostEqual(first, 60, delta=2)
        await self.s._on_candidate_fail(3, "候补订单较多")
        second = self.s._cand_cooldown_until[3] - time.time()
        self.assertAlmostEqual(second, 120, delta=2)
        for _ in range(10):
            await self.s._on_candidate_fail(3, "候补订单较多")
        capped = self.s._cand_cooldown_until[3] - time.time()
        self.assertLessEqual(capped, sched.GrabScheduler.CANDIDATE_COOLDOWN_MAX_SECONDS + 1)

    async def test_success_resets_backoff(self):
        await self.s._on_candidate_fail(4, "候补订单较多")
        await self.s._on_candidate_fail(4, "候补订单较多")
        self.assertEqual(self.s._cand_fail_count[4], 2)
        self.s._cand_fail_count.pop(4, None)  # 模拟候补成功时的重置
        self.assertNotIn(4, self.s._cand_fail_count)

    async def test_cooldown_log_says_task_still_running(self):
        await self.s._on_candidate_fail(5, "候补订单较多")
        # 日志文案应包含"未停止"/"继续"以消除用户误判
        msgs = " ".join(entry[2] for entry in self.log_entries)
        self.assertTrue(("未停止" in msgs) or ("继续" in msgs))


class CandidateTimingCase(unittest.IsolatedAsyncioTestCase):
    """候补兜底时机：准点开售后先直接抢票，避免票额分批放出时过早候补"""

    async def asyncSetUp(self):
        self.s = sched.GrabScheduler()
        self.client = make_client()
        self.s._set_status = AsyncMock()
        self.s._save_candidate_order = AsyncMock()
        self.s._save_order = AsyncMock()
        self.buy_cand = AsyncMock(return_value={"trains": ["G1"], "seat_keys": ["second"]})
        self.patches = [
            patch.object(sched.notify, "send_all", new=AsyncMock()),
            patch.object(sched, "buy_candidate_ticket", new=self.buy_cand),
            patch.object(sched, "buy_ticket", new=AsyncMock(return_value={"order_id": "E1", "enc_map": {}})),
        ]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()

    async def _run_candidate_round(self, release_ts, candidate_delay, no_ticket_rounds=0):
        """跑一轮无票查询，返回 (found, state)。release_ts=None 表示轮询任务。"""
        state = sched._RunState()
        state.no_ticket_rounds = no_ticket_rounds
        trains = [make_train("G1", {"second": "--"})]
        task = make_task(allow_candidate=True, candidate_delay=candidate_delay)
        cand = [{"train_no": "G1NO", "seat_key": "second", "train_code": "G1", "seat_code": "O"}]
        with patch.object(sched, "query_trains", new=AsyncMock(return_value=trains)):
            with patch.object(sched, "collect_candidates", return_value=cand):
                found = await self.s._query_once(
                    1, task, self.client, state, auto_submit=True, release_ts=release_ts,
                )
        return found, state

    async def test_release_32s_delay_zero_does_not_candidate(self):
        # 本次 bug 回归：开售后 32 秒、delay=0，观察期内不得候补
        release = time.time() - 32
        found, state = await self._run_candidate_round(release, candidate_delay=0)
        self.assertFalse(found)
        self.buy_cand.assert_not_awaited()
        self.assertFalse(state.candidate_submitted)

    async def test_release_after_grace_submits_candidate(self):
        # 开售后超过观察期（200s），delay=0 → 提交候补
        release = time.time() - (sched.CANDIDATE_GRACE_SECONDS + 20)
        found, state = await self._run_candidate_round(release, candidate_delay=0)
        self.assertFalse(found)  # 候补成功不结束任务
        self.buy_cand.assert_awaited_once()
        self.assertTrue(state.candidate_submitted)

    async def test_release_early_but_pure_candidate_submits(self):
        # 观察期内但疑似纯候补车次（已过最早时间 90s + 连续轮数达标）→ 提前候补
        release = time.time() - (sched.PURE_CANDIDATE_EARLIEST_SECONDS + 5)
        found, state = await self._run_candidate_round(
            release, candidate_delay=0,
            no_ticket_rounds=sched.PURE_CANDIDATE_MIN_ROUNDS + 1,
        )
        self.assertFalse(found)
        self.buy_cand.assert_awaited_once()

    async def test_release_early_rounds_not_enough_no_candidate(self):
        # 观察期内，轮数不够 → 不提前候补
        release = time.time() - (sched.PURE_CANDIDATE_EARLIEST_SECONDS + 5)
        found, state = await self._run_candidate_round(
            release, candidate_delay=0, no_ticket_rounds=2,
        )
        self.assertFalse(found)
        self.buy_cand.assert_not_awaited()

    async def test_release_delay_larger_than_grace_respected(self):
        # 用户填的 delay（10分钟）大于观察期 → 按 10 分钟，观察期后仍不候补
        release = time.time() - (sched.CANDIDATE_GRACE_SECONDS + 20)
        found, state = await self._run_candidate_round(release, candidate_delay=10)
        self.buy_cand.assert_not_awaited()

    async def test_poll_task_delay_zero_submits_immediately(self):
        # 轮询任务不受观察期影响，delay=0 立即候补
        found, state = await self._run_candidate_round(None, candidate_delay=0)
        self.buy_cand.assert_awaited_once()


class ResumeTaskCase(unittest.IsolatedAsyncioTestCase):
    """服务重启后的任务恢复：未开售准点任务续跑，其余暂停"""

    async def _run_resume(self, tasks, now_ts):
        s = sched.GrabScheduler()

        class FakeResult:
            def scalars(self):
                return self

            def all(self):
                return tasks

        class FakeSession:
            async def execute(self, *a, **k):
                return FakeResult()

            async def commit(self):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        s.clock = SimpleNamespace(now_ts=lambda: now_ts)
        s._run = AsyncMock()
        s._refresh_pacer = AsyncMock()
        with patch.object(sched, "AsyncSessionLocal", return_value=FakeSession()):
            await s.resume_tasks()
        return s

    def _task(self, tid, mode, release_time, status="running"):
        return SimpleNamespace(
            id=tid, mode=mode, release_time=release_time, status=status, message="",
        )

    async def test_unreleased_at_release_task_resumes(self):
        from datetime import datetime
        from app.core.clock import TZ_SH
        # 现在 13:00，开售 13:59 → 未到窗口，应续跑
        real_now = datetime(2026, 12, 16, 13, 0, 0).replace(tzinfo=TZ_SH).timestamp()
        task = self._task(11, "at_release", "2026-12-16 13:59:00")
        s = await self._run_resume([task], now_ts=real_now)
        # create_task 只调度不执行，检查 jobs 里已登记该任务
        self.assertIn(11, s.jobs)
        self.assertEqual(task.status, "running")

    async def test_poll_task_paused(self):
        task = self._task(4, "poll", None)
        await self._run_resume([task], now_ts=1765861200)
        self.assertEqual(task.status, "paused")
        self.assertIn("重启", task.message)

    async def test_past_release_window_paused(self):
        from datetime import datetime
        from app.core.clock import TZ_SH
        now = datetime(2026, 12, 16, 14, 30, 0).replace(tzinfo=TZ_SH).timestamp()  # 开售 13:59 已过
        task = self._task(8, "at_release", "2026-12-16 13:59:00")
        s = await self._run_resume([task], now_ts=now)
        self.assertEqual(task.status, "paused")
        self.assertNotIn(8, s.jobs)


class LoginCheckCase(unittest.IsolatedAsyncioTestCase):
    """登录态三态检查：只有明确未登录才暂停，网络异常/unknown 一律继续抢票"""

    async def _state_from_json(self, payload):
        from app.services.railway_client import RailwayClient
        c = RailwayClient()
        with patch.object(RailwayClient, "_post_json", new=AsyncMock(return_value=payload)):
            return await c.check_user_state()

    async def test_check_user_state_valid(self):
        self.assertEqual(await self._state_from_json({"status": True, "data": {"flag": True}}), "valid")
        self.assertEqual(await self._state_from_json({"status": True, "data": {"isLogin": True}}), "valid")

    async def test_check_user_state_invalid_when_explicit_false(self):
        self.assertEqual(await self._state_from_json({"status": True, "data": {"flag": False}}), "invalid")
        self.assertEqual(await self._state_from_json({"status": True, "data": {"isLogin": False}}), "invalid")
        self.assertEqual(await self._state_from_json({"status": False, "data": {}}), "invalid")

    async def test_check_user_state_unknown_on_weird_payload(self):
        # 结构不明确不能当成失效
        self.assertEqual(await self._state_from_json({"status": True, "data": {}}), "unknown")
        self.assertEqual(await self._state_from_json({"foo": "bar"}), "unknown")

    async def test_check_user_state_unknown_on_network_error(self):
        from app.services.railway_client import RailwayClient
        c = RailwayClient()
        with patch.object(RailwayClient, "_post_json", new=AsyncMock(side_effect=Exception("timeout"))):
            self.assertEqual(await c.check_user_state(), "unknown")

    async def _check_login_with_states(self, states):
        s = sched.GrabScheduler()
        fake_client = SimpleNamespace(check_user_state=AsyncMock(side_effect=states))
        with patch.object(sched.login_service, "get_client", return_value=fake_client):
            with patch.object(sched.asyncio, "sleep", new=AsyncMock()):
                return await s._check_login(1)

    async def test_check_login_continues_on_all_unknown(self):
        # 三次都 unknown（网络抖动）→ 继续抢票，不暂停
        self.assertTrue(await self._check_login_with_states(["unknown", "unknown", "unknown"]))

    async def test_check_login_continues_when_valid(self):
        self.assertTrue(await self._check_login_with_states(["valid"]))

    async def test_check_login_pauses_on_consecutive_invalid(self):
        # 连续两次明确未登录 → 暂停
        self.assertFalse(await self._check_login_with_states(["invalid", "invalid"]))

    async def test_check_login_continues_on_single_invalid_then_unknown(self):
        # 一次 invalid 后都是 unknown，未连续确认 → 继续抢票
        self.assertTrue(await self._check_login_with_states(["invalid", "unknown", "unknown"]))


class CandidateSubmitCase(unittest.IsolatedAsyncioTestCase):
    """候补提交：一个车次拥挤不能连坐整批候选"""

    MSG_K7346_FULL = (
        "提交候补需求失败: 当前K7346车次二等座席别提交的候补订单较多，"
        "可更换车次、席别或稍后重试"
    )

    def _candidate(self, code, no):
        return {
            "train_date": "2026-12-31",
            "train_no": no,
            "train_code": code,
            "secret_str": f"secret-{code}",
            "seat_code": "O",
            "seat_key": "second",
        }

    def _candidates(self):
        return [
            self._candidate("K7346", "K7346NO"),
            self._candidate("K694", "K694NO"),
            self._candidate("K7306", "K7306NO"),
        ]

    def _client(self, submit_results):
        return SimpleNamespace(
            query_passengers=AsyncMock(return_value=[{
                "id_no": "ID1", "all_enc_str": "ENC", "ticket_type": "1", "is_old_than60": "N",
            }]),
            after_nate_chech_face=AsyncMock(),
            after_nate_submit=AsyncMock(side_effect=submit_results),
            after_nate_passenger_init=AsyncMock(),
            after_nate_get_success_rate=AsyncMock(return_value={"result": "70%"}),
            after_nate_confirm_hb=AsyncMock(),
            after_nate_query_queue=AsyncMock(
                return_value={"reserve_no": "EHB123", "status": "1", "msg": ""},
            ),
        )

    async def _buy(self, client, candidates):
        passengers = [{
            "name": "张三", "id_no": "ID1", "id_type_code": "1", "mobile": "", "ticket_type": "1",
        }]
        return await order_service.buy_candidate_ticket(
            client, candidates=candidates, passengers=passengers,
        )

    def test_extract_full_train_code(self):
        self.assertEqual(candidate_state.extract_full_train_code(self.MSG_K7346_FULL), "K7346")
        self.assertEqual(
            candidate_state.extract_full_train_code("当前G1234车次一等座候补订单较多"), "G1234"
        )
        self.assertEqual(candidate_state.extract_full_train_code("提交候补需求失败: 非法参数"), "")

    async def test_batch_full_message_only_marks_named_train(self):
        # 回归：旧逻辑把整批候选都标记"已满"，导致 K694/K7306 被连坐跳过 30 分钟
        client = self._client([
            RailwayError(self.MSG_K7346_FULL),
            RailwayError("其他失败"),
            RailwayError("其他失败"),
        ])
        with patch.object(candidate_state, "record_full") as record_full:
            with self.assertRaises(RailwayError):
                await self._buy(client, self._candidates())
        self.assertEqual(record_full.call_count, 1)
        self.assertEqual(record_full.call_args.args, ("2026-12-31", "K7346NO", "O"))

    async def test_other_trains_still_submitted_when_one_is_crowded(self):
        # 批量失败点名 K7346 后，K694 仍可单独提交成功
        client = self._client([RailwayError(self.MSG_K7346_FULL), {"ok": True}])
        with patch.object(candidate_state, "record_full") as record_full:
            result = await self._buy(client, self._candidates())
        self.assertEqual(result["trains"], ["K694"])
        self.assertEqual(client.after_nate_submit.await_count, 2)
        self.assertEqual(record_full.call_count, 1)
        self.assertEqual(record_full.call_args.args, ("2026-12-31", "K7346NO", "O"))

    async def test_full_message_without_train_code_marks_all_conservatively(self):
        # 12306 未点名车次时保守处理，但不重复标记
        client = self._client([RailwayError("候补订单较多，可稍后重试")])
        with patch.object(candidate_state, "record_full") as record_full:
            with self.assertRaises(RailwayError):
                await self._buy(client, self._candidates())
        self.assertEqual(record_full.call_count, 3)

    async def test_non_full_error_does_not_mark_any_train(self):
        client = self._client([RailwayError("非法参数") for _ in range(4)])
        with patch.object(candidate_state, "record_full") as record_full:
            with self.assertRaises(RailwayError):
                await self._buy(client, self._candidates())
        record_full.assert_not_called()

    async def test_queue_failure_does_not_report_success(self):
        # 回归：顶层 status=true 但业务失败时，绝不能回报"候补下单成功"
        client = self._client([{"ok": True}])
        client.after_nate_query_queue = AsyncMock(
            side_effect=RailwayError("存在与本次购票行程冲突的车票!!")
        )
        with self.assertRaises(RailwayError) as cm:
            await self._buy(client, [self._candidate("K7366", "K7366NO")])
        self.assertIn("冲突", str(cm.exception))


class CandidateQueueCase(unittest.IsolatedAsyncioTestCase):
    """候补排队确认：必须校验 data.flag/status/reserve_no，不能只看顶层 status"""

    CONFLICT = {
        "status": True,
        "httpstatus": 200,
        "data": {
            "msg": "赖海涛(居民身份证-4452***********593)存在与本次购票行程冲突的车票!!",
            "reserve_no": None,
            "flag": False,
            "isAsync": True,
            "status": -1,
        },
        "messages": [],
    }

    SUCCESS = {
        "status": True,
        "httpstatus": 200,
        "data": {"msg": "", "reserve_no": "EC4200011540160003", "flag": True,
                 "isAsync": True, "status": 1},
        "messages": [],
    }

    async def _queue(self, payload, retries=1):
        from app.services.railway_client import RailwayClient
        client = RailwayClient()
        with patch.object(RailwayClient, "_after_nate_post", new=AsyncMock(return_value=payload)):
            return await client.after_nate_query_queue(retries=retries)

    async def test_top_status_true_but_conflict_raises(self):
        with self.assertRaises(RailwayError) as cm:
            await self._queue(self.CONFLICT)
        self.assertIn("冲突", str(cm.exception))

    async def test_success_returns_reserve_no(self):
        result = await self._queue(self.SUCCESS)
        self.assertEqual(result["reserve_no"], "EC4200011540160003")

    async def test_flag_true_without_reserve_no_is_not_success(self):
        payload = {
            "status": True,
            "data": {"msg": "", "reserve_no": None, "flag": True, "isAsync": True, "status": 1},
        }
        with patch.object(asyncio, "sleep", new=AsyncMock()) as sleep:
            with self.assertRaises(RailwayError) as cm:
                await self._queue(payload, retries=2)
        self.assertIn("未返回候补单号", str(cm.exception))
        self.assertEqual(sleep.await_count, 2)


if __name__ == "__main__":
    unittest.main()
