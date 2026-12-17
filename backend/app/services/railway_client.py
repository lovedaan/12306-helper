"""12306 官网 HTTP 客户端。

封装扫码登录、余票查询、乘车人、下单全链路所需的官方接口。
接口细节参考 12306-v2 / 12306FairTicket 两个开源项目的实现。
"""
import asyncio
import json
import random
import re
import string
import time

import httpx

from app.core.config import settings


class RailwayError(Exception):
    """12306 业务错误"""


def _gen_device_id() -> str:
    """合成设备指纹（RAIL_DEVICEID），无需真实浏览器。"""
    return "AlgID_X" + str(int(time.time() * 1000)) + "".join(
        random.choices(string.ascii_letters + string.digits, k=20)
    )


def strip_jsonp(text: str) -> dict:
    """剥离 callback(...) 包装"""
    text = text.strip()
    m = re.search(r"\((\{.*\})\)\s*;?\s*$", text, re.S)
    if m:
        text = m.group(1)
    return json.loads(text)


def _extract_candidate_seats(f: list[str]) -> str:
    """提取可候补席别代码串。

    旧版布局（testerSunshine 时代）：f[38] 为纯席别码串（如 OM9）；
    新版 queryG 布局：f[39] 为候补席别+价格串，每段=席别码+9位价格，
    如 9233700000M106900021O066700021 → 席别码 9/M/O。
    """
    if len(f) > 38 and f[38]:
        return f[38]
    if len(f) > 39 and f[39]:
        codes = "".join(dict.fromkeys(m[0] for m in re.findall(r"[A-Z0-9]\d{9}", f[39])))
        return codes
    return ""


class RailwayClient:
    """一个客户端对应一个 12306 会话（一组 Cookie）"""

    def __init__(self):
        self.client = httpx.AsyncClient(
            verify=False,
            timeout=httpx.Timeout(15.0),
            follow_redirects=True,
            headers={
                "User-Agent": settings.USER_AGENT,
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        # 设备指纹（合成，需同时写入 Cookie 才能像浏览器一样维持会话）
        self.device_id = _gen_device_id()
        self.device_expiration = str(int(time.time() * 1000) + 315360000000)
        self.client.cookies.set("RAIL_DEVICEID", self.device_id, domain="kyfw.12306.cn")
        self.client.cookies.set("RAIL_EXPIRATION", self.device_expiration, domain="kyfw.12306.cn")
        # 站名缓存: {站名: 电报码}, {电报码: 站名}
        self.station_name_to_code: dict[str, str] = {}
        self.station_code_to_name: dict[str, str] = {}
        self.station_list: list[dict] = []
        # 余票查询动态路径
        self._query_url: str | None = None
        # 中转查询动态路径（lc_search_url）
        self._lc_url: str | None = None

    async def close(self):
        await self.client.aclose()

    # ---------- 基础请求 ----------

    def _referer(self, referer: str | None) -> dict:
        return {"Referer": referer or settings.TICKET_REFERER, "Origin": settings.BASE_URL}

    async def _post_json(self, path: str, data: dict, referer: str | None = None) -> dict:
        headers = self._referer(referer)
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        resp = await self.client.post(settings.BASE_URL + path, data=data, headers=headers)
        return strip_jsonp(resp.text)

    async def _get_json(
        self, path: str, params: dict | None = None, referer: str | None = None,
        timeout: float | None = None,
    ) -> dict:
        resp = await self.client.get(
            settings.BASE_URL + path, params=params, headers=self._referer(referer), timeout=timeout
        )
        return strip_jsonp(resp.text)

    async def _get_text(self, path: str, referer: str | None = None) -> str:
        resp = await self.client.get(settings.BASE_URL + path, headers=self._referer(referer))
        return resp.text

    @staticmethod
    def _err_msg(j: dict, default: str = "接口返回异常") -> str:
        for key in ("messages", "validateMessages"):
            v = j.get(key)
            if isinstance(v, list) and v:
                return str(v[0])
        for key in ("result_message", "message", "msg"):
            v = j.get(key)
            if v:
                return str(v)
        return default

    # ---------- Cookie / 会话 ----------

    def set_cookies(self, cookies: dict):
        for k, v in (cookies or {}).items():
            self.client.cookies.set(k, v, domain="kyfw.12306.cn")

    def get_cookies(self) -> dict:
        return {k: v for k, v in self.client.cookies.items()}

    # ---------- 站名 ----------

    async def load_stations(self) -> bool:
        """加载站名电报码表（/otn/resources/js/framework/station_name.js）"""
        text = await self._get_text("/otn/resources/js/framework/station_name.js")
        m = re.search(r"var station_names\s*=\s*'([^']+)'", text)
        if not m:
            raise RailwayError("站名数据解析失败")
        name2code: dict[str, str] = {}
        code2name: dict[str, str] = {}
        station_list: list[dict] = []
        for entry in m.group(1).split("@"):
            f = entry.split("|")
            if len(f) < 8 or not f[1]:
                continue
            # f[0]简拼 f[1]站名 f[2]电报码 f[3]全拼 f[7]城市
            name2code[f[1]] = f[2]
            code2name[f[2]] = f[1]
            station_list.append(
                {"name": f[1], "code": f[2], "pinyin": f[3], "short": f[0], "city": f[7]}
            )
        self.station_name_to_code = name2code
        self.station_code_to_name = code2name
        self.station_list = station_list
        return True

    def resolve_station_code(self, value: str) -> str:
        """站名/电报码兼容解析：已是 3 位大写电报码则直接用"""
        value = value.strip()
        if len(value) == 3 and value.isupper() and value in self.station_code_to_name:
            return value
        code = self.station_name_to_code.get(value)
        if not code:
            raise RailwayError(f"无法识别车站: {value}")
        return code

    def search_stations(self, keyword: str, limit: int = 20) -> list[dict]:
        kw = keyword.strip().lower()
        if not kw:
            return self.station_list[:limit]
        result = []
        for s in self.station_list:
            if kw in s["name"].lower() or kw in s["pinyin"].lower() or kw in s["short"]:
                result.append(s)
                if len(result) >= limit:
                    break
        return result

    # ---------- 扫码登录 ----------

    async def create_qr64(self) -> dict:
        """创建扫码二维码。返回 {uuid, image(base64 png)}"""
        j = await self._post_json(
            "/passport/web/create-qr64",
            {"appid": "otn"},
            referer=settings.LOGIN_REFERER,
        )
        if j.get("result_code") != "0":
            raise RailwayError(f"获取二维码失败: {self._err_msg(j)}")
        return {"uuid": j["uuid"], "image": j["image"]}

    async def check_qr(self, uuid: str) -> dict:
        """轮询扫码状态。

        result_code: 0=等待扫码 1=已扫码待确认 2=确认成功 3=二维码过期 5=系统异常
        """
        j = await self._post_json(
            "/passport/web/checkqr",
            {
                "uuid": uuid,
                "appid": "otn",
                "RAIL_DEVICEID": self.device_id,
                "RAIL_EXPIRATION": self.device_expiration,
            },
            referer=settings.LOGIN_REFERER,
        )
        return {"result_code": j.get("result_code"), "raw": j}

    async def auth_uamtk(self) -> str:
        """第一步单点登录：换取 newapptk"""
        j = await self._post_json(
            "/passport/web/auth/uamtk",
            {"appid": "otn"},
            referer=settings.LOGIN_REFERER,
        )
        if str(j.get("result_code")) != "0":
            raise RailwayError(f"uamtk 认证失败: {self._err_msg(j)}")
        return j.get("newapptk") or j.get("apptk") or ""

    async def auth_uamauthclient(self, tk: str) -> dict:
        """第二步单点登录：换取 apptk 与用户名，完成登录态"""
        j = await self._post_json(
            "/otn/uamauthclient",
            {"tk": tk},
            referer=settings.BASE_URL + "/otn/login/userLogin",
        )
        if str(j.get("result_code")) != "0":
            raise RailwayError(f"登录失败: {self._err_msg(j)}")
        return {"apptk": j.get("apptk", ""), "username": j.get("username", ""), "raw": j}

    async def check_user_state(self) -> str:
        """登录态三态校验，返回 valid / invalid / unknown。

        - valid  ：12306 明确返回已登录
        - invalid：12306 明确返回未登录（flag/isLogin 明确为 False）
        - unknown：网络异常、超时、返回结构异常——无法判断，绝不能当成失效

        准点抢票的预热复查必须用三态：只有 invalid 才能暂停任务，
        unknown 说明只是这次请求没查成功，不代表登录失效。
        """
        try:
            j = await self._post_json("/otn/login/checkUser", {"_json_att": ""})
        except Exception:
            return "unknown"
        if not isinstance(j, dict):
            return "unknown"
        # 新版: {"status":true,"data":{"flag":true}}；旧版: data.isLogin
        if j.get("status") is True:
            data = j.get("data") or {}
            if isinstance(data, dict):
                if data.get("flag") is True or data.get("isLogin") is True:
                    return "valid"
                # status 正常但明确的 False → 12306 明确说未登录
                if ("flag" in data and data.get("flag") is False) or (
                    "isLogin" in data and data.get("isLogin") is False
                ):
                    return "invalid"
            return "unknown"  # status 正常但没有可识别的登录字段，无法判断
        # status 明确为 False → 12306 明确否定
        if j.get("status") is False:
            return "invalid"
        return "unknown"

    async def check_user(self) -> bool:
        """登录态布尔校验（兼容原有调用方）。

        注意：网络异常/无法判断时返回 False（保守），
        但 scheduler 预热复查请用 check_user_state 区分 unknown 与 invalid。
        """
        return await self.check_user_state() == "valid"

    # ---------- 余票查询 ----------

    async def _detect_query_url(self):
        """从 leftTicket/init 页面探测实际查询路径（如 leftTicket/queryG）"""
        try:
            html = await self._get_text("/otn/leftTicket/init", referer=settings.BASE_URL)
            m = re.search(r"var CLeftTicketUrl\s*=\s*'([^']+)'", html)
            if m and m.group(1):
                self._query_url = m.group(1)
                return
        except Exception:
            pass
        self._query_url = "leftTicket/queryG"

    async def prepare_query(self) -> str:
        """提前探测余票查询路径（准点抢票在开售前调用，避免第一次查询多一次页面请求）"""
        if not self._query_url:
            await self._detect_query_url()
        return self._query_url

    async def _query_request(self, url_path: str, params: dict, timeout: float | None = None) -> dict:
        """余票查询请求路由：代理 → CDN 直连 → 主站直连（自动兜底）。

        CDN 直连：URL 用节点 IP、Host 头伪装主站域名、关闭证书校验（testerSunshine 方案）；
        失败自动回退主站直连，并把结果上报给 IP 管理器（成功刷新延迟/失败冷却摘除）。
        timeout 为 None 时用默认的 12 秒；准点抢票的关键窗口传较短超时，避免单个请求卡住。
        """
        from app.services.ip_manager import ip_manager

        timeout = timeout or 12
        route = ip_manager.pick_query_route()
        headers = self._referer(settings.TICKET_REFERER)
        start = time.perf_counter()

        if route["type"] == "cdn":
            try:
                resp = await self.client.get(
                    f"https://{route['ip']}{url_path}",
                    params=params,
                    headers={**headers, "Host": "kyfw.12306.cn"},
                    timeout=timeout,
                )
                latency = (time.perf_counter() - start) * 1000
                j = strip_jsonp(resp.text)
                ip_manager.report_result(route, True, latency)
                return j
            except Exception:
                ip_manager.report_result(route, False)
                # 落回直连兜底
        elif route["type"] == "proxy":
            try:
                pclient = ip_manager.proxy.get_client(route["url"])
                resp = await pclient.get(
                    f"{settings.BASE_URL}{url_path}", params=params, headers=headers, timeout=timeout
                )
                latency = (time.perf_counter() - start) * 1000
                j = strip_jsonp(resp.text)
                ip_manager.report_result(route, True, latency)
                return j
            except Exception:
                ip_manager.report_result(route, False)

        return await self._get_json(url_path, params, referer=settings.TICKET_REFERER, timeout=timeout)

    async def query_tickets(
        self, train_date: str, from_code: str, to_code: str, purpose_codes: str = "ADULT",
        timeout: float | None = None,
    ) -> list[list[str]]:
        """余票查询，返回 data.result 原始行（'|' 分隔字段数组）"""
        if not self._query_url:
            await self._detect_query_url()
        params = {
            "leftTicketDTO.train_date": train_date,
            "leftTicketDTO.from_station": from_code,
            "leftTicketDTO.to_station": to_code,
            "purpose_codes": purpose_codes,
        }
        candidates = [self._query_url, "leftTicket/queryG", "leftTicket/queryA", "leftTicket/queryZ"]
        if timeout is not None and timeout <= 3:
            # 关键窗口内只试主路径，不在备用路径上连续超时而耗尽窗口
            candidates = candidates[:1]
        seen: set[str] = set()
        last_err = ""
        for url in candidates:
            if not url or url in seen:
                continue
            seen.add(url)
            try:
                j = await self._query_request(f"/otn/{url}", params=params, timeout=timeout)
            except Exception as e:  # 网络错误 / JSON 解析失败
                last_err = str(e)
                continue
            data = j.get("data") or {}
            result = data.get("result")
            if isinstance(result, list):
                self._query_url = url
                return result
            # status=false 带 messages 说明参数或风控问题
            last_err = self._err_msg(j, "查询返回异常")
        raise RailwayError(f"余票查询失败: {last_err}")

    @staticmethod
    def parse_ticket_row(row: str) -> dict:
        """解析一行余票数据（'|' 分隔，索引参考 12306 官网）"""
        f = row.split("|")

        def seat(i: int) -> str:
            v = f[i] if i < len(f) else ""
            return v if v else "--"

        return {
            "secret_str": f[0],
            "train_no": f[2],
            "train_code": f[3],
            "from_station_code": f[6],
            "to_station_code": f[7],
            "start_time": f[8],
            "arrive_time": f[9],
            "duration": f[10],
            "can_buy": f[11] == "Y",
            "left_ticket": f[12],
            "location_code": f[15],
            "seat_types": f[35] if len(f) > 35 else "",
            "candidate_flag": len(f) > 37 and f[37] == "1",
            "candidate_seats": _extract_candidate_seats(f),
            "seats": {
                "business": seat(32),        # 商务座/优选座
                "premier_first": seat(25),   # 优选一等座
                "first": seat(31),           # 一等座
                "second": seat(30),          # 二等座
                "advanced_soft_sleep": seat(21),  # 高级软卧
                "soft_sleep": seat(23),      # 软卧/一等卧
                "hard_sleep": seat(28),      # 硬卧/二等卧
                "soft_seat": seat(24),       # 软座
                "hard_seat": seat(29),       # 硬座
                "no_seat": seat(26),         # 无座
            },
        }

    # ---------- 中转查询 ----------

    async def _detect_lc_url(self):
        """从 lcQuery/init 页面探测中转查询路径（var lc_search_url）"""
        try:
            html = await self._get_text("/otn/lcQuery/init", referer=settings.BASE_URL)
            m = re.search(r"var lc_search_url\s*=\s*'([^']+)'", html)
            if m and m.group(1):
                self._lc_url = m.group(1)
                return
        except Exception:
            pass
        self._lc_url = "/lcquery/queryG"

    async def query_transfers(
        self, train_date: str, from_code: str, to_code: str, middle_code: str = ""
    ) -> list[dict]:
        """中转/换乘查询（官方 lcquery 接口），返回 middleList 原始列表。

        参考 12306-mcp 实现：result_index 分页，can_query='Y' 时继续翻页。
        """
        if not self._lc_url:
            await self._detect_lc_url()
        params = {
            "train_date": train_date,
            "from_station_telecode": from_code,
            "to_station_telecode": to_code,
            "middle_station": middle_code,
            "result_index": "0",
            "can_query": "Y",
            "isShowWZ": "N",
            "purpose_codes": "00",
            "channel": "E",
        }
        items: list[dict] = []
        for _ in range(5):  # 最多翻 5 页，防失控
            j = await self._get_json(self._lc_url, params)
            data = j.get("data")
            if not isinstance(data, dict):
                # data 为字符串时是错误提示（如"未查到相关的列车余票"）
                if items:
                    break
                msg = (data or j.get("errorMsg") or self._err_msg(j)) if isinstance(data, str) else self._err_msg(j)
                raise RailwayError(f"中转查询失败: {msg}")
            items.extend(data.get("middleList") or [])
            if data.get("can_query") != "Y":
                break
            ri = data.get("result_index")
            if ri is None or str(ri) == str(params["result_index"]):
                break
            params["result_index"] = str(ri)
        return items

    async def query_train_route(self, train_no: str, train_date: str) -> list[dict]:
        """查询车次完整经停线路（官方 queryTrainInfo 接口，无需登录态）。

        返回各站原始字段：station_name / arrive_time / start_time / station_no /
        lishi / arrive_day_str / stopover_time 等。
        """
        j = await self._get_json(
            "/otn/queryTrainInfo/query",
            {
                "leftTicketDTO.train_no": train_no,
                "leftTicketDTO.train_date": train_date,
                "rand_code": "",
            },
        )
        data = j.get("data") or {}
        datas = data.get("data") or []
        if not isinstance(datas, list):
            raise RailwayError("经停线路查询失败: 未返回站点数据")
        return datas

    # ---------- 乘车人 ----------

    async def query_passengers(self) -> list[dict]:
        """查询常用乘车人。

        主源 /otn/confirmPassenger/getPassengerDTOs（与 12306 候补确认页同源，
        含 isOldThan60 等字段），回退 /otn/passengers/query。
        身份证号为 12306 返回的脱敏格式，直接透传即可。
        """

        def _map(p: dict) -> dict:
            return {
                "name": p.get("passenger_name", ""),
                "id_no": p.get("passenger_id_no", ""),
                "id_type_code": p.get("passenger_id_type_code", "1"),
                "mobile": p.get("mobile_no", ""),
                "ticket_type": p.get("passenger_type", "1"),  # 1成人 2儿童 3学生
                "passenger_flag": p.get("passenger_flag", ""),
                "all_enc_str": p.get("allEncStr", ""),
                "is_old_than60": p.get("isOldThan60", "N"),
            }

        try:
            j = await self._post_json(
                "/otn/confirmPassenger/getPassengerDTOs", {"_json_att": ""}
            )
            data = j.get("data") or {}
            if not isinstance(data, dict) or str(data.get("noLogin", "")).lower() == "true":
                raise RailwayError("12306 登录已失效，请重新扫码登录")
            datas = data.get("normal_passengers") or []
            if datas:
                return [_map(p) for p in datas]
        except RailwayError:
            raise
        except Exception:
            pass  # 主源异常时走回退
        j = await self._post_json(
            "/otn/passengers/query",
            {"pageIndex": 1, "pageSize": 100, "_json_att": ""},
        )
        datas = (j.get("data") or {}).get("datas") or []
        return [_map(p) for p in datas]

    # ---------- 下单链路 ----------

    async def submit_order_request(
        self,
        secret_str: str,
        train_date: str,
        from_name: str,
        to_name: str,
        purpose_codes: str = "ADULT",
    ) -> None:
        """步骤1：提交订单请求"""
        from urllib.parse import unquote

        j = await self._post_json(
            "/otn/leftTicket/submitOrderRequest",
            {
                "secretStr": unquote(secret_str),
                "train_date": train_date,
                "back_train_date": train_date,
                "tour_flag": "dc",
                "purpose_codes": purpose_codes,
                "query_from_station_name": from_name,
                "query_to_station_name": to_name,
                "undefined": "",
            },
        )
        if j.get("status") is not True:
            raise RailwayError(f"提交订单失败: {self._err_msg(j)}")

    async def init_dc(self) -> dict:
        """步骤2：初始化订单页，提取 repeat_submit_token 及订单上下文"""
        # 必须先 await 拿到 Response，再读取 .text；
        # 写成 await client.post(...).text 会在协程对象上取属性，触发 AttributeError
        resp = await self.client.post(
            settings.BASE_URL + "/otn/confirmPassenger/initDc",
            data={"_json_att": ""},
            headers=self._referer(settings.TICKET_REFERER),
        )
        html = resp.text
        if "error.html" in html[:500] or "欢迎您使用中国铁路客户服务中心网站" in html and "globalRepeatSubmitToken" not in html:
            if "登录" in html[:2000]:
                raise RailwayError("登录已过期，请重新扫码登录")
            raise RailwayError("initDc 返回异常页面")

        token_m = re.search(r"globalRepeatSubmitToken\s*=\s*'([^']+)'", html)
        if not token_m:
            if "如果您是个人自行注册的用户" in html:
                raise RailwayError("登录已过期，请重新扫码登录")
            raise RailwayError("initDc 解析失败（未获取到提交令牌）")
        info: dict = {}

        def field(key: str) -> str:
            m = re.search(rf"'{key}'\s*:\s*'([^']*)'", html)
            return m.group(1) if m else ""

        for key in (
            "key_check_isChange", "leftTicketStr", "train_location", "tour_flag",
            "purpose_codes", "isAsync", "train_no", "station_train_code",
            "from_station_telecode", "to_station_telecode", "train_date",
            "seat_types", "queryLeftTicketRequestDTO",
        ):
            info[key] = field(key)
        return {"token": token_m.group(1), "info": info}

    async def check_order_info(
        self, token: str, passenger_ticket_str: str, old_passenger_str: str, tour_flag: str
    ) -> dict:
        """步骤3：校验订单信息"""
        j = await self._post_json(
            "/otn/confirmPassenger/checkOrderInfo",
            {
                "cancel_flag": "2",
                "bed_level_order_num": "000000000000000000000000000000",
                "passengerTicketStr": passenger_ticket_str,
                "oldPassengerStr": old_passenger_str,
                "tour_flag": tour_flag or "dc",
                "randCode": "",
                "whatsSelect": "1",
                "sessionId": "",
                "sig": "",
                "scene": "nc_login",
                "_json_att": "",
                "REPEAT_SUBMIT_TOKEN": token,
            },
        )
        data = j.get("data") or {}
        if data.get("submitStatus") is not True:
            raise RailwayError(f"订单校验失败: {data.get('errorMsg') or self._err_msg(j)}")
        return data

    async def get_queue_count(
        self,
        token: str,
        train_date_js: str,
        train_no: str,
        station_train_code: str,
        seat_type: str,
        from_code: str,
        to_code: str,
        left_ticket: str,
        train_location: str,
    ) -> dict:
        """步骤4：查询排队人数（失败不阻断下单）"""
        try:
            j = await self._post_json(
                "/otn/confirmPassenger/getQueueCount",
                {
                    "train_date": train_date_js,
                    "train_no": train_no,
                    "stationTrainCode": station_train_code,
                    "seatType": seat_type,
                    "fromStationTelecode": from_code,
                    "toStationTelecode": to_code,
                    "leftTicket": left_ticket,
                    "purpose_codes": "00",
                    "train_location": train_location,
                    "_json_att": "",
                    "REPEAT_SUBMIT_TOKEN": token,
                },
            )
            data = j.get("data") or {}
            ticket = str(data.get("ticket", ""))
            return {
                "count": ticket.split(",")[0] if ticket else "",
                "queue_count": data.get("countT", ""),
                "op_2": data.get("op_2", ""),
            }
        except Exception:
            return {}

    async def confirm_single_for_queue(
        self,
        token: str,
        passenger_ticket_str: str,
        old_passenger_str: str,
        key_check_is_change: str,
        left_ticket_str: str,
        train_location: str,
    ) -> dict:
        """步骤5：确认排队下单（关键不可逆步骤）"""
        j = await self._post_json(
            "/otn/confirmPassenger/confirmSingleForQueue",
            {
                "passengerTicketStr": passenger_ticket_str,
                "oldPassengerStr": old_passenger_str,
                "randCode": "",
                "purpose_codes": "00",
                "key_check_isChange": key_check_is_change,
                "leftTicketStr": left_ticket_str,
                "train_location": train_location,
                "choose_seats": "",
                "seatDetailType": "000",
                "whatsSelect": "1",
                "roomType": "00",
                "dwAll": "N",
                "_json_att": "",
                "REPEAT_SUBMIT_TOKEN": token,
            },
        )
        data = j.get("data") or {}
        if data.get("submitStatus") is not True:
            raise RailwayError(f"确认订单失败: {data.get('errMsg') or self._err_msg(j)}")
        return data

    async def query_order_wait_time(self, token: str) -> dict:
        """步骤6：轮询出票结果。orderId 非空即成功"""
        j = await self._get_json(
            "/otn/confirmPassenger/queryOrderWaitTime",
            {
                "random": str(int(time.time() * 1000)),
                "tourFlag": "dc",
                "_json_att": "",
                "REPEAT_SUBMIT_TOKEN": token,
            },
        )
        data = j.get("data") or {}
        order_id = data.get("orderId") or ""
        wait_time = data.get("waitTime")
        if order_id:
            return {"success": True, "order_id": order_id}
        if wait_time == -1 or wait_time == "-1":
            raise RailwayError(f"出票失败: {data.get('msg') or '未知原因'}")
        return {"success": False, "wait_time": wait_time}

    async def result_order_for_dc_queue(self, order_id: str) -> dict:
        """出票成功后获取订单详情（可选）"""
        try:
            j = await self._post_json(
                "/otn/confirmPassenger/resultOrderForDcQueue",
                {
                    "orderSequence_no": order_id,
                    "tourFlag": "dc",
                    "_json_att": "",
                },
            )
            return j.get("data") or {}
        except Exception:
            return {}

    # ---------- 候补订单（afterNate，参考 testerSunshine/12306）----------

    async def _after_nate_post(self, path: str, data: dict) -> dict:
        return await self._post_json(f"/otn/afterNate/{path}", data)

    async def after_nate_chech_face(self, secret_list: str) -> dict:
        """候补①：人证核验检查。

        face_check_code: 14=未通过人脸核验(需App核验) 12/02=系统忙 03/13=证件审核失败 01/11=审核中
        注意：status=false 时 12306 返回的是业务限制消息（如"候补订单较多，可更换车次"），
        并非人证核验失败，直接透传原始消息。
        """
        j = await self._after_nate_post("chechFace", {"secretList": secret_list, "_json_att": ""})
        if not j.get("status"):
            raise RailwayError(self._err_msg(j) or "候补核验未通过")
        data = j.get("data") or {}
        if not data.get("face_flag"):
            code = str(data.get("face_check_code", ""))
            reason = {
                "14": "账号未完成人证一致性核验，请先在铁路12306 App 上完成人脸核验",
                "12": "系统忙，请稍后再试",
                "02": "系统忙，请稍后再试",
                "03": "证件信息审核失败，请核对身份信息与证件是否一致",
                "13": "证件信息审核失败，请核对身份信息与证件是否一致",
                "01": "证件信息正在审核中，请耐心等待",
                "11": "证件信息正在审核中，请耐心等待",
            }.get(code, f"候补核验未通过(face_check_code={code})")
            raise RailwayError(reason)
        return data

    async def after_nate_get_success_rate(self, plans: str, passenger_num: int = 1) -> dict:
        """候补②：查询预估成功率（新版 /afterNate/querySuccessRate，失败静默不阻断）"""
        try:
            j = await self._after_nate_post(
                "querySuccessRate",
                {
                    "plans": plans,
                    "realize_limit_time_diff": "360",
                    "add_train_flag": "N",
                    "passenger_num": str(passenger_num),
                },
            )
            return j.get("data") or {}
        except Exception:
            return {}

    async def after_nate_submit(self, secret_list: str) -> dict:
        """候补③：提交候补需求。成功条件 status=true 且 data.flag=true"""
        j = await self._after_nate_post("submitOrderRequest", {"secretList": secret_list, "_json_att": ""})
        if not j.get("status") or not (j.get("data") or {}).get("flag"):
            raise RailwayError(f"提交候补需求失败: {self._err_msg(j)}")
        return j.get("data") or {}

    async def after_nate_passenger_init(self) -> dict:
        """候补④：确认页初始化（返回乘车人/车次清单/截止时间等），透传原始 data"""
        j = await self._after_nate_post("passengerInitApi", {"_json_att": ""})
        if not j.get("status"):
            raise RailwayError(f"获取候补信息失败: {self._err_msg(j)}")
        return j.get("data") or {}

    async def after_nate_confirm_hb(self, passenger_info: str, plans: str, hb_train: str) -> dict:
        """候补⑤：确认候补订单（关键不可逆步骤）。

        参数格式按 2026 官网 lineUp_toPay 页 JS 还原（main_v90003.js）：
        - passengerInfo: 每人 `{passenger_type}#{name}#{id_type}#{id_no}#{allEncStr}#{isOld60}`，
          多人以 ";" 连接且末尾补 ";"
        - jzParam: 固定空串（截止时间改由 realize_limit_time_diff 分钟差表达）
        - hbTrain: 每车次 `{train_no},{seat_type_code}#` 串联
        - plans: 每候选 `{secretStr},{seat_codes 连拼}#` 串联
        - 其余: sessionId/sig/encryptedData 空、scene=nc_login、if_receive_wseat=N、
          realize_limit_time_diff=360（开车前6小时）、add_train_flag=N
        """
        payload = {
            "passengerInfo": passenger_info,
            "jzParam": "",
            "hbTrain": hb_train,
            "lkParam": "",
            "sessionId": "",
            "sig": "",
            "scene": "nc_login",
            "encryptedData": "",
            "if_receive_wseat": "N",
            "realize_limit_time_diff": "360",
            "plans": plans,
            "tmp_train_date": "",
            "tmp_train_time": "",
            "add_train_flag": "N",
            "add_train_seat_type_code": "",
        }
        j = await self._after_nate_post("confirmHB", payload)
        if not j.get("status"):
            # 失败时输出脱敏参数，便于定位参数问题（隐藏加密串中段与 secretStr 细节）
            dbg_pi = ";".join(
                "#".join(p.split("#")[:4]) + "#..."
                for p in passenger_info.split(";") if p
            )
            dbg_plans = ";".join(
                (seg[:12] + "..." + seg[-12:]) for seg in plans.split("|") if seg
            )
            print(f"[confirmHB 失败] payload: passengerInfo={dbg_pi} hbTrain={hb_train} plans={dbg_plans}")
            raise RailwayError(f"确认候补订单失败: {self._err_msg(j)}")
        data = j.get("data") or {}
        if not data.get("flag"):
            raise RailwayError(f"确认候补订单失败: {data.get('msg') or '未知原因'}")
        return data

    async def after_nate_query_queue(self, retries: int = 10) -> dict:
        """候补⑥：排队确认。

        顶层 status=true 只代表接口调用成功，不代表候补单生成。
        必须以 data.flag 为真且 data.reserve_no 非空作为成功条件；
        12306 明确返回冲突/失败时立即抛错，不继续空等。
        """
        last_msg = ""
        for _ in range(retries):
            j = await self._after_nate_post("queryQueue", {"_json_att": ""})
            data = j.get("data") or {}
            msg = str(data.get("msg") or "")
            if not msg and not j.get("status"):
                msg = self._err_msg(j)
            reserve_no = str(data.get("reserve_no") or "").strip()
            flag = bool(data.get("flag"))
            is_async = bool(data.get("isAsync"))
            status = str(data.get("status") or "")

            if flag and reserve_no:
                return {"reserve_no": reserve_no, "status": status, "msg": msg}

            # 12306 明确业务失败：立即失败，避免误报成功或无意义轮询
            if msg and any(k in msg for k in ("冲突", "失败", "无效", "过期", "不能候补")):
                raise RailwayError(msg)
            if is_async and status == "-1":
                raise RailwayError(msg or "候补排队失败")
            if not is_async and flag is False and msg:
                raise RailwayError(msg)

            last_msg = msg or "排队中"
            await asyncio.sleep(1)
        raise RailwayError(f"候补排队确认失败: {last_msg or '超时'}（未返回候补单号，12306 未生成候补订单）")
