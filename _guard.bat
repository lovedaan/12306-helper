@echo off
for /f %%i in ('node -v') do set "NODE_VER=%%i"
set "NODE_VER=%NODE_VER:v=%"
for /f "delims=. tokens=1" %%a in ("%NODE_VER%.") do set "NODE_MAJOR=%%a"
echo VER=[%NODE_VER%] MAJOR=[%NODE_MAJOR%]
if %NODE_MAJOR% LSS 18 (echo RESULT=too_low) else (echo RESULT=pass)