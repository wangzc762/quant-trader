#!/usr/bin/env bash
# publicguard.sh — 关闭公网到本机的 IPv6 入站（TCP），只放行内网 / Tailscale / WireGuard / 本机。
#
# 用法：
#   sudo bash scripts/publicguard.sh install --keep   # 一条命令装完并固化（推荐）
#   sudo bash scripts/publicguard.sh install          # 立即生效（带 30 分钟自动回滚保险）
#   sudo bash scripts/publicguard.sh keep             # 外部验证通过后固化（取消保险）
#   sudo bash scripts/publicguard.sh status
#   sudo bash scripts/publicguard.sh rollback         # 立刻撤掉，回到安装前
#   sudo bash scripts/publicguard.sh test             # 只做语法检查，不落规则
#   bash scripts/publicguard.sh render [文件]          # 只看规则内容（不需要 root）
#
# 背景：docker 短语法 "8890:8888" 会同时绑 0.0.0.0 和 [::]；家宽 IPv6 是公网可
#       路由且路由器默认不做入站过滤，于是 11080/13128/8123/2283/8888/3000/5600
#       这些端口对全互联网开放。IPv4 之所以没事，只是因为 NAT 后面没做端口映射。
#
# 设计取舍：
#   * 只封 TCP。那 7 个暴露口全是 TCP；UDP 保留是为了不切断 WireGuard/Tailscale
#     直连（UDP 打洞）与 mDNS 发现，当前也没有高危 UDP 服务在听。
#   * 含 ICMPv6 放行（邻居发现/PMTU 必需，封了会让 IPv6 整体不可用）。
#   * 放行 fe80::/10（链路本地，路由器通告/DHCPv6 都在这）与 fc00::/7（ULA）。
#   * 挂在 prerouting/filter，用 ct state 放行已建立连接 —— 不影响本机发起的出站。
#   * 用独立 systemd 单元持久化，不碰 /etc/nftables.conf，避免它启动时
#     `flush ruleset` 把 docker 运行时规则一起清掉。
set -euo pipefail

ROLLBACK_SECONDS="${PUBLICGUARD_ROLLBACK_SECONDS:-1800}"
# 家宽 IPv6 前缀；换宽带/重新拨号导致 PD 前缀变了就重跑 install（或传环境变量覆盖）
LAN_V6="${PUBLICGUARD_LAN_V6:-240e:390:494d:1db0::/64}"
TS_V6="${PUBLICGUARD_TS_V6:-fd7a:115c:a1e0::/48}"

TABLE="publicguard"
NFT_FILE="${PUBLICGUARD_NFT_FILE:-/usr/local/sbin/publicguard.nft}"
APPLY="/usr/local/sbin/publicguard-apply"
UNIT="/etc/systemd/system/publicguard.service"
TIMER_UNIT="publicguard-rollback"

need_root() { [ "$(id -u)" -eq 0 ] || { echo "需要 root：sudo bash $0 $*" >&2; exit 1; }; }
require_nft() { command -v nft >/dev/null || { echo "找不到 nft，先装 nftables" >&2; exit 1; }; }

gen_nft() {
  # nft 的 interval 集合不允许元素互为子集（会报 "conflicting intervals"），
  # 而 Tailscale 的 fd7a::/48 本来就在 fc00::/7（ULA）里面。所以只有当地址
  # 不属于 ULA 时才额外加进去。
  local elems="::1/128, fe80::/10, fc00::/7, ${LAN_V6}"
  case "$TS_V6" in
    fc*|fd*) : ;;                    # ULA，已被 fc00::/7 覆盖
    *) elems="${elems}, ${TS_V6}" ;;
  esac

  cat > "$NFT_FILE" <<NFT
# 由 scripts/publicguard.sh 生成，请勿手改（前缀变了重跑 install）
table inet ${TABLE} {
  set trusted_v6 {
    type ipv6_addr
    flags interval
    elements = { ${elems} }
  }

  chain prerouting {
    type filter hook prerouting priority filter; policy accept;
    meta nfproto ipv6 goto v6_inbound
  }

  chain v6_inbound {
    # 内网 / 链路本地 / ULA（含 Tailscale）放行
    ip6 saddr @trusted_v6 accept
    # ICMPv6 必需（NDP、PMTU）。不能写成裸的 icmpv6 accept —— icmpv6 是
    # 需要字段比较的表达式，裸用会报 "syntax error, unexpected accept"。
    meta l4proto ipv6-icmp accept
    # 已建立的连接（本机发起的出站回包）
    ct state established,related accept
    # 其余公网来源的 TCP 入站一律丢弃；UDP 不动，避免切断 VPN 直连
    meta l4proto tcp drop
  }
}
NFT
}

gen_apply() {
  cat > "$APPLY" <<'APPLY'
#!/usr/bin/env bash
# 幂等应用 publicguard 规则（systemd 每次开机跑一遍）
set -euo pipefail
NFT_FILE="/usr/local/sbin/publicguard.nft"
nft delete table inet publicguard 2>/dev/null || true
nft -f "$NFT_FILE"
if [ "$(nft list table inet publicguard 2>/dev/null | grep -c 'v6_inbound' || true)" -lt 1 ]; then
  echo "publicguard: 规则未生效" >&2
  exit 1
fi
exit 0
APPLY
  chmod 0755 "$APPLY"
}

gen_unit() {
  cat > "$UNIT" <<UNIT
[Unit]
Description=PublicGuard: 关闭公网 IPv6 TCP 入站
Documentation=file:///usr/local/sbin/publicguard.nft
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/publicguard-apply
ExecReload=/usr/local/sbin/publicguard-apply
TimeoutStartSec=30

[Install]
WantedBy=multi-user.target
UNIT
  chmod 0644 "$UNIT"
}

do_install() {
  need_root "$@"; require_nft
  local keep_now=0
  for a in "$@"; do [ "$a" = "--keep" ] && keep_now=1; done

  echo "== 1/6 生成规则并做语法检查 =="
  gen_nft
  if ! nft -c -f "$NFT_FILE"; then
    echo "语法检查失败，未做任何改动。规则文件内容如下（$NFT_FILE）：" >&2
    cat "$NFT_FILE" >&2
    exit 1
  fi
  echo "   OK：$NFT_FILE"

  echo "== 2/6 生成应用脚本与 systemd 单元 =="
  gen_apply
  gen_unit
  echo "   OK：$APPLY"
  echo "   OK：$UNIT"

  echo "== 3/6 立即生效 =="
  "$APPLY"
  nft list table inet "publicguard" | sed 's/^/   /'

  echo "== 4/6 固化开机加载 =="
  systemctl daemon-reload
  systemctl enable publicguard.service >/dev/null 2>&1
  systemctl start publicguard.service
  echo "   enabled=$(systemctl is-enabled publicguard.service) active=$(systemctl is-active publicguard.service)"

  echo "== 5/6 装回滚保险（${ROLLBACK_SECONDS}s 内不确认就自动撤销） =="
  systemctl stop "${TIMER_UNIT}.timer" >/dev/null 2>&1 || true
  systemctl reset-failed "${TIMER_UNIT}.service" "${TIMER_UNIT}.timer" >/dev/null 2>&1 || true
  systemd-run --unit="$TIMER_UNIT" --on-active="$ROLLBACK_SECONDS" \
    /usr/bin/env bash -c "systemctl disable --now publicguard.service >/dev/null 2>&1; nft delete table inet publicguard 2>/dev/null; echo publicguard rolled back at \$(date -Is)" >/dev/null
  echo "   OK：${ROLLBACK_SECONDS} 秒后自动回滚，除非执行 sudo bash $0 keep"

  echo "== 6/6 本机自检（内网 IPv4 路径应仍通） =="
  for p in 3000 8123 8888; do
    code="$(curl -s -o /dev/null -m 4 -w '%{http_code}' "http://192.168.2.37:$p/" 2>/dev/null || echo 000)"
    echo "   LAN v4 -> :$p  HTTP $code"
  done

  cat > /tmp/publicguard_report.txt <<REPORT
publicguard installed at $(date -Is)
mode: drop public inbound IPv6 TCP (allow trusted_v6 + icmpv6 + established; UDP untouched)
trusted_v6: ::1/128 fe80::/10 fc00::/7 ${LAN_V6} ${TS_V6}
unit: publicguard.service ($(systemctl is-enabled publicguard.service 2>/dev/null) / $(systemctl is-active publicguard.service 2>/dev/null))
rollback timer: ${ROLLBACK_SECONDS}s
nft:
$(nft list table inet publicguard 2>/dev/null)
REPORT
  echo
  echo "完成。报告：/tmp/publicguard_report.txt"
  if [ "$keep_now" -eq 1 ]; then
    echo
    echo "== --keep：跳过人工确认，立即固化 =="
    do_keep
  else
    echo "外部验证通过后执行：sudo bash $0 keep"
    echo "（也可以下次直接用：sudo bash $0 install --keep，一条命令装完即固化）"
  fi
}

do_keep() {
  need_root "$@" || true
  # systemd-run --on-active 会同时造出 .timer 和 .service 两个 transient 单元，
  # 只 stop timer 有时留不住（服务已经在队列里），两个都停才稳妥。
  systemctl stop "${TIMER_UNIT}.timer" "${TIMER_UNIT}.service" >/dev/null 2>&1 || true
  systemctl reset-failed "${TIMER_UNIT}.service" "${TIMER_UNIT}.timer" >/dev/null 2>&1 || true
  systemctl enable publicguard.service >/dev/null 2>&1 || true
  if nft list table inet "${TABLE}" >/dev/null 2>&1; then
    echo "已固化：回滚保险取消，规则在位，publicguard.service = $(systemctl is-active publicguard.service)"
  else
    echo "警告：规则表 inet ${TABLE} 不存在（可能已被回滚），请重新执行 install" >&2
    exit 1
  fi
}

do_rollback() {
  need_root "$@" || true
  systemctl stop "${TIMER_UNIT}.timer" "${TIMER_UNIT}.service" >/dev/null 2>&1 || true
  systemctl reset-failed "${TIMER_UNIT}.service" "${TIMER_UNIT}.timer" >/dev/null 2>&1 || true
  systemctl disable --now publicguard.service >/dev/null 2>&1 || true
  nft delete table inet "${TABLE}" 2>/dev/null || true
  echo "已撤销：table inet ${TABLE} 已删除，publicguard.service = $(systemctl is-active publicguard.service 2>/dev/null || echo inactive)"
}

do_status() {
  need_root "$@" || true
  echo "== table =="
  nft list table inet "${TABLE}" 2>/dev/null || echo "  (未安装)"
  echo "== unit =="
  echo "  enabled=$(systemctl is-enabled publicguard.service 2>/dev/null || echo -) active=$(systemctl is-active publicguard.service 2>/dev/null || echo -)"
  echo "== 回滚保险 =="
  if systemctl list-timers "${TIMER_UNIT}.timer" --no-pager 2>/dev/null | grep -q "${TIMER_UNIT}"; then
    systemctl list-timers "${TIMER_UNIT}.timer" --no-pager | sed -n '1,2p' | sed 's/^/  /'
  else
    echo "  (无)"
  fi
}

do_test() {
  need_root "$@" || true; require_nft
  gen_nft
  nft -c -f "$NFT_FILE" && echo "语法 OK：$NFT_FILE"
  echo "语义：公网 IPv6 的 TCP 入站全部丢弃；放行 ${LAN_V6} / ${TS_V6} / fe80::/10 / fc00::/7 / ::1 / icmpv6 / 已建立连接；UDP 不动。"
}

do_render() {
  out="${1:-/tmp/publicguard-render.nft}"
  NFT_FILE="$out"
  gen_nft
  echo "写到 $out："
  sed 's/^/  /' "$out"
}

case "${1:-}" in
  install)  do_install  "$@" ;;
  keep)     do_keep     "$@" ;;
  rollback) do_rollback "$@" ;;
  status)   do_status   "$@" ;;
  test)     do_test     "$@" ;;
  render)   shift; do_render "${1:-/tmp/publicguard-render.nft}" ;;
  *) echo "用法: sudo bash $0 {install|keep|status|rollback|test}  |  bash $0 render [文件]"; exit 2 ;;
esac
