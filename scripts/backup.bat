@echo off
REM 每日数据备份（Windows 任务计划程序用）
REM 任务计划设置: 程序 = 此 bat 的完整路径, 起始于 = 项目根目录
setlocal
cd /d "%~dp0.."

for /f "tokens=1-3 delims=/- " %%a in ("%date%") do set STAMP=%%a-%%b-%%c
set DEST=backups\%STAMP%
if not exist "%DEST%" mkdir "%DEST%"

echo [1/3] MySQL (home) ...
docker exec quant-mysql mysqldump -uroot -proot --single-transaction home > "%DEST%\mysql_home.sql"

echo [2/3] MongoDB (quant_trader) ...
docker exec quant-mongodb mongodump --quiet -u root -p example --authenticationDatabase admin --db quant_trader --archive > "%DEST%\mongo_quant_trader.archive"

echo [3/3] SQLite + 裁判模型 ...
copy /y data\quant.db "%DEST%\" >nul
if exist data\umpire_model.joblib copy /y data\umpire_model.joblib "%DEST%\" >nul

echo 备份完成: %DEST%
endlocal
