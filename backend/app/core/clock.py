"""12306 服务器时间校准。

借鉴 12306FairTicket 的方案：
- 对 12306 登录页发 HEAD 请求，读取响应 Date 头作为服务器时间
- 单次采样：假设服务器时间产生于往返中点（NTP 式），offset = server_ts + rtt/2 - local_now
- 多次采样（默认 7 次），剔除 RTT 过大的样本后取 RTT 最小者（中点假设误差最小）
- 校准后用 time.perf_counter() 单调钟外推当前服务器时间，避免系统改时间影响
"""
import asyncio
import email.utils as eut
import time
from datetime import datetime, timedelta, timezone

import httpx

TZ_SH = timezone(timedelta(hours=8))


class ServerClock:
    def __init__(self, url: str):
        self.url = url
        self.offset = 0.0
        self._base_server_ts: float | None = None
        self._base_perf: float | None = None
        self.has_synced = False
        self.last_sync_time: float = 0.0

    async def _sample(self, client: httpx.AsyncClient) -> dict:
        started_perf = time.perf_counter()
        resp = await client.head(self.url)
        ended_perf = time.perf_counter()
        rtt = ended_perf - started_perf
        date_hdr = resp.headers.get("date")
        if not date_hdr:
            raise ValueError("响应缺少 Date 头")
        server_ts = eut.parsedate_to_datetime(date_hdr).timestamp()
        ended_wall = time.time()
        return {"rtt": rtt, "offset": server_ts + rtt / 2 - ended_wall}

    async def sync(self, client: httpx.AsyncClient, samples: int = 7, max_rtt: float = 1.0) -> bool:
        pool: list[dict] = []
        for _ in range(samples):
            try:
                pool.append(await self._sample(client))
            except Exception:
                pass
            await asyncio.sleep(0.05)
        if not pool:
            return False
        good = [s for s in pool if s["rtt"] <= max_rtt] or pool
        best = min(good, key=lambda s: s["rtt"])
        self.offset = best["offset"]
        self._base_server_ts = time.time() + self.offset
        self._base_perf = time.perf_counter()
        self.has_synced = True
        self.last_sync_time = time.time()
        return True

    def now_ts(self) -> float:
        """估算的当前服务器时间戳"""
        if not self.has_synced:
            return time.time()
        return self._base_server_ts + (time.perf_counter() - self._base_perf)

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.now_ts(), TZ_SH)

    async def sleep_until(self, target_ts: float):
        """分段精睡：>1s 每次睡 min(remain-0.5, 1)；>0.1s 睡 20ms；最后 3ms 步进"""
        while True:
            remain = target_ts - self.now_ts()
            if remain <= 0:
                return
            if remain > 1.0:
                await asyncio.sleep(min(remain - 0.5, 1.0))
            elif remain > 0.1:
                await asyncio.sleep(0.02)
            else:
                await asyncio.sleep(0.003)

    def status(self) -> dict:
        return {
            "synced": self.has_synced,
            "offset_seconds": round(self.offset, 3) if self.has_synced else None,
            "server_now": self.now().strftime("%Y-%m-%d %H:%M:%S") if self.has_synced else None,
        }
