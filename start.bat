@echo off
chcp 65001 >nul
title 12306 购票助手
echo ================================================
echo   12306 购票助手 一键启动
echo ================================================

cd /d "%~dp0"

echo [1/2] 启动后端 (http://127.0.0.1:8000) ...
start "12306-backend" cmd /c "cd backend && python main.py > server.log 2>&1"

echo [2/2] 启动前端 (http://localhost:5173) ...
start "12306-frontend" cmd /c "cd frontend && npm run dev > dev.log 2>&1"

timeout /t 8 /nobreak >nul
start http://localhost:5173

echo.
echo 已启动！浏览器将自动打开 http://localhost:5173
echo 关闭方法：关闭弹出的 "12306-backend" 和 "12306-frontend" 窗口
pause
