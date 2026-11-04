#!/bin/bash
set -e
cd /home/wzc/code/quant-trader
git fetch -q origin
git reset --hard origin/main
git log --oneline -1
export QT_CODE_VERSION=$(git rev-parse --short HEAD)
docker compose build quant-backend quant-scheduler >/tmp/build.log 2>&1
docker compose up -d quant-backend quant-scheduler >/tmp/up.log 2>&1
sleep 12
curl -s -o /dev/null -w "ready=%{http_code}\n" http://127.0.0.1:8890/health/ready