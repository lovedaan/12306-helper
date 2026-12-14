# 🚄 12306 购票助手

基于 **Python FastAPI + Vue 3 + Element Plus** 的 12306 购票助手，支持余票查询、扫码登录、抢票任务管理、自动下单与邮件通知。

> 仅供学习交流使用，请勿用于非法用途。购票结果取决于余票与 12306 服务，软件不承诺购票成功。

## ✨ 功能

| 功能 | 说明 |
|---|---|
| 🔐 扫码登录 | 手机「铁路12306」App 扫码，免打码平台 |
| 🔍 余票查询 | 全席别余票、站名搜索、只看有票 |
| 🎯 准点抢票 | 借鉴 FairTicket：开售前 3 分钟复查登录、前 1 分钟校准服务器时间（HTTP Date 头 + RTT 中点 + 单调钟外推）、开售瞬间 0.25s 高频查询 |
| 🔄 轮询刷票 | 固定间隔轮询余票（最小 1s），命中即下单 |
| 🛒 自动下单 | 完整 7 步下单链：submitOrderRequest → initDc → checkOrderInfo → getQueueCount → confirmSingleForQueue → queryOrderWaitTime → resultOrderForDcQueue |
| 🎫 候补购票 | 兜底策略：开售前后的关键时段不提交候补，无票持续达到设定时长（默认 10 分钟）后才把多个车次合并提交官方候补（afterNate 6 步链）；候补成功后任务继续刷直接购票 |
| 🚥 任务管理 | 多任务并行、启停控制、实时日志 |
| 🕐 按时间段选车 | 不指定车次，只填发车时间段，时段内任意车次有票即抢（按发车时间从早到晚尝试） |
| 📏 买长乘短 | 直达到站无票时，按同车次更远的到站查询并购票（默认关闭，每 3 轮查询额外查一次） |
| 📧 邮件通知 | 发现余票 / 抢票成功 SMTP 邮件提醒 |
| 📦 订单记录 | 抢到的订单汇总，30 分钟支付提醒 |

## 📁 目录结构

```
12306-helper/
├── backend/                 # Python FastAPI 后端
│   ├── main.py              # 入口（端口 8000）
│   ├── requirements.txt
│   ├── data/                # 运行时数据（SQLite、会话）
│   └── app/
│       ├── core/            # 配置 / 数据库 / JWT / 服务器时间校准(clock.py)
│       ├── models/          # ORM：用户、任务、订单、系统配置
│       ├── api/             # 路由：auth / trains / tasks / orders / notify
│       ├── services/        # 12306 客户端 / 登录 / 查询 / 下单 / 邮件
│       └── tasks/           # 抢票调度器（准点 + 轮询双模式）
└── frontend/                # Vue3 + Vite + Element Plus 前端（端口 5173）
```

## 🚀 快速开始

### 1. 启动后端（需要 Python 3.10+）

```bash
cd backend
pip install -r requirements.txt
python main.py
```

### 2. 启动前端（需要 Node 18+）

```bash
cd frontend
npm install
npm run dev
```

### 3. 使用

1. 打开 http://localhost:5173
2. 用手机「铁路12306」App 扫码登录
3. 「余票查询」选好日期、车站、车次，点击「抢票」
4. 选择席别优先级、乘车人，创建任务（轮询刷票 / 准点抢票）
5. 抢票成功后 30 分钟内到 12306 支付

> Windows 下也可直接双击根目录 `start.bat` 一键启动前后端。

## ⚙️ 技术要点

- **服务器时间校准**（`app/core/clock.py`）：对 `HEAD /otn/leftTicket/init` 响应 `Date` 头做 7 次采样，剔除 RTT > 1s 后取 RTT 最小者，按往返中点估算偏差；之后用 `perf_counter` 单调钟外推，毫秒级精睡触发开售。
- **设备指纹**：合成 `RAIL_DEVICEID` / `RAIL_EXPIRATION`（免 Playwright 拉起浏览器）。
- **下单安全**：`confirmSingleForQueue` 发出后视为不可回退，失败时提示先去 12306 检查订单，避免重复下单。
- **查票接口**：自动探测 `CLeftTicketUrl`（queryG / queryA / queryZ 依次回退）。
- **候补识别**：余票第 37 列 `== "1"` 表示可候补；新版 queryG 第 39 列为"席别码+9位价格"串（如 `9233700000M106900021O...` → 席别 9/M/O），已做新旧布局兼容解析。
- **候补前提**：12306 账号需先在 App 上完成**人证一致性核验**并**激活铁路畅行会员**，否则候补接口会返回 face_check_code=14。
- **提高成功率的处理**（`app/tasks/scheduler.py`、`app/services/order_service.py`）：
  - 开售前预取乘车人信息，下单链路少一次请求；首选车次下单遇到余票不足、排队拥挤这类瞬时失败时，同一轮内接着尝试下一个车次/席别。
  - 下单失败按原因区分：余票不足 30 秒、排队拥挤 60 秒内不再尝试"该车次+该席别"，其他失败 10 分钟。
  - 确认订单发出后结果未知（等待出票超时、网络中断）时暂停任务并通知，避免重复下单，需先到 12306 核对订单。
  - 准点抢票的关键窗口内查询超时缩短为 2 秒，普通轮询任务暂停查询给准点任务让路；余票查询只在延迟最低的几个 CDN 节点内轮换。
- **测试**：`cd backend && python -m unittest tests.test_grab_logic`（离线单元测试，不访问 12306）。

## 📚 参考的开源项目

| 项目 | 借鉴内容 |
|---|---|
| [12306-v2](../../12306-v2) | FastAPI + Vue3 架构、扫码登录全流程、7 步下单链、`|` 余票字段解析 |
| [12306FairTicket](../../12306FairTicket) | 服务器时间校准算法、开售前预热三段式、双频率轮询策略 |
| [testerSunshine/12306](../../12306) | ⭐候补 afterNate 6 步下单链、可候补车次识别、CDN/接口回退思路、抢票任务模型 |
| [py12306](../../py12306) | 任务/通知体系设计 |
| [12306-mcp](../../12306-mcp) | 余票查询接口封装参考 |
