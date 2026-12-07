#!/usr/bin/env bash
# Install the server tools prepare_new_vps.sh wants (INSTALL_SERVER_PACKAGES=1):
#
#   cloudflared  Cloudflare Tunnel client, from Cloudflare's signed APT repository.
#                Installed only; `sudo bash vps_tunnel.sh` (or vpsman) connects a tunnel.
#   caddy        Web server with automatic HTTPS, from Caddy's signed repository
#                (Ubuntu's own package is years old). It runs, ready for sites in
#                /etc/caddy/sites, and listens on nothing until you add one.
#   cockpit      Browser admin console on port 9090, from Ubuntu's archive, without
#                recommended extras (NetworkManager and udisks2 would fight the
#                VPS's own networking and hardening). Reach it over Tailscale.
#   sysstat      Collects CPU, memory, disk and network history every 10 minutes (sar).
#   etckeeper    Keeps /etc in a root-only Git repository, committing before and
#                after every APT run and daily, so every config change is recorded.
#
# Ubuntu's security updates cover cockpit, sysstat and etckeeper. The installed
# 53pcprep-app-updates rule lets unattended-upgrades update cloudflared and caddy.
#
# Usage: bash install_server_tools.sh        (NO_NET=1 skips the network steps)
set -Eeuo pipefail
trap 'printf "Server tools setup failed at line %s (exit %s).\n" "$LINENO" "$?" >&2' ERR
die() { printf 'Server tools setup failed: %s\n' "$*" >&2; exit 1; }
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=ubuntu/apt_vendor_repo.sh
. "$script_dir/apt_vendor_repo.sh"
export DEBIAN_FRONTEND=noninteractive

CLOUDFLARE_KEY_FINGERPRINT=CC94B39C77AE7342A68B89628A682D308D4E5E73
CADDY_KEY_FINGERPRINT=65760C51EDEA2017CEA2CA15155B6D79CA56EA34

sudo -n true 2>/dev/null || sudo -v || die "Unable to acquire sudo."
install_app_update_policy "$script_dir"
if [[ ${NO_NET:-0} != 0 ]]; then
    echo "Offline. Skipping cloudflared, Caddy, Cockpit, sysstat and etckeeper; rerun online to install them."
    exit 0
fi

add_vendor_repo cloudflared https://pkg.cloudflare.com/cloudflared any \
    https://pkg.cloudflare.com/cloudflare-public-v2.gpg "$CLOUDFLARE_KEY_FINGERPRINT"
add_vendor_repo caddy-stable https://dl.cloudsmith.io/public/caddy/stable/deb/debian any-version \
    https://dl.cloudsmith.io/public/caddy/stable/gpg.key "$CADDY_KEY_FINGERPRINT"
sudo apt-get --error-on=any update

# Each package must come from where its updates will come from.
declare -A want=(
    [cloudflared]=https://pkg.cloudflare.com/
    [caddy]=https://dl.cloudsmith.io/
    [cockpit]=archive
    [sysstat]=archive
    [etckeeper]=archive
)
for pkg in cloudflared caddy cockpit sysstat etckeeper; do
    read -r candidate source < <(apt_candidate_source "$pkg")
    [[ -n $candidate && $candidate != "(none)" ]] || die "APT has no $pkg package. Is the universe component enabled?"
    if [[ ${want[$pkg]} == archive ]]; then
        [[ $source == *ubuntu.com/* || $source == */ubuntu || $source == */ubuntu-ports ]] ||
            die "APT would install $pkg $candidate from '${source:-unknown}', not Ubuntu's archive. Check APT pins."
    else
        [[ $source == "${want[$pkg]}"* ]] ||
            die "APT would install $pkg $candidate from '${source:-unknown}', not ${want[$pkg]}. Check APT pins."
    fi
    echo "$pkg $candidate will come from $source."
done

# sysstat records history only when enabled. Preseed the answer for a fresh install.
echo 'sysstat sysstat/enable boolean true' | sudo debconf-set-selections
sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends cloudflared caddy cockpit sysstat etckeeper

if grep -qs '^ENABLED="true"' /etc/default/sysstat; then
    echo "sysstat history collection is already enabled."
else
    echo "Enabling sysstat history collection."
    # Where the image already had sysstat turned off, as Ubuntu 24.04's does, the package
    # takes its answer from this file rather than from the one given above.
    sudo sed -i 's/^ENABLED=.*/ENABLED="true"/' /etc/default/sysstat
fi
sudo systemctl enable --now sysstat.service
grep -qs '^ENABLED="true"' /etc/default/sysstat || die "sysstat collection is still disabled in /etc/default/sysstat."

# Replace the package's own welcome page. A Caddyfile you edited is left alone.
caddyfile=/etc/caddy/Caddyfile
stock=$(dpkg-query -W -f='${Conffiles}\n' caddy | awk -v f="$caddyfile" '$1 == f {print $2}')
if [[ $(md5sum < "$caddyfile" | cut -d' ' -f1) == "$stock" ]]; then
    sudo install -d -m 0755 /etc/caddy/sites
    sudo tee "$caddyfile" >/dev/null <<'CADDY'
# Managed by pcprep install_server_tools.sh until you edit it.
# Put each site in its own file in /etc/caddy/sites, then: sudo systemctl reload caddy
# Sites listen on this server only, for a Cloudflare tunnel to reach. For example:
#
#   http://:8080 {
#       root * /srv/www/example
#       file_server
#   }
{
	default_bind 127.0.0.1 [::1]
	auto_https off
}

import /etc/caddy/sites/*
CADDY
    caddy validate --config "$caddyfile" --adapter caddyfile >/dev/null 2>&1 || die "Caddy rejected the new $caddyfile."
    sudo systemctl restart caddy.service
    echo "Caddy is running and ready for sites in /etc/caddy/sites. It listens on no public port."
fi

# Every package keeps working without a service of its own except these.
for unit in caddy.service cockpit.socket sysstat.service; do
    [[ $(systemctl is-enabled "$unit" 2>/dev/null) == enabled ]] || die "$unit is not enabled at boot."
done
sudo test -d /etc/.git || die "etckeeper did not create its repository in /etc/.git."
systemctl is-enabled --quiet etckeeper.timer 2>/dev/null || echo "etckeeper.timer is not enabled; /etc is still committed on every APT run."

echo "Installed: $(cloudflared --version 2>&1 | head -n1); caddy $(caddy version | cut -d' ' -f1); cockpit $(dpkg-query -W -f='${Version}' cockpit); sysstat and etckeeper."
echo "Cockpit: https://<this server's Tailscale name>:9090 from a tailnet device. It logs in with an account password."
