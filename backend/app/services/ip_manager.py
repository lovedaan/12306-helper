"""IP 管理器：CDN 优选池 + 代理池 + 全局查询节流。

防封思路（参考 testerSunshine/12306 的 CDN 优选、py12306 的随机间隔+退避、
12306FairTicket 的全局起点限速）：
- 余票查询是高频请求，是限流/封禁的主要来源 → 查询走 CDN 节点直连或代理轮换，
  分摊来源 IP；登录/下单/候补等低频敏感请求始终走主站直连。
- CDN 池：种子 IP 并发测速 → 可用节点随机轮换 → 失败冷却摘除 → 定期复检 → 持久化。
- 代理池：用户配置的 http/socks5 代理，探测可用性、失败摘除、自动复检。
- 全局节流：跨任务共享"上次查询时刻"，任意两次查询间隔 ≥ 最快任务间隔并加随机抖动。
"""
import asyncio
import json
import os
import random
import socket
import time

import httpx

from app.core.config import settings

CDN_SEEDS_FILE = os.path.join(os.path.dirname(__file__), "cdn_seeds.txt")
CDN_AVAILABLE_FILE = os.path.join(settings.DATA_DIR, "cdn_available.json")
IP_SETTINGS_KEY = "ip_settings"

DEFAULT_SETTINGS = {
    "cdn_enabled": True,
    "proxy_enabled": False,
    "proxies": [],            # ["http://host:port", "socks5://user:pass@host:port", ...]
    "cdn_ready_min": 2,       # 可用节点低于此数视为未就绪（回退直连）
    "probe_batch": 60,        # 每轮探测的种子采样数
    "probe_timeout": 5,       # 单节点探测超时（秒）
    "recheck_minutes": 30,    # CDN 复检周期（分钟）
    "query_interval_min": 1,  # 全局查询最小间隔（秒）
}

PROBE_PATH = "/otn/login/init"   # 探测用轻量页面（testerSunshine 同款）
CDN_PROBE_HEADERS = {"Host": "kyfw.12306.cn"}
DNS_DOMAINS = ("kyfw.12306.cn", "www.12306.cn")  # DNS 解析获取当前 CDN 边缘节点


def _load_settings() -> dict:
    """从 SystemConfig 读取 IP 设置（读库失败时用默认值）"""
    cfg = dict(DEFAULT_SETTINGS)
    try:
        import sqlite3

        conn = sqlite3.connect(os.path.join(settings.DATA_DIR, "12306.db"))
        row = conn.execute("SELECT value FROM system_configs WHERE key=?", (IP_SETTINGS_KEY,)).fetchone()
        conn.close()
        if row:
            cfg.update(json.loads(row[0]))
    except Exception:
        pass
    return cfg


class CdnPool:
    """CDN 优选池：探测、轮换、摘除、复检、持久化"""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.seeds: list[str] = []
        self.available: dict[str, float] = {}   # ip -> 延迟 ms
        self.cooldown: dict[str, float] = {}    # ip -> 冷却截止时间戳
        self.probing = False
        self._last_recheck = 0.0
        self._load_seeds()
        self._restore()

    def _load_seeds(self):
        try:
            with open(CDN_SEEDS_FILE, encoding="utf-8") as f:
                self.seeds = [line.strip() for line in f if line.strip() and re_ip(line.strip())]
        except Exception:
            self.seeds = []

    def _restore(self):
        try:
            with open(CDN_AVAILABLE_FILE, encoding="utf-8") as f:
                self.available = json.loads(f.read())
        except Exception:
            self.available = {}

    def save(self):
        try:
            os.makedirs(settings.DATA_DIR, exist_ok=True)
            with open(CDN_AVAILABLE_FILE, "w", encoding="utf-8") as f:
                json.dump(self.available, f)
        except Exception:
            pass

    @property
    def ready(self) -> bool:
        usable = [ip for ip in self.available if self.cooldown.get(ip, 0) < time.time()]
        return len(usable) >= int(self.cfg.get("cdn_ready_min", 5))

    def pick(self) -> str | None:
        """随机挑一个可用且未冷却的节点"""
        usable = [ip for ip in self.available if self.cooldown.get(ip, 0) < time.time()]
        return random.choice(usable) if usable else None

    def report_failure(self, ip: str):
        """查询失败 → 冷却 5 分钟（摘除语义）"""
        self.cooldown[ip] = time.time() + 300

    def report_success(self, ip: str, latency_ms: float | None = None):
        self.cooldown.pop(ip, None)
        if latency_ms:
            self.available[ip] = round(latency_ms, 1)

    async def _probe_one(self, client: httpx.AsyncClient, ip: str) -> tuple[str, float | None]:
        start = time.perf_counter()
        try:
            resp = await client.get(
                f"https://{ip}{PROBE_PATH}",
                headers=CDN_PROBE_HEADERS,
                timeout=float(self.cfg.get("probe_timeout", 5)),
            )
            cost = (time.perf_counter() - start) * 1000
            # 200 且返回的是登录页（含 12306 特征）才算可用
            if resp.status_code == 200 and "12306" in resp.text:
                return ip, round(cost, 1)
        except Exception:
            pass
        return ip, None

    async def probe(self, batch: int | None = None) -> dict:
        """并发探测种子 IP，更新可用列表并持久化。

        种子来源优先级：DNS 实时解析的 12306 当前边缘节点（新鲜，几乎必活）
        → 历史种子文件随机抽样（2019 名单大多已失效，少量可能存活）。
        """
        if self.probing or not self.seeds:
            return {"started": False, "reason": "probing" if self.probing else "no seeds"}
        self.probing = True
        try:
            fresh = await self._refresh_dns_seeds()
            legacy = [s for s in self.seeds if s not in set(fresh)]
            batch = int(batch or self.cfg.get("probe_batch", 60))
            sample = list(fresh)
            if legacy and batch > len(fresh):
                sample += random.sample(legacy, min(batch - len(fresh), len(legacy)))

            async with httpx.AsyncClient(verify=False, follow_redirects=True) as client:
                results = await asyncio.gather(*[self._probe_one(client, ip) for ip in sample])
            ok = {ip: lat for ip, lat in results if lat is not None}
            # 合并进可用列表（保留历史可用节点，剔除本轮确认不可用的）
            probed_ips = {ip for ip, _ in results}
            merged = {ip: lat for ip, lat in self.available.items() if ip not in probed_ips}
            merged.update(ok)
            self.available = merged
            self.save()
            return {"started": True, "probed": len(sample), "fresh_dns": len(fresh), "available": len(self.available)}
        finally:
            self.probing = False
            self._last_recheck = time.time()

    async def _refresh_dns_seeds(self) -> list:
        """DNS 解析 12306 域名，收集当前 CDN 边缘节点 IP（排到种子最前）"""
        loop = asyncio.get_event_loop()
        fresh = set()
        for domain in DNS_DOMAINS:
            try:
                infos = await loop.run_in_executor(None, socket.getaddrinfo, domain, 443)
                for i in infos:
                    ip = i[4][0]
                    if re_ip(ip):
                        fresh.add(ip)
            except Exception:
                pass
        if fresh:
            self.seeds = list(dict.fromkeys(list(fresh) + self.seeds))
        return list(fresh)

    def should_recheck(self) -> bool:
        return time.time() - self._last_recheck > float(self.cfg.get("recheck_minutes", 30)) * 60


class ProxyPool:
    """代理池：探测、轮换、摘除、复检"""

    FAIL_LIMIT = 3

    def __init__(self):
        self.proxies: dict[str, dict] = {}   # url -> {"fail": n, "latency": ms, "disabled_until": ts}
        self._clients: dict[str, httpx.AsyncClient] = {}

    def set_proxies(self, proxy_list: list[str]):
        """更新代理列表（保留已有状态）"""
        proxy_list = [p.strip() for p in proxy_list or [] if p.strip()]
        self.proxies = {p: st for p, st in self.proxies.items() if p in proxy_list}
        for p in proxy_list:
            self.proxies.setdefault(p, {"fail": 0, "latency": None, "disabled_until": 0})
        # 关闭已移除代理的 client
        for p in list(self._clients):
            if p not in proxy_list:
                c = self._clients.pop(p)
                try:
                    asyncio.get_event_loop().create_task(c.aclose())
                except Exception:
                    pass

    def get_client(self, proxy_url: str) -> httpx.AsyncClient:
        """惰性创建代理专用 client（查询无会话状态，不共享主 cookie）"""
        if proxy_url not in self._clients:
            self._clients[proxy_url] = httpx.AsyncClient(
                proxy=proxy_url, verify=False, follow_redirects=False, timeout=12
            )
        return self._clients[proxy_url]

    def healthy(self) -> list[str]:
        now = time.time()
        return [p for p, st in self.proxies.items()
                if st["fail"] < self.FAIL_LIMIT and st["disabled_until"] < now]

    def pick(self) -> str | None:
        hs = self.healthy()
        return random.choice(hs) if hs else None

    def report_failure(self, proxy_url: str):
        st = self.proxies.get(proxy_url)
        if not st:
            return
        st["fail"] += 1
        if st["fail"] >= self.FAIL_LIMIT:
            st["disabled_until"] = time.time() + 600  # 摘除 10 分钟后允许复检

    def report_success(self, proxy_url: str, latency_ms: float | None = None):
        st = self.proxies.get(proxy_url)
        if not st:
            return
        st["fail"] = 0
        st["disabled_until"] = 0
        if latency_ms:
            st["latency"] = round(latency_ms, 1)

    async def probe(self) -> dict:
        """探测全部代理可用性"""
        results = {}
        for p in list(self.proxies):
            start = time.perf_counter()
            try:
                async with httpx.AsyncClient(proxy=p, verify=False, follow_redirects=False) as c:
                    resp = await c.get(f"https://kyfw.12306.cn{PROBE_PATH}", timeout=10)
                    cost = (time.perf_counter() - start) * 1000
                    ok = resp.status_code == 200 and "12306" in resp.text
                    results[p] = {"ok": ok, "latency": round(cost, 1) if ok else None}
                    if ok:
                        self.report_success(p, cost)
                    else:
                        self.report_failure(p)
            except Exception:
                results[p] = {"ok": False, "latency": None}
                self.report_failure(p)
        return results


class QueryPacer:
    """全局查询节流：跨任务共享，任意两次查询间隔 ≥ min_interval × 随机抖动"""

    def __init__(self, interval: float = 1.0):
        self.min_interval = interval
        self._last = 0.0

    def set_min_interval(self, interval: float):
        if interval and interval > 0:
            self.min_interval = max(interval, 0.2)

    async def wait(self):
        jitter = self.min_interval * random.uniform(0.8, 1.2)
        target = self._last + jitter
        now = time.monotonic()
        if now < target:
            await asyncio.sleep(target - now)
        self._last = time.monotonic()


class IpManager:
    """单例：CDN 池 + 代理池 + 全局节流的统一入口"""

    def __init__(self):
        self.cfg = dict(DEFAULT_SETTINGS)
        self.cdn = CdnPool(self.cfg)
        self.proxy = ProxyPool()
        self.pacer = QueryPacer(DEFAULT_SETTINGS["query_interval_min"])
        self._recheck_task: asyncio.Task | None = None

    def apply_settings(self, cfg: dict):
        self.cfg = {**DEFAULT_SETTINGS, **(cfg or {})}
        self.cdn.cfg = self.cfg
        self.proxy.set_proxies(self.cfg.get("proxies") or [])
        self.pacer.set_min_interval(float(self.cfg.get("query_interval_min", 1)))

    def load_and_apply(self):
        self.apply_settings(_load_settings())

    def pick_query_route(self) -> dict:
        """为一次余票查询选择路由：代理 → CDN → 直连"""
        if self.cfg.get("proxy_enabled") and self.cfg.get("proxies"):
            url = self.proxy.pick()
            if url:
                return {"type": "proxy", "url": url}
        if self.cfg.get("cdn_enabled") and self.cdn.ready:
            ip = self.cdn.pick()
            if ip:
                return {"type": "cdn", "ip": ip}
        return {"type": "direct"}

    def report_result(self, route: dict, ok: bool, latency_ms: float | None = None):
        if not route or route["type"] == "direct":
            return
        if route["type"] == "cdn":
            if ok:
                self.cdn.report_success(route["ip"], latency_ms)
            else:
                self.cdn.report_failure(route["ip"])
        elif route["type"] == "proxy":
            if ok:
                self.proxy.report_success(route["url"], latency_ms)
            else:
                self.proxy.report_failure(route["url"])

    async def start_background(self):
        self.load_and_apply()
        # 启动即探测一批 CDN（后台进行，不阻塞启动）
        if self.cfg.get("cdn_enabled") and self.cdn.seeds and len(self.cdn.available) < 20:
            asyncio.create_task(self.probe_cdn(int(self.cfg.get("probe_batch", 60))))
        self._recheck_task = asyncio.create_task(self._recheck_loop())

    async def probe_cdn(self, batch: int | None = None) -> dict:
        return await self.cdn.probe(batch)

    async def _recheck_loop(self):
        while True:
            await asyncio.sleep(60)
            try:
                if self.cfg.get("cdn_enabled") and self.cdn.seeds and self.cdn.should_recheck():
                    await self.probe_cdn(int(self.cfg.get("probe_batch", 60)))
            except Exception:
                pass

    def status(self) -> dict:
        usable_cdn = [ip for ip in self.available_sorted() if self.cdn.cooldown.get(ip, 0) < time.time()]
        return {
            "cdn": {
                "enabled": bool(self.cfg.get("cdn_enabled")),
                "ready": self.cdn.ready,
                "seeds": len(self.cdn.seeds),
                "available": len(usable_cdn),
                "probing": self.cdn.probing,
                "top": [{"ip": ip, "latency": self.cdn.available.get(ip)} for ip in usable_cdn[:10]],
            },
            "proxy": {
                "enabled": bool(self.cfg.get("proxy_enabled")),
                "configured": len(self.cfg.get("proxies") or []),
                "healthy": len(self.proxy.healthy()),
                "items": [{"url": p, "latency": st.get("latency"), "fail": st["fail"]}
                          for p, st in self.proxy.proxies.items()],
            },
            "pacer": {"min_interval": self.pacer.min_interval},
        }

    def available_sorted(self) -> list[str]:
        return sorted(self.cdn.available, key=lambda ip: self.cdn.available[ip])


def re_ip(s: str) -> bool:
    import re as _re
    return bool(_re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", s))


ip_manager = IpManager()
