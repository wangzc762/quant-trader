#!/usr/bin/env bash
# 宿主侧看门狗：检查「该发生的事」有没有真的发生。
#
# 为什么不在容器里跑：进程内的告警循环只能发现「自己还活着」时的问题。
# 调度线程停摆、领导租约卡住这类故障，/health 全绿、页面正常、告警一条没有 ——
# 只有容器外的人定时看一眼才抓得住。2026-10 因此漏过两次（选股零候选 5 个
# 交易日、备份停跑 34 天）。
#
# 由宿主 cron 每 20 分钟调一次（见 crontab 安装说明）：
#   */20 8-16 * * 1-5  bash scripts/watchdog.sh
#
# 退出码：0 正常（无论有没有告警）；非 0 只表示脚本自身出问题。
set -u

cd "$(dirname "$0")/.." || exit 0
LOG="data/watchdog.log"
mkdir -p data
ts() { date '+%F %T'; }

# 优先用 quant-backend（它一直活着，且和调度器共享同一份台账与告警库）；
# 它没起来就退回 quant-scheduler。两个都没起来就只能记日志 ——
# 这正是「整机静默」，需要人来看，脚本自己没法发信（凭据在容器里）。
if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx quant-backend; then
  TARGET=quant-backend
elif docker ps --format '{{.Names}}' 2>/dev/null | grep -qx quant-scheduler; then
  TARGET=quant-scheduler
else
  echo "$(ts) 看门狗：quant-backend / quant-scheduler 都没在运行，无法检查" >> "$LOG"
  exit 0
fi

OUT=$(docker exec -w /app "$TARGET" python -m backend.watchdog --check 2>&1)
RC=$?
echo "$(ts) [$TARGET] $OUT" >> "$LOG"
if [ "$RC" -ne 0 ]; then
  echo "$(ts) 看门狗自身退出码 $RC" >> "$LOG"
fi
exit 0
