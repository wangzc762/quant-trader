#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# TradingAgents-CN opencode 会话头补丁（幂等）
#
# 背景：opencode Console Go（zen/go）自 2026-09-05 起强制要求每个请求带
#   x-opencode-session 头，缺失 400 MissingSessionID。后端自己的所有
#   ChatOpenAI 调用已带（config.get_llm_config → extra_headers → default_headers），
#   但 TradingAgents-CN 的 OpenAIClient.get_llm() 不透传 default_headers，
#   深度分析（TradingAgentsGraph 多智能体）会 400。
#
# 本脚本在 TA 的 OpenAIClient 构造 ChatOpenAI 前注入 default_headers，
# 取值来自进程环境变量 OPENCODE_SESSION_ID（analyst._set_env 会把后端的
# 会话写进 os.environ，与后端共享同一 session）。
#
# TA 目录是外部挂载（/home/wzc/data/TradingAgents-CN），不随 git 管理，
# 重装/重建后需重新执行本脚本，因此保留在仓库 scripts/ 下。
#
# 用法（服务器上，部署后执行一次并重启后端）：
#   bash scripts/patch_ta_opencode_session.sh /home/wzc/data/TradingAgents-CN
#
# 幂等：已打过补丁的行再执行会被跳过。
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

TA_DIR="${1:-/home/wzc/data/TradingAgents-CN}"
TARGET="$TA_DIR/tradingagents/llm_clients/openai_client.py"
MARKER="patch: opencode x-opencode-session"

if [ ! -f "$TARGET" ]; then
  echo "✗ 未找到 TA 客户端文件: $TARGET" >&2
  exit 1
fi

if grep -q "$MARKER" "$TARGET"; then
  echo "✓ 补丁已存在，跳过：$TARGET"
  exit 0
fi

# 在 get_llm() 返回 NormalizedChatOpenAI(**llm_kwargs) 之前注入 default_headers
python3 - "$TARGET" "$MARKER" <<'PY'
import sys

path, marker = sys.argv[1], sys.argv[2]
src = open(path, encoding="utf-8").read()

anchor = "        return NormalizedChatOpenAI(**llm_kwargs)"
if anchor not in src:
    raise SystemExit(f"✗ 未找到注入锚点，TA 版本可能变化，需人工检查: {path}")

inject = (
    "        # " + marker + "\n"
    "        # opencode Console Go 强制要求 x-opencode-session 头，\n"
    "        # 从进程 env 读取（analyst._set_env 写入，与后端共享同一会话）。\n"
    "        if self.provider == \"custom_openai\" and os.getenv(\"OPENCODE_SESSION_ID\"):\n"
    "            llm_kwargs[\"default_headers\"] = {\n"
    "                \"x-opencode-session\": os.environ[\"OPENCODE_SESSION_ID\"]}\n"
    "\n"
)
src = src.replace(anchor, inject + anchor)
open(path, "w", encoding="utf-8").write(src)
print(f"✓ 已注入补丁：{path}")
PY

echo "完成。重启后端：docker compose restart quant-backend"