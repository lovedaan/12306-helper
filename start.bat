@echo off
title 12306 购票助手 一键启动
cd /d "%~dp0"

echo ============================================
echo   12306 购票助手 一键启动
echo ============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未检测到 Python，请先安装 Python 3.10+ 并加入 PATH
    pause
    exit /b 1
)
where node >nul 2>nul
if errorlevel 1 (
    echo [错误] 未检测到 Node.js，请先安装 Node 18+ 并加入 PATH
    pause
    exit /b 1
)
for /f %%i in ('node -v') do set "NODE_VER=%%i"
set "NODE_VER=%NODE_VER:v=%"
for /f "delims=. tokens=1" %%a in ("%NODE_VER%.") do set "NODE_MAJOR=%%a"
if %NODE_MAJOR% LSS 18 (
    echo [错误] 当前 Node 版本 %NODE_VER% 过低，前端 Vite 需要 Node 18 及以上。
    echo        如果装有 nvm，请先执行: nvm use 18
    pause
    exit /b 1
)
if not exist "backend\data" mkdir "backend\data"

netstat -ano | findstr ":8000 " | findstr "LISTENING" >nul 2>nul
if not errorlevel 1 (
    echo [跳过] 后端已在运行（端口 8000 被占用），无需重复启动
) else (
    echo [1/2] 启动后端 http://127.0.0.1:8000 ...
    start "12306-backend" cmd /k "cd /d %~dp0backend && python main.py"
)

netstat -ano | findstr ":5173 " | findstr "LISTENING" >nul 2>nul
if not errorlevel 1 (
    echo [跳过] 前端已在运行（端口 5173 被占用），无需重复启动
) else (
    echo [2/2] 启动前端 http://localhost:5173 ...
    start "12306-frontend" cmd /k "cd /d %~dp0frontend && npm run dev"
)

echo.
echo 正在等待服务启动（约 10 秒）...
timeout /t 10 /nobreak >nul
start "" http://localhost:5173

echo.
echo 已启动！浏览器将自动打开 http://localhost:5173
echo 停止方法：直接关闭弹出的 12306-backend / 12306-frontend 两个窗口
echo.
pause
