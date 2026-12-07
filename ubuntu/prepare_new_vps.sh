#!/usr/bin/env bash
# Prepare an Ubuntu VPS for web hosting and agent development.
#
# For a brand-new server, run new_vps.py on your own computer instead. It makes your
# account on the server, runs this script there, and finishes what needs a second login.
#
# To run this script itself, log in to the server as your regular user and run:
#   bash ubuntu/prepare_new_vps.sh
#
# It asks for anything missing at the start, then runs without questions. To answer
# beforehand, set these environment variables:
#   VPS_ACCOUNTS      extra accounts to create, such as "sy_agent sy_dev", or "none"
#   user_name         your name and email, for Git commits made on the server
#   user_email
#   VPS_GITHUB_TOKEN  optional GitHub token, for working on private repositories there
#   VPS_GUIDED        1 when new_vps.py runs this: it does the last steps itself
#
# It creates the accounts, sets up swap and logs, installs tools (no CUDA, PyTorch,
# Azure or workstation packages), upgrades packages, hardens the server, and saves the
# GitHub token. Every step can be repeated safely.
#
# Exit 0: done. Exit 2: done, with findings to review. Anything else: a step failed, or
# the security report found something (see vps_sec_check.sh).
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if [[ $(id -u) == 0 ]]; then
    cat >&2 <<EOF
Run prepare_new_vps.sh as your regular user, without sudo.
On a brand-new server, run new_vps.py on your own computer. It makes that user first.
EOF
    exit 1
fi

export INSTALL_CUDA=0 INSTALL_PYTORCH=0 INSTALL_AZURE_CLI=0 INSTALL_WORKSTATION_PACKAGES=0
export START_TAILSCALE_AT_BOOT=${START_TAILSCALE_AT_BOOT:-1}
export INSTALL_SERVER_PACKAGES=${INSTALL_SERVER_PACKAGES:-1}
# shellcheck source=ubuntu/bootstrap_options.sh
source "$script_dir/bootstrap_options.sh"

# ---- Questions, all at the start
# Keep the token out of the environment of the installers that run below.
github_token=${VPS_GITHUB_TOKEN:-}
unset -v VPS_GITHUB_TOKEN
accounts=${VPS_ACCOUNTS:-}
guided=${VPS_GUIDED:-0}
export user_name=${user_name:-$(git config --global --get user.name 2>/dev/null || :)}
export user_email=${user_email:-$(git config --global --get user.email 2>/dev/null || :)}
default_accounts='sy_agent sy_dev sy_deploy'
if [[ -t 0 ]]; then
    if [[ -z $accounts ]]; then
        echo 'Extra accounts, for agents and deployments. Each logs in with your SSH key and can use sudo.'
        IFS= read -r -p "Accounts, or \"none\" [$default_accounts]: " accounts
    fi
    [[ -n $user_name ]] || IFS= read -r -p 'Your name, for Git commits: ' user_name
    [[ -n $user_email ]] || IFS= read -r -p 'Your email, for Git commits: ' user_email
    if [[ -z $github_token ]]; then
        echo 'GitHub token, only to work on private repositories on this server. Make one that can read'
        echo 'or write "Contents" at https://github.com/settings/personal-access-tokens/new'
        IFS= read -rs -p 'Token (not shown; Enter to skip): ' github_token
        echo
    fi
fi
accounts=${accounts:-$default_accounts}
[[ $accounts == none ]] && accounts=
if [[ ! $user_name =~ [^[:space:]] || ! $user_email =~ [^[:space:]] ]]; then
    echo 'Set user_name and user_email, for Git commits made on this server.' >&2
    exit 1
fi
if [[ -n $github_token && $github_token != github_pat_?* ]]; then
    echo 'The GitHub token should be a fine-grained one, starting with github_pat_.' >&2
    exit 1
fi
select_network_mode

# ---- Accounts and storage
if [[ $NO_NET == 0 ]]; then
    trap 'resume_automatic_updates || echo "Automatic updates stay paused until the next restart." >&2' EXIT
    pause_automatic_updates
fi
# Status 2 means new accounts could not get a shareable key. The hardener
# separately checks the selected admin's effective SSH key before changing access.
users_status=0
if [[ -n $accounts ]]; then
    heading "Accounts: $accounts (add_vps_users.sh)"
    # shellcheck disable=SC2086 # One argument per account name.
    sudo bash -- "$script_dir/add_vps_users.sh" $accounts || users_status=$?
fi
(( users_status == 0 || users_status == 2 )) || exit "$users_status"

# Swap can help during package installation. Local storage setup also works offline.
heading "Swap and logs (vps_storage.py)"
echo "Checking RAM, free disk space, existing swap, and the persistent journal before package setup."
sudo python3 -B -u "$script_dir/vps_storage.py" || {
    storage_status=$?
    printf 'Storage setup failed (exit %d). Review the reported step before rerunning.\n' "$storage_status" >&2
    exit "$storage_status"
}

# ---- Packages and tools
bash -- "$script_dir/prepare_new_box.sh"

if (( users_status == 2 )); then
    me=$(id -un)
    cat >&2 <<EOF

NOTE: New accounts could not be created because $me has no shareable SSH key on
this server. Add your key from your own computer:
  Windows PowerShell: type \$env:USERPROFILE\\.ssh\\id_ed25519.pub | ssh $me@<server> "umask 077; mkdir -p ~/.ssh; cat >> ~/.ssh/authorized_keys"
  Linux, macOS or Git Bash: ssh-copy-id $me@<server>
Then rerun: bash "$script_dir/prepare_new_vps.sh"
EOF
fi

if [[ $NO_NET != 0 ]]; then
    printf 'Offline base and VPS storage setup finished. Rerun online to upgrade packages, harden the VPS, and run the security report:\n  NO_NET=0 bash %q\n' "$script_dir/prepare_new_vps.sh"
    exit 0
fi

# A provider image is often weeks behind. Upgrade all packages once, keeping local configuration.
heading "Upgrade every package"
sudo apt-get --error-on=any update
sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get -y \
    -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade

# ---- Hardening
heading "Hardening (vps_harden.sh)"
echo "Keep this session open."
if [[ $guided == 1 ]]; then echo "new_vps.py does the steps that hardening asks for, and checks exposure again at the end."; fi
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
if [[ -e /run/pcprep-vps-pending && $guided != 1 ]]; then
    echo "SSH confirmation is pending. Follow the second-login instructions above within 10 minutes." >&2
fi

# ---- GitHub, optional
git_status=0
if [[ -n $github_token ]]; then
    heading "GitHub access for $(id -un) (vps_setup_git.sh)"
    VPS_GITHUB_TOKEN=$github_token bash -- "$script_dir/vps_setup_git.sh" || git_status=$?
    if (( git_status )); then
        printf 'GitHub setup failed (exit %d). The server itself is ready. To retry: bash %q\n' "$git_status" "$script_dir/vps_setup_git.sh" >&2
    fi
else
    printf 'No GitHub token given. To add one later: bash %q\n' "$script_dir/vps_setup_git.sh"
fi
unset -v github_token

if [[ $guided == 1 ]]; then
    echo "The server's part is done."
    (( git_status == 0 )) || exit 2
    exit 0
fi

# ---- Security report
# The report elevates itself and preserves the invoking user's SSH and trust settings.
report_status=0
heading "Security report (vps_sec_check.sh)"
bash -- "$script_dir/vps_sec_check.sh" || report_status=$?
case $report_status in
    0) echo "Security report finished with no findings." ;;
    1) echo "Security report exit 1. Review the warnings or error shown above." >&2 ;;
    2) echo "Security report found critical issues. Review them." >&2 ;;
    3) echo "Security report is incomplete. Review the checks that could not run." >&2 ;;
    *) printf 'Security report failed (exit %d). Check the error above.\n' "$report_status" >&2
       exit "$report_status" ;;
esac

# ---- What is left
heading "Finished"
printf 'VPS setup stages finished. Storage checked, hardening exit %d, security report exit %d, GitHub exit %d.\n' \
    "$harden_status" "$report_status" "$git_status"
if [[ -e /run/pcprep-vps-pending ]]; then
    echo "SSH confirmation is still pending. Keep this session open until you confirm access from a second login." >&2
fi
if [[ -f /run/reboot-required ]]; then
    echo "After confirming any staged SSH changes, reboot to finish the upgrade: sudo reboot"
fi
# Joining the tailnet needs an approval, and closing public SSH needs a working
# tailnet login first. Hardening over public SSH keeps direct access.
if [[ $START_TAILSCALE_AT_BOOT != 0 ]]; then
    joined=0
    tailscale status >/dev/null 2>&1 && joined=1
    public_ssh=0
    sudo ufw status verbose 2>/dev/null |
        grep -qE '^(22|22/tcp|OpenSSH)( \(v6\))?[[:space:]]+(ALLOW|LIMIT) IN[[:space:]]+Anywhere' && public_ssh=1
    if (( ! joined || public_ssh )); then
        echo
        echo "Manual steps to finish (keep this session open until a tailnet login works):"
        step=1
        if (( ! joined )); then
            printf '  %d. Join your tailnet and approve the login URL it prints:\n       bash %q\n' "$step" "$script_dir/vps_tailscale_join.sh"
            step=$((step + 1))
        fi
        printf '  %d. From a tailnet device, log in with ssh %s@<this VPS'"'"'s Tailscale name>, then make SSH tailnet-only:\n' "$step" "$(id -un)"
        printf '       sudo bash %q --disable\n       bash %q --only access\n' "$script_dir/enable_ssh.sh" "$script_dir/vps_sec_check.sh"
    fi
fi
echo
echo "Next, to host websites on this server, run vpsman on your own computer: https://github.com/sytelus/vpsman"
# Retain findings in the exit status.
if (( harden_status == 2 || git_status )); then exit 2; fi
exit "$report_status"
