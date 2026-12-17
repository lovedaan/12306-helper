"""下单服务：完整 7 步下单链。

submitOrderRequest → initDc → checkOrderInfo → getQueueCount → confirmSingleForQueue
→ queryOrderWaitTime 快速轮询出票；拿到 orderId 即视为成功，不再请求订单详情
"""
import asyncio
import time
from datetime import datetime

from app.core.config import settings
from app.services import candidate_state
from app.services.railway_client import RailwayClient, RailwayError

BED_LEVEL_ORDER_NUM = "0" * 30

# 确认订单后的出票结果轮询：确认后立即查询，前 5 秒 0.25s，之后 0.5s；
# 20 次快速查询 + 110 次常规查询约 60 秒，另有次数上限和单调时钟总超时双保护。
WAIT_FAST_REQUESTS = 20
WAIT_FAST_INTERVAL = 0.25
WAIT_NORMAL_INTERVAL = 0.5
WAIT_MAX_REQUESTS = 130
WAIT_TIMEOUT_SECONDS = 60.0


class OrderError(RailwayError):
    """下单失败（带分类，供调度器决定黑屋时长或暂停任务）。

    kind:
      login          登录失效 → 暂停任务
      ticket_gone    余票不足等瞬时失败 → 短暂黑屋后重试
      queue_busy     排队拥挤/系统繁忙 → 短暂黑屋后重试
      queued_unknown 确认订单已发出但结果未知 → 暂停任务，人工核对订单
      other          其他失败 → 按原策略黑屋 10 分钟
    """

    def __init__(self, msg: str, kind: str = "other"):
        super().__init__(msg)
        self.kind = kind


def classify_order_error(msg: str) -> str:
    """根据 12306 返回的错误文案判断失败类型"""
    m = msg or ""
    if "登录" in m and ("失效" in m or "过期" in m or "未登录" in m):
        return "login"
    if any(k in m for k in ("余票不足", "没有足够的车票", "车票已售完", "已售罄")):
        return "ticket_gone"
    if any(k in m for k in ("排队人数", "系统繁忙", "繁忙", "稍后重试", "请稍后")):
        return "queue_busy"
    return "other"


def to_js_date(date_str: str) -> str:
    """12306 getQueueCount 需要 JS Date 格式：Mon Jan 01 2026 00:00:00 GMT+0800 (中国标准时间)"""
    d = datetime.strptime(date_str, "%Y-%m-%d")
    weekday = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][d.weekday()]
    month = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][d.month - 1]
    return f"{weekday} {month} {d.day:02d} {d.year} 00:00:00 GMT+0800 (中国标准时间)"


def build_passenger_strs(seat_type: str, passengers: list[dict], enc_map: dict[str, dict]) -> tuple[str, str]:
    """构建 passengerTicketStr / oldPassengerStr。

    passengers: 任务里配置的乘车人 [{name, id_no, id_type_code, mobile, ticket_type}]
    enc_map: {身份证号: {all_enc_str, ticket_type, ...}} 来自 12306 乘车人查询
    """
    ticket_parts: list[str] = []
    old_parts: list[str] = []
    for p in passengers:
        info = enc_map.get(p["id_no"])
        if not info:
            raise RailwayError(f"乘车人 {p['name']} 不在账号常用乘车人列表中")
        ticket_type = str(p.get("ticket_type") or info.get("ticket_type") or "1")
        mobile = p.get("mobile") or info.get("mobile") or ""
        # {seatType},0,{ticket_type},{姓名},{证件类型},{证件号},{手机号},N,{allEncStr}
        ticket_parts.append(
            f"{seat_type},0,{ticket_type},{p['name']},{p['id_type_code']},{p['id_no']},{mobile},N,"
            f"{info['all_enc_str']}"
        )
        # {姓名},{证件类型},{证件号},{乘客类型}_
        old_parts.append(f"{p['name']},{p['id_type_code']},{p['id_no']},{ticket_type}_")
    return "_".join(ticket_parts), "".join(old_parts)


async def buy_ticket(
    client: RailwayClient,
    *,
    train_date: str,
    secret_str: str,
    from_name: str,
    to_name: str,
    train_no: str,
    train_code: str,
    from_code: str,
    to_code: str,
    left_ticket: str,
    location_code: str,
    seat_type: str,
    passengers: list[dict],
    on_progress=None,
    enc_map: dict[str, dict] | None = None,
) -> dict:
    """执行完整下单流程，成功返回 {order_id, enc_map}。

    on_progress(step, message) 回调用于日志。
    enc_map 为调度器开售前预取的乘车人信息缓存（{证件号: 乘车人信息}）；
    传入且包含全部乘车人时可省去一次"查询乘车人"请求。失败统一抛出 OrderError。
    """
    step = on_progress or (lambda s, m: None)

    # 1. 乘车人信息拿 allEncStr：优先用预取缓存，缺失或不含任务乘车人时才重新查询
    try:
        if enc_map is None or any(p["id_no"] not in enc_map for p in passengers):
            step("passengers", "获取乘车人信息")
            passengers_12306 = await client.query_passengers()
            enc_map = {p["id_no"]: p for p in passengers_12306}

        # 2. 构建乘车人串并校验（放在提交订单之前：乘车人不匹配时不会产生任何订单请求）
        passenger_ticket_str, old_passenger_str = build_passenger_strs(seat_type, passengers, enc_map)
    except RailwayError as e:
        raise OrderError(str(e), classify_order_error(str(e))) from e
    except Exception as e:
        raise OrderError(f"获取乘车人信息失败: {e}", "other") from e

    try:
        # 3. 提交订单
        step("submit", f"提交订单 {train_code}")
        await client.submit_order_request(secret_str, train_date, from_name, to_name)

        # 4. initDc 提取令牌
        step("init", "初始化订单页面")
        init = await client.init_dc()
        token = init["token"]
        info = init["info"]
        train_location = info.get("train_location") or location_code
        key_check_is_change = info.get("key_check_isChange", "")
        left_ticket_str = info.get("leftTicketStr", "") or left_ticket
        tour_flag = info.get("tour_flag") or "dc"

        step("check", "校验订单信息")
        await client.check_order_info(token, passenger_ticket_str, old_passenger_str, tour_flag)

        # 5. 排队信息（失败不阻断）
        step("queue", "查询排队情况")
        await client.get_queue_count(
            token=token,
            train_date_js=to_js_date(train_date),
            train_no=train_no,
            station_train_code=train_code,
            seat_type=seat_type,
            from_code=from_code,
            to_code=to_code,
            left_ticket=left_ticket,
            train_location=train_location,
        )
    except RailwayError as e:
        # 以上任一步失败时，确认订单尚未发出，没有产生待支付订单
        raise OrderError(str(e), classify_order_error(str(e))) from e
    except Exception as e:
        raise OrderError(f"下单请求失败: {e}", "other") from e

    # 6. 确认下单（不可逆）。发出之后任何结果未知的情况都不能盲目重试
    step("confirm", "提交确认订单")
    try:
        await client.confirm_single_for_queue(
            token=token,
            passenger_ticket_str=passenger_ticket_str,
            old_passenger_str=old_passenger_str,
            key_check_is_change=key_check_is_change,
            left_ticket_str=left_ticket_str,
            train_location=train_location,
        )
    except RailwayError as e:
        # 12306 明确拒绝了确认（服务端有明确结论），按文案分类
        raise OrderError(str(e), classify_order_error(str(e))) from e
    except Exception as e:
        raise OrderError(
            f"确认订单已发出但未收到结果（{e}），请先到 12306 核对订单，避免重复下单", "queued_unknown"
        ) from e

    # 7. 轮询出票结果。确认后立即查一次，不再先睡 1 秒；前 5 秒 0.25s，之后 0.5s。
    #    多数等待是 12306 服务端排队时间，这里只缩短"已经出票但程序还没查到"的延迟。
    step("wait", "等待出票")
    order_id = ""
    last_err = ""
    started = time.monotonic()
    deadline = started + WAIT_TIMEOUT_SECONDS
    for attempt in range(WAIT_MAX_REQUESTS):
        try:
            r = await client.query_order_wait_time(token)
        except RailwayError as e:
            # 12306 明确返回出票失败（排队已结束未出票），属于已知结果
            raise OrderError(str(e), "queue_busy") from e
        except Exception as e:
            last_err = str(e)
        else:
            if r.get("success"):
                order_id = r["order_id"]
                break
        if time.monotonic() >= deadline:
            break
        # 前 20 次约 5 秒用高频，之后降低频率，避免无谓请求
        interval = WAIT_FAST_INTERVAL if attempt < WAIT_FAST_REQUESTS else WAIT_NORMAL_INTERVAL
        await asyncio.sleep(interval)
    if not order_id:
        detail = f"，最后一次查询异常: {last_err}" if last_err else ""
        raise OrderError(
            f"出票结果未知（已查询 {attempt + 1} 次、等待约 {int(time.monotonic() - started)} 秒{detail}），"
            f"请先到 12306 核对订单，避免重复下单",
            "queued_unknown",
        )

    # orderId 非空即出票成功，官网的详情接口只是可选查询，对抢票结果无影响，
    # 去掉这次请求，避免成功后再多一次网络往返。
    step("done", f"出票成功，订单号 {order_id}")
    return {"order_id": order_id, "enc_map": enc_map}


async def build_candidate_passenger_info(
    client: RailwayClient, passengers: list[dict], enc_map: dict[str, dict] | None = None
) -> str:
    """构建新版候补 passengerInfo。

    格式按官网 lineUp_toPay 页 JS 还原（a() 函数），每人：
      {passenger_type}#{name}#{id_type_code}#{id_no}#{allEncStr}#{isOld60}
    多人以 ";" 连接且末尾补 ";"。id_no 为 12306 返回的脱敏格式，直接透传。
    enc_map 为预取的乘车人缓存；不含全部乘车人时重新查询。
    """
    if enc_map is None or any(p["id_no"] not in enc_map for p in passengers):
        passengers_12306 = await client.query_passengers()
        enc_map = {p["id_no"]: p for p in passengers_12306}
    parts = []
    for p in passengers:
        info = enc_map.get(p["id_no"])
        if not info:
            raise RailwayError(f"乘车人 {p['name']} 不在账号常用乘车人列表中")
        is_old = "1" if str(info.get("is_old_than60", "N")).upper() == "Y" else "0"
        parts.append(
            f"{info.get('ticket_type', '1')}#{p['name']}#{p['id_type_code']}#"
            f"{p['id_no']}#{info['all_enc_str']}#{is_old};"
        )
    return "".join(parts)


async def buy_candidate_ticket(
    client: RailwayClient,
    *,
    candidates: list[dict],
    passengers: list[dict],
    on_progress=None,
    enc_map: dict[str, dict] | None = None,
) -> dict:
    """执行完整候补下单流程（顺序与官网确认页一致）。

    candidates: [{secret_str, train_no, train_code, seat_code, seat_key}] 按优先级排序
    多车次合并进一个候补单（secretList/hbTrain/plans 多段拼接）；
    若多车次提交被拒绝，只跳过 12306 明确点名"已满"的车次，其余车次逐个重试，
    避免一个车次拥挤连坐整批候选。
    成功返回 {"trains": [车次列表], "seat_keys": [席别 key]}
    """
    step = on_progress or (lambda s, m: None)

    if not passengers:
        raise RailwayError("任务未配置乘车人，请在任务中添加乘车人后重试")
    if not candidates:
        raise RailwayError("无可提交的候补车次组合")

    step("passengers", "获取乘车人信息")
    passenger_info = await build_candidate_passenger_info(client, passengers, enc_map)

    marked_full: set[str] = set()

    def candidate_key(c: dict) -> str:
        return f"{c.get('train_date')}|{c.get('train_no')}|{c.get('seat_code')}"

    def mark_full(msg: str, cand: list[dict]):
        """记录"候补已满"状态。12306 消息若点名具体车次则只标记该车次，避免连坐其他车次。"""
        if not candidate_state.is_full_message(msg):
            return
        code = candidate_state.extract_full_train_code(msg)
        for c in cand:
            if code and c.get("train_code", "").upper() != code:
                continue  # 明确是其他车次拥挤，本车次不标记
            if not c.get("train_date"):
                continue
            key = candidate_key(c)
            if key in marked_full:
                continue
            candidate_state.record_full(c["train_date"], c["train_no"], c["seat_code"])
            marked_full.add(key)
            step("full", f"{c.get('train_code') or code} 候补排队已满，已跳过该车次")

    async def try_submit(cand: list[dict]) -> bool:
        secret = "".join(f"{c['secret_str']}#{c['seat_code']}|" for c in cand)
        await client.after_nate_chech_face(secret)
        step("submit", f"提交候补需求（{len(cand)} 个车次组合）")
        await client.after_nate_submit(secret)
        return True

    step("face", "人证核验检查")
    last_err: Exception | None = None
    submitted: list[dict] | None = None

    # ① 先尝试批量提交全部候选（一个候补单覆盖多车次，成功率最高）
    try:
        if await try_submit(candidates):
            submitted = candidates
    except RailwayError as e:
        last_err = e
        mark_full(str(e), candidates)

    # ② 批量失败：逐车次单独尝试，某个车次拥挤不影响其他车次。
    #    这是关键修复——旧逻辑把整批车次都标记"已满"，导致一个车次拥挤后全部候选被跳过。
    if not submitted:
        for c in candidates:
            if candidate_key(c) in marked_full:
                continue  # 已被 12306 明确告知拥挤，跳过该车次，不浪费一次提交
            try:
                if await try_submit([c]):
                    submitted = [c]
                    break
            except RailwayError as e:
                last_err = e
                mark_full(str(e), [c])  # 只标记这一个车次，不连坐
                continue

    if not submitted:
        raise RailwayError(f"提交候补需求失败: {last_err}")

    # 以下步骤已锁定候补需求，不再回退重试（顺序与官网确认页一致）
    plans = "".join(f"{c['secret_str']},{c['seat_code']}#" for c in submitted)
    hb_train = "".join(f"{c['train_no']},{c['seat_code']}#" for c in submitted)

    step("init", "初始化候补确认页")
    await client.after_nate_passenger_init()

    step("rate", "查询候补预估成功率")
    rate = await client.after_nate_get_success_rate(plans, len(passengers))
    if rate.get("result"):
        step("rate", f"12306 预估成功率: {rate['result']}%")

    step("confirm", "确认候补订单")
    try:
        await client.after_nate_confirm_hb(passenger_info, plans, hb_train)
    except RailwayError as e:
        # allEncStr 是会话绑定的动态加密串，预取缓存可能已过期导致"参数不正确"。
        # 强制刷新乘车人信息（丢弃缓存）后重试一次。
        if "参数不正确" in str(e) or "已过期" in str(e):
            step("confirm", "确认失败（加密串可能过期），刷新乘车人信息后重试")
            passenger_info = await build_candidate_passenger_info(client, passengers, enc_map=None)
            await client.after_nate_confirm_hb(passenger_info, plans, hb_train)
        else:
            raise
    step("wait", "候补排队确认")
    queue = await client.after_nate_query_queue()
    reserve_no = str(queue.get("reserve_no") or "").strip()
    if not reserve_no:
        raise RailwayError("候补排队确认未返回候补单号，12306 未生成候补订单")

    train_names = ",".join(c["train_code"] for c in submitted)
    step("done", f"候补下单成功（{train_names}），候补单号 {reserve_no}，请 30 分钟内到 12306 支付预付款")
    return {
        "order_id": reserve_no,
        "jz_param": "",
        "reserve_no": reserve_no,
        "trains": [c["train_code"] for c in submitted],
        "seat_keys": [c["seat_key"] for c in submitted],
    }
