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

log "=== 3/3 封禁自测：一次性容器发 6 次错密码 ==="
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  docker run --rm alpine:3.20 sh -c "apk add --no-cache openssh-client sshpass >/dev/null 2>&1; for i in 1 2 3 4 5 6; do sshpass -p \"wrong\$i\" ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o PreferredAuthentications=password -o PubkeyAuthentication=no -o ConnectTimeout=3 root@${HOST_IP} true >/dev/null 2>&1; done; echo tried" >/dev/null 2>&1
  sleep 8
  BANNED="$(fail2ban-client status sshd 2>/dev/null | grep -i 'Banned IP list' || true)"
  log "  $BANNED"
  IP="$(echo "$BANNED" | grep -oE '([0-9]{1,3}\.){3}[0-9]{1,3}' | head -1)"
  if [[ -n ${IP:-} ]]; then
    log "  OK：自测来源 ${IP} 已被自动封禁 → 策略生效"
    fail2ban-client set sshd unbanip "$IP" >/dev/null 2>&1 && log "  已解封自测来源 ${IP}（避免影响容器网络）"
  else
    log "  !! 没看到封禁：看 /var/log/fail2ban.log 里 'Found' 与 'Ban' 行"
  fi
else
  log "  !! docker 不可用，跳过自测"
fi

log "=== 汇总 ==="
log "  sshd 监听：$(listeners)"
log "  fail2ban：$(fail2ban-client status sshd 2>/dev/null | grep -E 'Currently banned|Total banned' | tr '\n' ' ')"
log "  报告文件：$REPORT"
echo
echo "把 ${REPORT} 的内容发我即可。"
