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
