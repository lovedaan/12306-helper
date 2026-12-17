# 项目长期备忘（12306-helper）

## 用户约定
- 发消息后先提问澄清，回答后再动手（用户自定义指令）。
- 抢票优化上用户的选择：不提高请求频率（避免风控）；自动候补只作兜底，候补成功后任务继续刷直接购票。

## 架构要点
- FastAPI 后端（`backend/`）+ Vue3/Vite/Element Plus 前端（`frontend/`）；SQLite 在 `backend/data/`，新字段用 `init_db` 里的 `ALTER TABLE` 轻量迁移。
- 抢票调度在 `app/tasks/scheduler.py`；下单链与 `OrderError` 分类在 `app/services/order_service.py`；全局查询节流 `QueryPacer` 在 `app/services/ip_manager.py`。
- 下单失败黑屋按 (车次号, 席别key) 记录，时长随失败原因变化。
- 仓库远端：`https://github.com/lovedaan/12306-helper.git`，分支 `master`；`cred_in.txt`、`push_out.txt` 已从历史清除并加入 `.gitignore`。

## 环境与验证
- 后端依赖在 Python 3.12：`C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe`，启动 `python main.py`，端口 8000，`/health` 可验。
- 前端 Vite dev server 端口是 **3000**（`vite.config.js` 写死，不是 5173）；启动 `node node_modules/vite/bin/vite.js --host`，`/api` 代理到 8000。健康检查用 `curl http://127.0.0.1:3000/`。
- 离线单元测试：`cd backend && python -m unittest tests.test_grab_logic`。
- 前端构建时清空旧 `dist` 在本工具环境下会超时，验证编译可用 `npx vite build --outDir node_modules/.build-check`。
