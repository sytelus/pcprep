# Sourced by the Ubuntu bootstrap and its installers, including standalone runs.
export INSTALL_CUDA=${INSTALL_CUDA:-0}
export INSTALL_AZURE_CLI=${INSTALL_AZURE_CLI:-0}
# prepare_new_vps.sh opts in before calling the shared setup.
export START_TAILSCALE_AT_BOOT=${START_TAILSCALE_AT_BOOT:-0}
# Desktop, media and hardware packages that a server does not need and that add
# attack surface. prepare_new_vps.sh sets this to 0.
export INSTALL_WORKSTATION_PACKAGES=${INSTALL_WORKSTATION_PACKAGES:-1}
# cloudflared, Caddy, Cockpit, sysstat collection and etckeeper (install_server_tools.sh).
# prepare_new_vps.sh sets this to 1.
export INSTALL_SERVER_PACKAGES=${INSTALL_SERVER_PACKAGES:-0}

# A heading, which says what is about to happen and which script does it.
heading() { printf '\n==> %s\n' "$*"; }

bool_is_true() {
    case "${1:-0}" in
        1|y|Y|yes|YES|true|TRUE|on|ON) return 0 ;;
        *) return 1 ;;
    esac
}

# The VPS wrapper and workstation setup share one online/offline decision.
net_ok() {
    if command -v curl >/dev/null 2>&1; then
        curl -fsSI --max-time 5 https://clients3.google.com/generate_204 >/dev/null && return 0
        curl -fsSI --max-time 5 https://www.google.com >/dev/null && return 0
        curl -fsSI --max-time 5 --resolve www.google.com:443:142.250.72.14 https://www.google.com >/dev/null 2>&1 && return 0
    fi
    if command -v nc >/dev/null 2>&1; then
        nc -zw3 142.250.72.14 443 >/dev/null 2>&1 && return 0
        nc -zw3 1.1.1.1 443 >/dev/null 2>&1 && return 0
        nc -zw3 8.8.8.8 53 >/dev/null 2>&1 && return 0
    fi
    if command -v git >/dev/null 2>&1; then
        GIT_TERMINAL_PROMPT=0 git ls-remote https://github.com/git/git.git HEAD >/dev/null 2>&1 && return 0
    fi
    return 1
}

select_network_mode() {
    local response
    [[ -z ${NO_NET:-} ]] || return 0
    echo "Checking Internet connection..."
    if net_ok; then
        export NO_NET=0
    else
        echo "Internet connectivity test failed."
        if ! IFS= read -r -p "No internet detected. Continue offline? (y/N): " response || [[ ! $response =~ ^[Yy]$ ]]; then
            echo "Aborting."
            return 1
        fi
        export NO_NET=1
    fi
}

# A new cloud server updates itself during its first minutes, and only one program
# can use APT at a time. Let that finish, then hold off further automatic updates
# while setup installs packages. Their timers stay on, because setup checks them.
# Everything here is in /run, so a restart also ends the pause.
pcprep_run_dir=${PCPREP_RUN_DIR:-/run}

pause_automatic_updates() {
    local unit state waited=0
    [[ -d /run/systemd/system ]] || return 0
    if command -v cloud-init >/dev/null; then
        echo "Waiting for the provider's first-boot setup (cloud-init) to finish."
        timeout 900 cloud-init status --wait >/dev/null || echo "cloud-init did not finish cleanly. Continuing."
    fi
    echo "Pausing automatic package updates during setup."
    sudo touch "$pcprep_run_dir/pcprep-updates-paused"
    for unit in apt-daily.service apt-daily-upgrade.service; do
        sudo mkdir -p "$pcprep_run_dir/systemd/system/$unit.d"
        printf '[Unit]\nConditionPathExists=!%s/pcprep-updates-paused\n' "$pcprep_run_dir" |
            sudo tee "$pcprep_run_dir/systemd/system/$unit.d/pcprep.conf" >/dev/null
    done
    sudo systemctl daemon-reload
    for unit in apt-daily.service apt-daily-upgrade.service; do
        while state=$(systemctl show --property=ActiveState --value "$unit") && [[ $state == activ* || $state == deactivating ]]; do
            (( waited % 60 )) || echo "Waiting for the automatic update that is already running ($unit)."
            (( waited < 1800 )) || { echo "$unit is still running after 30 minutes. Check it and rerun." >&2; return 1; }
            sleep 5
            waited=$((waited + 5))
        done
    done
}

resume_automatic_updates() {
    sudo rm -f -- "$pcprep_run_dir/pcprep-updates-paused" \
        "$pcprep_run_dir/systemd/system/apt-daily.service.d/pcprep.conf" \
        "$pcprep_run_dir/systemd/system/apt-daily-upgrade.service.d/pcprep.conf"
    [[ ! -d /run/systemd/system ]] || sudo systemctl daemon-reload
}
