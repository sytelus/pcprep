#!/usr/bin/env bash
# Join this machine to a tailnet, enable MagicDNS and disable this device's key expiry.
# Run interactively after preparation. An optional TS_API_TOKEN authorizes admin settings.
#   bash ubuntu/vps_tailscale_join.sh [hostname]
# For an unattended join, put an auth key in a private file and its path in
# TS_AUTHKEY_FILE. TS_LOGIN_SERVER joins a Headscale server instead of Tailscale.
# Exit 0: verified. Exit 1: join/check failed. Exit 2: joined, with manual admin steps.
set -Eeuo pipefail
export LC_ALL=C
trap 'printf "Tailscale join failed at line %s (exit %s).\n" "$LINENO" "$?" >&2; exit 1' ERR
die() { printf 'Tailscale join failed: %s\n' "$*" >&2; exit 1; }
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

default_name=$(hostname)
default_name=${default_name%%.*}
(( $# <= 1 )) || die "Usage: bash $0 [hostname]"
given=${1:-}
while true; do
    if [[ -n $given ]]; then
        name=$given
        given=
    else
        printf 'Tailscale hostname [%s]: ' "$default_name" >&2
        IFS= read -r name || die "No hostname was entered. Run interactively and press Enter to use the machine name."
        name=${name:-$default_name}
    fi
    if [[ $name =~ ^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$ ]]; then
        name=${name,,}
        break
    fi
    echo "Enter a single hostname of 1–63 letters, digits or hyphens, starting and ending with a letter or digit." >&2
done

printf 'Will connect this machine as %s, check tailnet-wide MagicDNS and check key expiry for this device.\n' "$name"
command -v tailscale >/dev/null || die "Install the native client first: bash $script_dir/install_tailscale.sh --boot 1"
[[ -x /usr/bin/python3 ]] || die "Install python3 to read Tailscale status and check admin settings."
echo "Starting the local tailscaled service if needed."
sudo systemctl start tailscaled.service
systemctl is-active --quiet tailscaled.service || die "tailscaled did not become active."

settings="$script_dir/tailscale_join_settings.py"
state=$(/usr/bin/python3 -I "$settings" --state)
case $state in
    NeedsLogin)
        join=(--hostname="$name")
        if [[ -n ${TS_LOGIN_SERVER:-} ]]; then join+=(--login-server="$TS_LOGIN_SERVER"); fi
        if [[ -n ${TS_AUTHKEY_FILE:-} ]]; then
            echo "Joining as $name with the auth key in $TS_AUTHKEY_FILE."
            join+=(--auth-key="file:$TS_AUTHKEY_FILE" --timeout=2m)
        else
            echo "Joining as $name. Open the login URL Tailscale prints and approve this machine if prompted."
        fi
        sudo tailscale up "${join[@]}"
        ;;
    Running|Stopped)
        echo "This machine already has a Tailscale profile. Setting its hostname to $name."
        sudo tailscale set --hostname="$name"
        if [[ $state == Stopped ]]; then
            echo "Reconnecting with the profile's saved settings."
            sudo tailscale up
        fi
        ;;
    NeedsMachineAuth)
        die "Approve this machine at https://login.tailscale.com/admin/machines and rerun this script."
        ;;
    *) die "tailscaled reported '$state'. Check tailscale status and rerun." ;;
esac

echo "Checking the connection and admin settings."
# Keep the optional bearer token with the invoking user. Only local service and CLI
# changes above require sudo. The helper reports a distinct result for manual work.
result=0
/usr/bin/python3 -I -u "$settings" "$name" || result=$?
if [[ $result == 0 || $result == 2 ]]; then
    echo "Current tailnet status:"
    tailscale status
fi
case $result in
    0) echo "Complete. This machine is connected, MagicDNS is on, and its key expiry is disabled." ;;
    2) echo "Connected. Complete the admin steps printed above to finish setup." >&2 ;;
    *) die "Could not verify the join. Check tailscale status before retrying." ;;
esac
exit "$result"
