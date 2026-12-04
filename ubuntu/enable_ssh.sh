#!/usr/bin/env bash
# Toggle public (internet-facing) SSH on a VPS that is otherwise reachable only via Tailscale.
# See vps_secure.md section 8.
set -euo pipefail

SCRIPT_NAME=$(basename "$0")
TS_PORT=41641

usage() {
    cat <<EOF
Usage: $SCRIPT_NAME [--disable | --status | --help]

  (no option)  Re-open SSH (22/tcp) to the whole internet (IPv4 + IPv6).
               Use when Tailscale is down and you got in via console/rescue.
  --disable    Allow SSH only over Tailscale and close public 22/tcp:
                 ufw allow in on tailscale0 to any port 22 proto tcp
                 ufw delete allow 22/tcp
                 ufw allow $TS_PORT/udp
                 ufw status verbose
               Refuses to run if Tailscale is not connected.
  --status     Show firewall rules, Tailscale state and where SSH is reachable from.
  --help       Show this help.
EOF
}

need_ufw() {
    command -v ufw >/dev/null || { echo "Error: ufw is not installed." >&2; exit 1; }
}

tailscale_up() {
    command -v tailscale >/dev/null && tailscale ip -4 >/dev/null 2>&1 \
        && ip link show tailscale0 >/dev/null 2>&1
}

# IP of the SSH client for the current session, if any
ssh_client_ip() {
    echo "${SSH_CONNECTION:-}" | awk '{print $1}'
}

is_tailnet_ip() {
    # Tailscale uses 100.64.0.0/10 (CGNAT) and fd7a:115c:a1e0::/48
    case "$1" in
        fd7a:115c:a1e0:*) return 0 ;;
        100.*)
            local second
            second=$(echo "$1" | cut -d. -f2)
            [[ $second -ge 64 && $second -le 127 ]] ;;
        *) return 1 ;;
    esac
}

public_ssh_open() {
    # A 22/tcp ALLOW rule that is not bound to an interface ("on ...")
    sudo ufw status | grep -E '^22/tcp( \(v6\))? +ALLOW' | grep -vq ' on '
}

do_status() {
    need_ufw
    echo "== Firewall (ufw) =="
    sudo ufw status verbose
    echo
    echo "== Tailscale =="
    if tailscale_up; then
        echo "Connected. Tailnet IPs: $(tailscale ip | tr '\n' ' ')"
        tailscale status 2>/dev/null | head -10
    else
        echo "NOT connected (or not installed)."
    fi
    echo
    echo "== SSH reachability =="
    if public_ssh_open; then
        echo "Public SSH: OPEN (22/tcp reachable from the internet)"
    else
        echo "Public SSH: CLOSED"
    fi
    if sudo ufw status | grep -qE '^22/tcp.* on tailscale0 +ALLOW'; then
        echo "Tailscale SSH: OPEN (22/tcp on tailscale0)"
    else
        echo "Tailscale SSH: no rule for tailscale0"
    fi
    local cip
    cip=$(ssh_client_ip)
    if [[ -n $cip ]]; then
        if is_tailnet_ip "$cip"; then
            echo "This session: from $cip (via Tailscale)"
        else
            echo "This session: from $cip (via PUBLIC internet)"
        fi
    fi
}

do_enable() {
    need_ufw
    echo "Opening public SSH (22/tcp) to the internet..."
    sudo ufw allow 22/tcp comment 'SSH public (enable_ssh.sh)'
    sudo ufw status verbose
    echo
    echo "Public SSH is OPEN. Close it again with: $SCRIPT_NAME --disable"
}

do_disable() {
    need_ufw
    if ! tailscale_up; then
        echo "Error: Tailscale is not connected; closing public SSH could lock you out." >&2
        echo "Run 'sudo tailscale up' first, verify 'ssh <user>@<vps>' over the tailnet, then retry." >&2
        exit 1
    fi
    local cip
    cip=$(ssh_client_ip)
    if [[ -n $cip ]] && ! is_tailnet_ip "$cip"; then
        echo "Warning: this session comes from $cip over the PUBLIC internet."
        echo "It will stay connected, but new public logins will be blocked."
        echo "Make sure 'ssh <user>@<vps>' over Tailscale works before you disconnect."
        echo
    fi
    sudo ufw allow in on tailscale0 to any port 22 proto tcp comment 'SSH via Tailscale'
    sudo ufw delete allow 22/tcp
    sudo ufw allow "$TS_PORT/udp" comment 'Tailscale direct connections'
    sudo ufw status verbose
}

case "${1:-}" in
    "")          do_enable ;;
    --disable)   do_disable ;;
    --status)    do_status ;;
    -h|--help)   usage ;;
    *)           echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
esac
