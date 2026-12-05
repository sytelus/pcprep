#!/usr/bin/env bash
# With no arguments, install or upgrade Tailscale from its stable APT channel.
# Preparation passes --boot 0|1 to manage startup without joining a tailnet.
set -Eeuo pipefail
trap 'printf "Tailscale setup failed at line %s (exit %s).\n" "$LINENO" "$?" >&2' ERR
die() { printf 'Tailscale setup failed: %s\n' "$*" >&2; exit 1; }

boot=standalone
case $# in
    0) ;;
    2)
        [[ $1 == --boot && $2 =~ ^[01]$ ]] || die "START_TAILSCALE_AT_BOOT must be 0 or 1 (use --boot 0|1)."
        boot=$2
        ;;
    *) die "Usage: bash install_tailscale.sh [--boot 0|1]" ;;
esac
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091
. /etc/os-release
case ${ID:-} in ubuntu|debian) ;; *) die "A supported Ubuntu or Debian release is required." ;; esac
[[ ${VERSION_CODENAME:-} =~ ^[a-z0-9.-]+$ ]] || die "Invalid or missing VERSION_CODENAME."

echo "Configuring unattended upgrades for packages from the Tailscale repository."
sudo -n true 2>/dev/null || sudo -v || die "Unable to acquire sudo."
sudo install -m 0644 -- "$script_dir/52pcprep-tailscale-updates" /etc/apt/apt.conf.d/52pcprep-tailscale-updates
echo "Installed the Tailscale unattended-upgrades rule."

# Query the database once. A missing package is normal; a broken database is an error.
installed=$(dpkg-query -W -f='${Package} ${db:Status-Status}\n' |
    awk '$1 == "tailscale" && $2 == "installed" {found=1} END {print found+0}')
if [[ $boot == 0 && $installed == 0 ]]; then
    echo "START_TAILSCALE_AT_BOOT=0. No native Tailscale APT package to start at boot."
    echo "The update rule will cover a future installation from Tailscale's repository."
    if command -v tailscale >/dev/null; then
        echo "Found a Tailscale CLI outside APT. Ubuntu unattended-upgrades can only patch the APT package."
    fi
    exit 0
fi

if [[ ${NO_NET:-0} != 0 ]]; then
    [[ $installed == 1 ]] || die "Tailscale is missing and NO_NET is set. Rerun online to install it."
    echo "Offline. Using the installed Tailscale package. Rerun online to check the repository and upgrades."
else
    # APT recognizes both the traditional .list and the newer deb822 .sources format.
    base_url="https://pkgs.tailscale.com/stable/$ID"
    # shellcheck disable=SC2016 # APT expands these field references.
    targets=$(apt-get indextargets --no-release-info --format '$(REPO_URI) $(RELEASE) $(COMPONENT) $(IDENTIFIER)')
    if grep -Fxq "$base_url/ $VERSION_CODENAME main Packages" <<<"$targets"; then
        echo "The stable Tailscale APT repository is already configured for $VERSION_CODENAME."
    else
        echo "Adding Tailscale's signed stable repository for $ID $VERSION_CODENAME."
        tmp=$(mktemp -d)
        trap 'rm -f -- "$tmp/key" "$tmp/list"; rmdir -- "$tmp"' EXIT
        keyring=/usr/share/keyrings/tailscale-archive-keyring.gpg
        curl -fsSL --proto '=https' --proto-redir '=https' "$base_url/$VERSION_CODENAME.noarmor.gpg" -o "$tmp/key"
        curl -fsSL --proto '=https' --proto-redir '=https' "$base_url/$VERSION_CODENAME.tailscale-keyring.list" -o "$tmp/list"
        gpg --batch --show-keys "$tmp/key" >/dev/null
        expected="deb [signed-by=$keyring] $base_url $VERSION_CODENAME main"
        [[ $(sed '/^[[:space:]]*#/d; /^[[:space:]]*$/d' "$tmp/list") == "$expected" ]] \
            || die "Unexpected repository definition from Tailscale."
        sudo install -D -m 0644 -- "$tmp/key" "$keyring"
        sudo install -m 0644 -- "$tmp/list" /etc/apt/sources.list.d/tailscale.list
        echo "Installed the Tailscale repository and its signing key."
    fi
    if [[ $installed == 0 || $boot == standalone ]]; then
        echo "Refreshing package indexes and installing the current Tailscale APT candidate."
        sudo apt-get --error-on=any update
        sudo apt-get install -y tailscale
    else
        echo "Tailscale is already installed. The preparation script will verify automatic updates."
    fi
fi
tailscale version

# Fail2ban bans by source address. Once SSH arrives over Tailscale, a few failed
# logins from your own device would ban its tailnet address. A jail.d file read
# after pcprep's 90-pcprep.local wins, so the exemption survives hardening reruns.
# PCPREP_FAIL2BAN_DIR lets tests use a fixture instead of /etc/fail2ban.
f2b_dir=${PCPREP_FAIL2BAN_DIR:-/etc/fail2ban}
if command -v fail2ban-client >/dev/null &&
    ! grep -qsF '100.64.0.0/10' -- "$f2b_dir"/jail.local "$f2b_dir"/jail.d/*; then
    cat <<'EOF'
RECOMMENDED: Fail2ban is installed. Exempt Tailscale addresses so a few failed logins
from your own devices can't ban them. vps_harden.sh sets this by default; otherwise run:
  printf '[sshd]\nignoreip = 127.0.0.1/8 ::1 100.64.0.0/10 fd7a:115c:a1e0::/48\n' | sudo tee /etc/fail2ban/jail.d/91-tailscale.local && sudo systemctl try-reload-or-restart fail2ban
EOF
fi

case $boot in
    1)
        echo "Starting tailscaled now and enabling it at each boot."
        sudo systemctl enable --now tailscaled.service
        [[ $(systemctl is-enabled tailscaled.service) == enabled ]] || die "tailscaled is not enabled persistently."
        systemctl is-active --quiet tailscaled.service || die "tailscaled is not active."
        echo "Verified tailscaled is running and enabled at boot."
        ;;
    0)
        echo "Turning off tailscaled startup at boot. Any current connection stays active."
        # is-enabled exits nonzero for disabled and masked units. Check the named state.
        state=$(systemctl is-enabled tailscaled.service) || :
        case $state in
            disabled|masked|masked-runtime|enabled-runtime) ;;
            *) sudo systemctl disable tailscaled.service ;;
        esac
        state=$(systemctl is-enabled tailscaled.service) || :
        case $state in
            disabled|masked|enabled-runtime) ;;
            *) die "Could not verify boot startup is off (systemd reported '${state:-unknown}')." ;;
        esac
        echo "Verified tailscaled will not start automatically at boot."
        ;;
esac
if [[ $boot != 0 ]]; then
    echo "To join or check this machine's tailnet, run: bash $script_dir/vps_tailscale_join.sh"
fi
