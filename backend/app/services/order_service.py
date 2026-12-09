"""下单服务：完整 7 步下单链。

submitOrderRequest → initDc → checkOrderInfo → getQueueCount → confirmSingleForQueue
→ queryOrderWaitTime 轮询出票 → resultOrderForDcQueue
"""
import asyncio
from datetime import datetime

from app.core.config import settings
from app.services import candidate_state
from app.services.railway_client import RailwayClient, RailwayError

BED_LEVEL_ORDER_NUM = "0" * 30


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
) -> dict:
    """执行完整下单流程，成功返回 {order_id}。

    on_progress(step, message) 回调用于日志。
    """
    step = on_progress or (lambda s, m: None)

    # 1. 查询乘车人拿 allEncStr
    step("passengers", "获取乘车人信息")
    passengers_12306 = await client.query_passengers()
    enc_map = {p["id_no"]: p for p in passengers_12306}

    # 2. 提交订单
    step("submit", f"提交订单 {train_code}")
    await client.submit_order_request(secret_str, train_date, from_name, to_name)

    # 3. initDc 提取令牌
    step("init", "初始化订单页面")
    init = await client.init_dc()
    token = init["token"]
    info = init["info"]
    train_location = info.get("train_location") or location_code
    key_check_is_change = info.get("key_check_isChange", "")
    left_ticket_str = info.get("leftTicketStr", "") or left_ticket
    tour_flag = info.get("tour_flag") or "dc"

    # 4. 构建乘车人串并校验
    passenger_ticket_str, old_passenger_str = build_passenger_strs(seat_type, passengers, enc_map)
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

    # 6. 确认下单（不可逆）
    step("confirm", "提交确认订单")
    await client.confirm_single_for_queue(
        token=token,
        passenger_ticket_str=passenger_ticket_str,
        old_passenger_str=old_passenger_str,
        key_check_is_change=key_check_is_change,
        left_ticket_str=left_ticket_str,
        train_location=train_location,
    )

    # 7. 轮询出票结果（最长 60s）
    step("wait", "等待出票")
    order_id = ""
    for _ in range(60):
        await asyncio.sleep(1)
        r = await client.query_order_wait_time(token)
        if r.get("success"):
            order_id = r["order_id"]
            break
    if not order_id:
        raise RailwayError("出票等待超时（60s），请到 12306 检查订单，避免重复下单")

    step("done", f"出票成功，订单号 {order_id}")
    await client.result_order_for_dc_queue(order_id)
    return {"order_id": order_id}


async def build_candidate_passenger_info(client: RailwayClient, passengers: list[dict]) -> str:
    """构建新版候补 passengerInfo。

    格式按官网 lineUp_toPay 页 JS 还原（a() 函数），每人：
      {passenger_type}#{name}#{id_type_code}#{id_no}#{allEncStr}#{isOld60}
    多人以 ";" 连接且末尾补 ";"。id_no 为 12306 返回的脱敏格式，直接透传。
    """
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
) -> dict:
    """执行完整候补下单流程（顺序与官网确认页一致）。

    candidates: [{secret_str, train_no, train_code, seat_code, seat_key}] 按优先级排序
    多车次合并进一个候补单（secretList/hbTrain/plans 多段拼接）；
    若多车次提交被拒绝则回退为仅提交优先级第一个车次。
    成功返回 {"trains": [车次列表], "seat_keys": [席别 key]}
    """
    step = on_progress or (lambda s, m: None)

    step("passengers", "获取乘车人信息")
    passenger_info = await build_candidate_passenger_info(client, passengers)

    attempt_lists = [candidates]
    if len(candidates) > 1:
        attempt_lists.append(candidates[:1])  # 多车次被拒时回退单车次

    last_err: Exception | None = None
    submitted: list[dict] | None = None
    secret_list = ""

    for cand in attempt_lists:
        secret_list = "".join(f"{c['secret_str']}#{c['seat_code']}|" for c in cand)
        try:
            step("face", "人证核验检查")
            await client.after_nate_chech_face(secret_list)
            step("submit", f"提交候补需求（{len(cand)} 个车次组合）")
            await client.after_nate_submit(secret_list)
            submitted = cand
            break
        except RailwayError as e:
            last_err = e
            # 12306 返回"候补订单较多"= 该车次席别候补排队已满，记录状态供列表置灰与调度器跳过
            if candidate_state.is_full_message(str(e)):
                for c in cand:
                    if c.get("train_date"):
                        candidate_state.record_full(c["train_date"], c["train_no"], c["seat_code"])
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
    await client.after_nate_confirm_hb(passenger_info, plans, hb_train)
    step("wait", "候补排队确认")
    await client.after_nate_query_queue()

    train_names = ",".join(c["train_code"] for c in submitted)
    step("done", f"候补下单成功（{train_names}），请 30 分钟内到 12306 支付预付款")
    return {
        "order_id": "",
        "jz_param": "",
        "trains": [c["train_code"] for c in submitted],
        "seat_keys": [c["seat_key"] for c in submitted],
    }
