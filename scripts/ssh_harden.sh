#!/usr/bin/env bash
# SSH 加固（需要 root，一次性执行）：
#   1) 修好 fail2ban 抓不到日志的问题（journalmatch 只保留 _SYSTEMD_UNIT=ssh.service）
#   2) 让 sshd 只监听 IPv4（关掉 [::]:22，公网 IPv6 上的暴力破解入口）
#   3) 用一次性容器发 6 次错密码，实测「自动封禁」真的生效
#
# 背景见 BACKUP_AND_RECOVERY.md §11。
# 用法：sudo bash scripts/ssh_harden.sh
#       HOST_IP=192.168.2.37 sudo -E bash scripts/ssh_harden.sh   # 自测目标换地址
set -uo pipefail
HOST_IP=${HOST_IP:-192.168.2.37}
REPORT=${REPORT:-/tmp/ssh_harden_report.txt}
: > "$REPORT"
log() { echo "$*" | tee -a "$REPORT"; }

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "需要 root：sudo bash $0"
  exit 1
fi

listeners() { ss -ltn 2>/dev/null | awk '$4 ~ /:22$/ {print $4}' | sort -u | tr '\n' ' '; }

log "=== 1/3 fail2ban：把 journalmatch 收紧到 _SYSTEMD_UNIT=ssh.service ==="
changed=0
for f in /etc/fail2ban/jail.local /etc/fail2ban/jail.d/*.local; do
  [[ -f $f ]] || continue
  cp -a "$f" "$f.bak.$(date +%Y%m%d%H%M%S)"
  if grep -q '^journalmatch' "$f"; then
    sed -i 's|^journalmatch.*|journalmatch = _SYSTEMD_UNIT=ssh.service|' "$f"
  else
    sed -i '/^\[sshd\]/a journalmatch = _SYSTEMD_UNIT=ssh.service' "$f"
  fi
  log "  更新 $f"
  changed=1
done
[[ $changed -eq 1 ]] || log "  !! 没找到 jail.local，跳过（fail2ban 可能未安装）"
fail2ban-client reload >/dev/null 2>&1 || systemctl restart fail2ban || true
sleep 3
if command -v fail2ban-client >/dev/null 2>&1; then
  log "  $(fail2ban-client status sshd 2>&1 | tr '\n' ' ')"
else
  log "  !! fail2ban-client 不存在"
fi

log "=== 2/3 sshd：只监听 IPv4（移除 [::]:22） ==="
log "  改前监听：$(listeners)"
DROPIN=/etc/systemd/system/ssh.socket.d/10-ipv4-only.conf
mkdir -p /etc/systemd/system/ssh.socket.d
[[ -f $DROPIN ]] && cp -a "$DROPIN" "$DROPIN.bak.$(date +%Y%m%d%H%M%S)"
cat > "$DROPIN" <<'EOF'
# 服务器有公网 IPv6，[::]:22 等于把 SSH 暴露给全网扫描器。
# IPv4 侧已有 NAT，局域网与 Tailscale/WireGuard 都走 IPv4，所以这里只留 IPv4。
[Socket]
ListenStream=
ListenStream=0.0.0.0:22
EOF
systemctl daemon-reload
systemctl restart ssh.socket
sleep 3
AFTER="$(listeners)"
log "  改后监听：${AFTER:-<无>}"
if echo "$AFTER" | grep -q '0\.0\.0\.0:22' && ! echo "$AFTER" | grep -q '\[::\]:22'; then
  log "  OK：只在 0.0.0.0:22 监听，IPv6 入口已关闭"
else
  log "  !! 结果不符合预期，回滚 drop-in（保证 SSH 不中断）"
  rm -f "$DROPIN"
  systemctl daemon-reload
  systemctl restart ssh.socket
  sleep 3
  log "  回滚后监听：$(listeners)"
fi

log "=== 3/3 封禁自测：从一个临时测试来源发 6 次错密码 ==="
# 两个坑（2026-10-21 都真的踩到了）：
#  1) 拿「名单里的第一个 IP」当结果，会把早已存在的封禁误判成自测成功，
#     还会顺手解封真正的攻击者 → 必须比较测试前后的名单差异，只解封新增的。
#  2) 用 `docker run alpine` 造失败登录：本机 docker 拉不到镜像（镜像站 DNS 不通），
#     自测被静默跳过，又因为 (1) 显示成 OK。改成不依赖镜像：
#     给 lo 临时挂一个测试来源 IP，用 sshpass 连本机发 6 次错密码，测完删掉。
KNOWN_ATTACKERS=${KNOWN_ATTACKERS:-"62.60.130.193 201.79.24.32"}
TEST_SRC=${TEST_SRC:-10.199.199.1}
TEST_USER=${TEST_USER:-wzc}
banned_ips() {
  fail2ban-client status sshd 2>/dev/null \
    | sed -n 's/.*Banned IP list:[[:space:]]*//p' \
    | tr ' ' '\n' | sed '/^$/d' | sort -u
}
cleanup_test_src() {
  fail2ban-client set sshd unbanip "$TEST_SRC" >/dev/null 2>&1 || true
  ip addr del "$TEST_SRC/32" dev lo >/dev/null 2>&1 || true
}
trap cleanup_test_src EXIT

BEFORE="$(banned_ips)"
log "  自测前封禁：${BEFORE:-<无>}"

command -v sshpass >/dev/null 2>&1 || DEBIAN_FRONTEND=noninteractive apt-get install -y sshpass >/dev/null 2>&1 || true
if command -v sshpass >/dev/null 2>&1; then
  ip -o addr show dev lo 2>/dev/null | grep -qw "$TEST_SRC" || ip addr add "$TEST_SRC/32" dev lo
  log "  测试来源：$TEST_SRC → 127.0.0.1（用户 $TEST_USER，6 次错密码）"
  for i in 1 2 3 4 5 6; do
    sshpass -p "wrong$i" ssh -b "$TEST_SRC" \
      -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
      -o PreferredAuthentications=password -o PubkeyAuthentication=no \
      -o NumberOfPasswordPrompts=1 -o ConnectTimeout=3 \
      "${TEST_USER}@127.0.0.1" true >/dev/null 2>&1
  done
  sleep 8
  AFTER="$(banned_ips)"
  NEW="$(comm -13 <(printf '%s\n' "$BEFORE") <(printf '%s\n' "$AFTER") | sed '/^$/d')"
  log "  自测后封禁：${AFTER:-<无>}"
  if [[ -n ${NEW:-} ]]; then
    log "  OK：自测产生的新增封禁 -> $(echo "$NEW" | tr '\n' ' ')"
  else
    log "  !! 没有产生新的封禁：查 /var/log/fail2ban.log 里的 'Found' 与 'Ban' 行"
    log "     （也可手动复核：journalctl -u ssh --since '2 min ago' | grep -i 'failed password'）"
  fi
else
  log "  !! sshpass 装不上，跳过自测（前两步不受影响）"
fi

# 自测可能误伤既有封禁，这里把已知攻击者补回去（不存在才补，避免刷日志）
for ip in $KNOWN_ATTACKERS; do
  if fail2ban-client status sshd 2>/dev/null | grep -q "$ip"; then
    log "  已知攻击者 $ip 仍在封禁中"
  else
    fail2ban-client set sshd banip "$ip" >/dev/null 2>&1 \
      && log "  已补封已知攻击者 $ip" \
      || log "  !! 补封 $ip 失败"
  fi
done

log "=== 汇总 ==="
log "  sshd 监听：$(listeners)"
log "  fail2ban：$(fail2ban-client status sshd 2>/dev/null | grep -E 'Currently banned|Total banned' | tr '\n' ' ')"
log "  报告文件：$REPORT"
echo
echo "把 ${REPORT} 的内容发我即可。"
