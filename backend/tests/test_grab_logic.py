"""抢票逻辑的离线单元测试（不访问 12306，所有外部请求用替身代替）。

运行: cd backend && python -m unittest tests.test_grab_logic
"""
import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services import order_service
from app.services.ip_manager import CdnPool, FAST_POOL_SIZE, QueryPacer
from app.services.order_service import OrderError, buy_ticket, classify_order_error
from app.services.query_service import TrainInfo, in_time_window, match_seats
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


if __name__ == "__main__":
    unittest.main()
