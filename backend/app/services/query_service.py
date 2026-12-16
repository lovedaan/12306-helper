"""余票查询服务"""
from dataclasses import asdict, dataclass

from app.services.railway_client import RailwayClient, RailwayError, strip_jsonp

SEAT_LABELS = {
    "business": "商务座",
    "premier_first": "优选一等座",
    "first": "一等座",
    "second": "二等座",
    "advanced_soft_sleep": "高级软卧",
    "soft_sleep": "软卧/一等卧",
    "hard_sleep": "硬卧/二等卧",
    "soft_seat": "软座",
    "hard_seat": "硬座",
    "no_seat": "无座",
}

# 下单用席别代码（seatType）
SEAT_CODES = {
    "business": "9",
    "premier_first": "P",
    "first": "M",
    "second": "O",
    "advanced_soft_sleep": "6",
    "soft_sleep": "4",
    "hard_sleep": "3",
    "soft_seat": "2",
    "hard_seat": "1",
    "no_seat": "O",
}

# 席别 key → 可能出现的席别代码集合（含新版代码：动卧F/一等卧I/二等卧J/高级动卧A/优选D）
# 判断"该席别能否候补"= 候补席别码串与此集合取交集
SEAT_KEY_CODES = {
    "business": ("9",),
    "premier_first": ("P", "D"),
    "first": ("M",),
    "second": ("O",),
    "advanced_soft_sleep": ("6", "A"),
    "soft_sleep": ("4", "I", "F"),
    "hard_sleep": ("3", "J"),
    "soft_seat": ("2",),
    "hard_seat": ("1",),
    "no_seat": ("O", "W"),
}


def match_candidate_seat_code(seat_key: str, candidate_codes: str) -> str:
    """返回该席别在候补席别码串中实际可用的代码；不可候补返回空串。"""
    codes = candidate_codes or ""
    for code in SEAT_KEY_CODES.get(seat_key, ()):
        if code in codes:
            return code
    return ""

# 席别代码 → 展示名（前端显示用）
# 注意：12306 中二等座与无座的 seatType 都是 "O"，无法仅凭代码区分，
# 展示席别请优先使用 SEAT_KEY_LABELS[seat_key]（由任务里明确选择的席别 key 决定）。
# 这里 "O" 只保留一处，按二等座展示，避免重复键覆盖导致二等座被显示成"无座"。
CODE_LABELS = {
    "9": "商务座", "P": "优选一等座", "M": "一等座", "O": "二等座",
    "6": "高级软卧", "4": "软卧/一等卧", "3": "硬卧/二等卧",
    "2": "软座", "1": "硬座",
}


@dataclass
class TrainInfo:
    train_code: str
    train_no: str
    from_station: str
    to_station: str
    start_time: str
    arrive_time: str
    duration: str
    can_buy: bool
    seats: dict
    secret_str: str
    location_code: str
    seat_types_raw: str = ""
    can_candidate: bool = False        # 是否可候补（第37列==1）
    candidate_seat_codes: str = ""     # 可候补席别代码串（第38列）

    def to_dict(self) -> dict:
        return asdict(self)


# 席别 key → 展示名（前端列头/选择器用，key 与 TrainInfo.seats 对齐）
SEAT_KEY_LABELS = {
    "business": "商务座",
    "premier_first": "优选一等座",
    "first": "一等座",
    "second": "二等座",
    "advanced_soft_sleep": "高级软卧",
    "soft_sleep": "软卧/一等卧",
    "hard_sleep": "硬卧/二等卧",
    "soft_seat": "软座",
    "hard_seat": "硬座",
    "no_seat": "无座",
}

# 中转查询：席别代码 → 字段短名（12306 lcquery fullList 的 {short}_num 字段）
CODE_TO_SHORT = {
    "9": "swz", "P": "tz", "M": "zy", "D": "zy", "O": "ze", "S": "ze",
    "6": "gr", "A": "gr", "4": "rw", "I": "rw", "F": "rw",
    "3": "yw", "J": "yw", "2": "rz", "1": "yz", "W": "wz",
}
SHORT_TO_KEY = {
    "swz": "business", "tz": "premier_first", "zy": "first", "ze": "second",
    "gr": "advanced_soft_sleep", "rw": "soft_sleep", "yw": "hard_sleep",
    "rz": "soft_seat", "yz": "hard_seat", "wz": "no_seat",
}


def extract_lishi(all_lishi: str) -> str:
    """中转总历时 'X小时Y分钟' → 'HH:MM'"""
    import re as _re

    h = _re.search(r"(\d+)小时", all_lishi or "")
    m = _re.search(r"(\d+)分钟", all_lishi or "")
    hours = int(h.group(1)) if h else 0
    minutes = int(m.group(1)) if m else 0
    return f"{hours:02d}:{minutes:02d}"


def parse_interline_item(item: dict) -> dict:
    """解析中转查询 middleList 单条结果。

    fullList 每程为 JSON 对象：station_train_code/train_no/时刻/lishi/车站名电码
    + yp_info（10字符段：席别码+价格×10+4位尾数）+ {short}_num 余票字段。
    """
    segments = []
    for seg in item.get("fullList") or []:
        seats: dict = {}
        yp = seg.get("yp_info") or ""
        for i in range(len(yp) // 10):
            ps = yp[i * 10 : (i + 1) * 10]
            code = ps[0]
            try:
                tail = int(ps[6:10])
            except ValueError:
                tail = 0
            if tail >= 3000:
                code = "W"  # 无座价段
            short = CODE_TO_SHORT.get(code, "")
            key = SHORT_TO_KEY.get(short)
            if not key:
                continue
            try:
                price = int(ps[1:6]) / 10 if ps[1:6].isdigit() else None
            except ValueError:
                price = None
            num = seg.get(f"{short}_num")
            existing = seats.get(key)
            if existing and str(existing["num"]) not in ("", "--", "无", "0"):
                continue
            seats[key] = {"num": str(num) if num is not None else "--", "price": price}
        segments.append(
            {
                "train_code": seg.get("station_train_code", ""),
                "train_no": seg.get("train_no", ""),
                "from_station": seg.get("from_station_name", ""),
                "from_telecode": seg.get("from_station_telecode", ""),
                "to_station": seg.get("to_station_name", ""),
                "to_telecode": seg.get("to_station_telecode", ""),
                "start_time": seg.get("start_time", ""),
                "arrive_time": seg.get("arrive_time", ""),
                "duration": seg.get("lishi", ""),
                "date": seg.get("start_train_date", ""),
                "seats": seats,
            }
        )
    return {
        "total_duration": extract_lishi(item.get("all_lishi") or ""),
        "start_time": item.get("start_time", ""),
        "arrive_time": item.get("arrive_time", ""),
        "train_date": item.get("train_date", ""),
        "arrive_date": item.get("arrive_date", ""),
        "from_station": item.get("from_station_name", ""),
        "middle_station": item.get("middle_station_name", ""),
        "to_station": item.get("end_station_name", ""),
        "same_train": item.get("same_train") == "Y",
        "same_station": item.get("same_station") == "0",
        "wait_time": item.get("wait_time", ""),
        "train_count": item.get("train_count", 0),
        "segments": segments,
    }


def has_ticket(value: str) -> bool:
    """余票值判断：'有' 或 正整数"""
    if not value or value in ("--", "无", "*"):
        return False
    if value == "有":
        return True
    try:
        return int(value) > 0
    except ValueError:
        return False


async def query_trains(
    client: RailwayClient,
    train_date: str,
    from_station: str,
    to_station: str,
    purpose_codes: str = "ADULT",
    only_can_buy: bool = False,
    only_has_ticket: bool = False,
    timeout: float | None = None,
) -> list[TrainInfo]:
    """查询并解析余票列表（timeout 为 None 时使用默认超时）"""
    from_code = client.resolve_station_code(from_station)
    to_code = client.resolve_station_code(to_station)
    rows = await client.query_tickets(train_date, from_code, to_code, purpose_codes, timeout=timeout)
    trains: list[TrainInfo] = []
    for row in rows:
        try:
            parsed = RailwayClient.parse_ticket_row(row)
        except Exception:
            continue
        info = TrainInfo(
            train_code=parsed["train_code"],
            train_no=parsed["train_no"],
            from_station=client.station_code_to_name.get(parsed["from_station_code"], parsed["from_station_code"]),
            to_station=client.station_code_to_name.get(parsed["to_station_code"], parsed["to_station_code"]),
            start_time=parsed["start_time"],
            arrive_time=parsed["arrive_time"],
            duration=parsed["duration"],
            can_buy=parsed["can_buy"],
            seats=parsed["seats"],
            secret_str=parsed["secret_str"],
            location_code=parsed["location_code"],
            seat_types_raw=parsed["seat_types"],
            can_candidate=parsed.get("candidate_flag", False),
            candidate_seat_codes=parsed.get("candidate_seats", ""),
        )
        if only_can_buy and not info.can_buy:
            continue
        if only_has_ticket and not any(has_ticket(v) for v in info.seats.values()):
            continue
        trains.append(info)
    return trains


def in_time_window(start_time: str, time_start: str, time_end: str) -> bool:
    """发车时刻是否落在 [time_start, time_end]（HH:MM，闭区间；支持跨午夜的区间）"""
    start_time = start_time or ""
    if not time_start or not time_end:
        return True
    if time_start <= time_end:
        return time_start <= start_time <= time_end
    return start_time >= time_start or start_time <= time_end


def match_seats(
    trains: list[TrainInfo], train_codes: list[str], seat_types: list[str],
    time_start: str = "", time_end: str = "",
) -> list[tuple]:
    """按车次优先级 × 席别优先级匹配有票组合。

    未指定车次但指定了发车时间段（HH:MM）时，匹配该时间段内发车的所有车次，
    按发车时间从早到晚排序。
    返回 [(train, seat_key, count_str), ...] 按优先级排序
    """
    code_order = {c: i for i, c in enumerate(train_codes or [])}
    seat_order = {s: i for i, s in enumerate(seat_types or [])}
    use_window = not train_codes and bool(time_start and time_end)
    matched = []
    for t in trains:
        if train_codes and t.train_code not in code_order:
            continue
        if use_window and not in_time_window(t.start_time, time_start, time_end):
            continue
        for seat_key, count in t.seats.items():
            if seat_types and seat_key not in seat_order:
                continue
            if seat_key not in SEAT_CODES:
                continue
            if has_ticket(count):
                matched.append((t, seat_key, count))
    matched.sort(
        key=lambda x: (
            code_order.get(x[0].train_code, 999),
            x[0].start_time if use_window else "",
            seat_order.get(x[1], 999),
        )
    )
    return matched


def collect_candidates(
    trains: list[TrainInfo], train_codes: list[str], seat_types: list[str],
    train_date: str = "", limit: int = 20, time_start: str = "", time_end: str = "",
) -> list[dict]:
    """收集可候补的车次+席别组合（按车次优先级排序，每车次取最高优先席别）。

    train_date 用于"候补已满"状态记忆（提交被拒的车次席别在有效期内跳过）。
    未指定车次但指定了发车时间段时，只收集该时间段内发车的车次。
    返回 [{secret_str, train_no, train_code, seat_code, seat_key, train_date}, ...]
    一个候补订单最多 60 个车次组合，默认截取前 20 个。
    """
    from app.services import candidate_state

    code_order = {c: i for i, c in enumerate(train_codes or [])}
    result = []
    seen: set = set()
    for t in trains:
        if train_codes and t.train_code not in code_order:
            continue
        if not train_codes and not in_time_window(t.start_time, time_start, time_end):
            continue
        if not t.can_candidate or not t.candidate_seat_codes:
            continue
        for seat_key in (seat_types or []):
            # 该席别在候补席别码串中的实际代码（兼容动卧F/一等卧I/二等卧J 等新代码）
            seat_code = match_candidate_seat_code(seat_key, t.candidate_seat_codes)
            if not seat_code:
                continue
            if has_ticket(t.seats.get(seat_key, "")):
                continue  # 有票的车次直接下单，不进候补
            # 同车次+同席别去重（查询结果可能含同一车次的多条区间行）
            key = (t.train_no, seat_code)
            if key in seen:
                break
            seen.add(key)
            # 候补排队已满的席别跳过（30 分钟内不再提交，由状态记忆控制）
            if train_date and candidate_state.is_full(train_date, t.train_no, seat_code):
                break
            result.append(
                {
                    "secret_str": t.secret_str,
                    "train_no": t.train_no,
                    "train_code": t.train_code,
                    "seat_code": seat_code,
                    "seat_key": seat_key,
                    "train_date": train_date,
                    "start_time": t.start_time,
                }
            )
            break
    result.sort(key=lambda c: (code_order.get(c["train_code"], 999), c.get("start_time", "")))
    return result[:limit]
