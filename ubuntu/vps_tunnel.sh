#!/usr/bin/env bash
# Connect this server to a Cloudflare tunnel, so that websites on it can be reached
# without opening a port. Skip this if you use vpsman: `vpsman setup` does the same.
#
# In the Cloudflare dashboard, find Tunnels, create one, and copy the token: the long text
# starting with eyJ in the install command it shows. Then run:
#   sudo bash ubuntu/vps_tunnel.sh            it asks for the token
#   sudo bash ubuntu/vps_tunnel.sh < file     or reads it from a file
#   sudo bash ubuntu/vps_tunnel.sh --replace  to move to a different tunnel
#
# Do not run the install command itself (`cloudflared service install <token>`). It leaves
# the token in the server's logs and in a readable file, and runs cloudflared as root. Here
# the token is encrypted on disk, and cloudflared runs as a throwaway user with no rights.
set -Eeuo pipefail
umask 077
export LC_ALL=C
trap 'printf "Tunnel setup failed at line %s (exit %s).\n" "$LINENO" "$?" >&2' ERR
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

NAME=cloudflared-tunnel-token
STORED=/etc/credstore.encrypted/$NAME
UNIT=/etc/systemd/system/cloudflared.service
METRICS=127.0.0.1:20241

replace=0
case ${1:-} in
    '') ;;
    --replace) replace=1 ;;
    *) sed -n '2,/^set /p' "$0" | sed '$d; s/^# \{0,1\}//'; [[ $1 == --help || $1 == -h ]] && exit 0; exit 2 ;;
esac
(( EUID == 0 )) || die "Run with sudo."
binary=$(readlink -f -- "$(command -v cloudflared)") || die "cloudflared is not installed. Run install_server_tools.sh first."
if [[ -e $UNIT ]] && ! grep -q "$NAME" "$UNIT"; then
    die "$UNIT was made by \`cloudflared service install\`. Remove it first, which stops that tunnel for a moment:
  sudo cloudflared service uninstall
Then rerun this script with a new token: refresh the old one in the Cloudflare dashboard, because it is in this server's logs."
fi

# A token is base64 around a little JSON, whose "t" is the tunnel's id.
tunnel_id() { base64 -d 2>/dev/null | python3 -I -c 'import json, sys; print(json.load(sys.stdin)["t"])' 2>/dev/null; }

if [[ -t 0 ]]; then
    IFS= read -rs -p 'Tunnel token (not shown): ' token
    echo
else
    IFS= read -r token || [[ -n $token ]] || die "No token given."
fi
token=${token//[[:space:]]/}
token=eyJ${token#*eyJ}  # Also accept the whole install command.
new_id=$(tunnel_id <<< "$token") || die "That is not a tunnel token. It should start with eyJ."
old_id=
if [[ -e $STORED ]]; then
    old_id=$(systemd-creds decrypt --name="$NAME" "$STORED" - | tunnel_id) || old_id=unknown
    if [[ $old_id != "$new_id" && $replace == 0 ]]; then
        die "This server is connected to another tunnel ($old_id). Changing it cuts off every site routed there.
If that is what you want: sudo bash $0 --replace"
    fi
fi

if [[ -d /etc/vpsman && $replace == 0 ]]; then
    die "vpsman looks after this server's tunnel. On your own computer, run: vpsman setup
To do it here all the same: sudo bash $0 --replace"
fi

echo "Encrypting the token into $STORED."
install -d -m 0700 "${STORED%/*}"
systemd-creds encrypt --with-key=host --name="$NAME" - "$STORED.new" <<< "$token"
mv -f -- "$STORED.new" "$STORED"
unset -v token

echo "Writing $UNIT."
cat > "$UNIT" <<EOF
# The Cloudflare tunnel connector, shared by every site on this server. Written by pcprep vps_tunnel.sh.
[Unit]
Description=Cloudflare tunnel connector
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
DynamicUser=yes
LoadCredentialEncrypted=$NAME:$STORED
ExecStart=$binary --no-autoupdate tunnel --metrics $METRICS run --token-file \${CREDENTIALS_DIRECTORY}/$NAME
Restart=on-failure
RestartSec=5s
TimeoutStartSec=30
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
NoNewPrivileges=yes
CapabilityBoundingSet=
AmbientCapabilities=
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
SystemCallArchitectures=native
LogRateLimitIntervalSec=30s
LogRateLimitBurst=200

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 -- "$UNIT"
systemctl daemon-reload
systemctl enable --quiet cloudflared.service
echo "Connecting to tunnel $new_id."
systemctl restart cloudflared.service || :
for _ in {1..45}; do
    if curl -fsS --max-time 2 "http://$METRICS/ready" >/dev/null 2>&1; then
        echo "Connected. The connection starts at boot. Add your sites to the tunnel in the Cloudflare dashboard."
        exit 0
    fi
    sleep 1
done
journalctl -u cloudflared.service -n 12 --no-pager -o cat >&2 || :
die "The tunnel did not connect within 45 seconds. cloudflared's last messages are above."
