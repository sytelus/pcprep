#!/usr/bin/env bash
# Prepare an Ubuntu VPS for web hosting and agent development. Run as your
# regular user. This skips CUDA, PyTorch, Azure tools and workstation-only
# packages, adds the sy_agent, sy_dev and sy_deploy accounts, sizes swap and the
# persistent journal, starts Tailscale at boot by default, and upgrades packages.
# An online run finishes with hardening, a security report, and interactive GitHub
# setup, then prints the manual Tailscale join and tailnet-only SSH steps.
set -euo pipefail
if [[ $(id -u) == 0 ]]; then
    echo "Run prepare_new_vps.sh as your regular user, without sudo." >&2
    exit 1
fi
printf 'Before setting up this VPS, read learnings/vps_setup.md.\nPress any key to continue... ' >&2
if ! IFS= read -r -n 1 _; then
    printf '\nNo key received. VPS setup stopped.\n' >&2
    exit 1
fi
printf '\n' >&2

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
export INSTALL_CUDA=0 INSTALL_PYTORCH=0 INSTALL_AZURE_CLI=0 INSTALL_WORKSTATION_PACKAGES=0
export START_TAILSCALE_AT_BOOT=${START_TAILSCALE_AT_BOOT:-1}
export INSTALL_SERVER_PACKAGES=${INSTALL_SERVER_PACKAGES:-1}
# shellcheck source=ubuntu/bootstrap_options.sh
source "$script_dir/bootstrap_options.sh"
select_network_mode
if [[ $NO_NET == 0 ]]; then
    echo "After package setup, this session will run VPS hardening, the security report, and interactive GitHub setup."
fi
# Status 2 means new service accounts could not get a shareable key. The hardener
# separately checks the selected admin's effective SSH key before changing access.
users_status=0
sudo bash -- "$script_dir/add_vps_users.sh" || users_status=$?
(( users_status == 0 || users_status == 2 )) || exit "$users_status"

# Swap can help during package installation. Local storage setup also works offline.
echo "Checking RAM, free disk space, existing swap, and the persistent journal before package setup."
sudo python3 -B -u "$script_dir/vps_storage.py" || {
    storage_status=$?
    printf 'Storage setup failed (exit %d). Review the reported step before rerunning.\n' "$storage_status" >&2
    exit "$storage_status"
}
bash -- "$script_dir/prepare_new_box.sh" "$@"

if (( users_status == 2 )); then
    me=$(id -un)
    cat >&2 <<EOF

NOTE: New service accounts could not be created because $me has no shareable
SSH key on this server. Add your key from your own computer:
  Windows PowerShell: type \$env:USERPROFILE\\.ssh\\id_ed25519.pub | ssh $me@<server> "umask 077; mkdir -p ~/.ssh; cat >> ~/.ssh/authorized_keys"
  Linux, macOS or Git Bash: ssh-copy-id $me@<server>
Then rerun: bash "$script_dir/prepare_new_vps.sh"
EOF
fi

if [[ $NO_NET != 0 ]]; then
    printf 'Offline base and VPS storage setup finished. Rerun online to upgrade packages, harden the VPS, run the security report, and configure GitHub:\n  NO_NET=0 bash %q\n' "$script_dir/prepare_new_vps.sh"
    exit 0
fi

# A provider image is often weeks behind. Upgrade all packages once, keeping local configuration.
echo "Upgrading the installed packages."
sudo apt-get --error-on=any update
sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get -y \
    -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade

echo "Running VPS hardening with sudo. Keep this session open."
echo "If SSH changes are staged, use the printed command in a second SSH login within 10 minutes."
# Forward the hardener's supported options through sudo. Sudo sets SUDO_USER to the invoking admin.
hardening_env=SSH_CONNECTION,SSH_ALLOWED_USER,SSH_ACCESS_MODE,SSH_PORT,AUTO_REBOOT,AUTO_REBOOT_TIME,RECIDIVE,VPS_KEEP_UNITS,AGENT_USERS,TUNNEL_HOSTNAME,NO_COLOR
hardening_env+=,FAIL2BAN_IGNOREIP,FAIL2BAN_MAXRETRY,FAIL2BAN_FINDTIME,FAIL2BAN_BANTIME
hardening_env+=,FAIL2BAN_RECIDIVE_MAXRETRY,FAIL2BAN_RECIDIVE_FINDTIME,FAIL2BAN_RECIDIVE_BANTIME
harden_status=0
sudo --preserve-env="$hardening_env" bash -- "$script_dir/vps_harden.sh" || harden_status=$?
case $harden_status in
    0) echo "VPS hardening phases finished." ;;
    2) echo "VPS hardening finished with findings. Review the items listed above." >&2 ;;
    *) printf 'VPS hardening failed (exit %d). Fix the reported error and rerun preparation.\n' "$harden_status" >&2
       exit "$harden_status" ;;
esac
if [[ -e /run/pcprep-vps-pending ]]; then
    echo "SSH confirmation is pending. Follow the second-login instructions above while the security report runs." >&2
fi

# The report elevates itself and preserves the invoking user's SSH and trust settings.
echo "Running the read-only VPS security report."
report_status=0
bash -- "$script_dir/vps_sec_check.sh" || report_status=$?
case $report_status in
    0) echo "Security report finished with no findings." ;;
    1) echo "Security report exit 1. Review the warnings or error shown above." >&2 ;;
    2) echo "Security report found critical issues. Review them before entering a GitHub token." >&2 ;;
    3) echo "Security report is incomplete. Review the checks that could not run." >&2 ;;
    *) printf 'Security report failed (exit %d). Check the error above.\n' "$report_status" >&2
       exit "$report_status" ;;
esac

echo "Starting GitHub setup for $(id -un)."
bash -- "$script_dir/vps_setup_git.sh" || {
    git_status=$?
    printf 'GitHub setup failed (exit %d). To retry as your regular user, run:\n  bash %q\n' "$git_status" "$script_dir/vps_setup_git.sh" >&2
    exit "$git_status"
}
printf 'VPS setup stages finished. Storage checked, hardening exit %d, security report exit %d, GitHub setup successful.\n' "$harden_status" "$report_status"
if [[ -e /run/pcprep-vps-pending ]]; then
    echo "SSH confirmation is still pending. Keep this session open until you confirm access from a second login." >&2
fi
if [[ -f /run/reboot-required ]]; then
    echo "After confirming any staged SSH changes, reboot to finish the upgrade: sudo reboot"
fi
# Joining the tailnet and closing public SSH are manual: the join needs a browser
# approval, and closing SSH needs a working tailnet login first. Hardening ran
# with SSH still public, so it kept direct access.
if [[ $START_TAILSCALE_AT_BOOT != 0 ]]; then
    joined=0
    tailscale status >/dev/null 2>&1 && joined=1
    public_ssh=0
    sudo ufw status 2>/dev/null |
        grep -qE '^(22|22/tcp|OpenSSH)( \(v6\))?[[:space:]]+(ALLOW|LIMIT) IN[[:space:]]+Anywhere' && public_ssh=1
    if (( ! joined || public_ssh )); then
        echo
        echo "Manual steps to finish (keep this session open until a tailnet login works):"
        step=1
        if (( ! joined )); then
            printf '  %d. Join your tailnet and approve the login URL it prints:\n       bash %q\n' "$step" "$script_dir/vps_tailscale_join.sh"
            step=$((step + 1))
        fi
        if (( public_ssh || ! joined )); then
            printf '  %d. From a tailnet device, log in with ssh %s@<this VPS'"'"'s Tailscale name>, then make SSH tailnet-only:\n' "$step" "$(id -un)"
            printf '       sudo bash %q --disable\n       bash %q --only access\n' "$script_dir/enable_ssh.sh" "$script_dir/vps_sec_check.sh"
        fi
    fi
fi
# Retain security findings even when the final Git command succeeds.
if (( harden_status == 2 )); then exit 2; fi
exit "$report_status"
