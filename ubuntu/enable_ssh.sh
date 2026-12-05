#!/usr/bin/env bash
# Manage UFW's TCP/22 rule for a VPS with OpenSSH and Tailscale. See vps_secure.md section 8.
set -euo pipefail
export LC_ALL=C
name=${0##*/}
ufw_cmd=(ufw)
if (( EUID != 0 )); then ufw_cmd=(sudo ufw); fi
tail_ips=()
ssh_port=22

usage() {
    cat <<EOF
Usage: $name [--enable | --disable | --status | --help]
       $name --check-tailscale PORT [LOCAL_TAILSCALE_IP]

  --enable   Add the unrestricted UFW allow rule for TCP/22 (also the default).
  --disable  Allow TCP/22 on tailscale0 and UDP/41641, then remove the
             unrestricted TCP/22 allow rule. Additional SSH rules are reported.
  --status   Show UFW policy, local TCP/22 listeners, Tailscale and this session.
  --check-tailscale  Read-only check of UFW policy, Tailscale and a listener on PORT.
             An optional address must be a usable local Tailscale destination.
  --help     Show this help.

Changes require active UFW. Run --disable with a working tailnet login.
Check actual reachability with a new SSH connection from the network of interest.
EOF
}

run_ufw() {
    local rc
    "${ufw_cmd[@]}" "$@" || {
        rc=$?
        printf 'Error: ufw %s failed (exit %d).\n' "$*" "$rc" >&2
        return "$rc"
    }
}

read_firewall() {
    firewall_state=unknown
    firewall_report=''
    if ! command -v ufw >/dev/null; then
        echo 'Error: ufw is unavailable.' >&2
        return 1
    fi
    firewall_report=$(run_ufw status verbose) || return "$?"
    case ${firewall_report%%$'\n'*} in
        'Status: active')
            incoming_policy=$(awk '/^Default: / && $3 ~ /^\(incoming\),?$/ {print $2; exit}' <<< "$firewall_report") || return "$?"
            public_families=$(ssh_rules public) || return "$?"
            tailnet_families=$(ssh_rules tailnet) || return "$?"
            other_allows=$(ssh_rules other) || return "$?"
            firewall_state=active
            ;;
        'Status: inactive') firewall_state=inactive ;;
        *) echo 'Error: unrecognized UFW status.' >&2; return 1 ;;
    esac
}

require_active() {
    read_firewall || return "$?"
    if [[ $firewall_state != active ]]; then
        echo 'Error: UFW is inactive. Its rules cannot control current SSH access.' >&2
        return 1
    fi
}

# Inspect one verbose UFW snapshot. Only an exact, unscoped 22/tcp ALLOW IN
# from Anywhere is the rule this script deletes. Other possible matches are
# evidence to show the operator, including app profiles, port ranges and LIMIT.
ssh_rules() {
    awk -v query="$1" -v ssh_port="$ssh_port" -v local_ips="${tail_ips[*]}" '
        function includes_port(dest,    words,n,ports,i,ends,p) {
            sub(/ *\(.*/, "", dest)
            n = split(dest, words, " ")
            p = words[n]
            if (p ~ /\/[a-z][a-z0-9-]*$/ && p !~ /\/tcp$/) return 0
            sub(/\/tcp$/, "", p)
            # A bare address, Anywhere, or an unfamiliar format may apply to all ports.
            if (p !~ /^[0-9]+(:[0-9]+)?(,[0-9]+(:[0-9]+)?)*$/) return 1
            n = split(p, ports, ",")
            for (i = 1; i <= n; i++) {
                split(ports[i], ends, ":")
                if (ends[1]+0 <= ssh_port && (ends[2] == "" ? ends[1] : ends[2])+0 >= ssh_port) return 1
            }
            return 0
        }
        {
            row = $0
            sub(/[[:space:]]+#.*/, "")
            if (!match($0, /[[:space:]]+(ALLOW|LIMIT|DENY|REJECT) IN[[:space:]]+/)) next
            dest = substr($0, 1, RSTART-1)
            source = substr($0, RSTART+RLENGTH)
            split(substr($0, RSTART, RLENGTH), action, " ")
            sub(/[[:space:]]+$/, "", source)
            family = ($0 ~ /\(v6\)|[[:xdigit:]]*:[[:xdigit:]]*:/) ? "IPv6" : "IPv4"
            gsub(/ \(v6\)/, "", dest)
            gsub(/ \(v6\)/, "", source)
            split(dest, target, / on /)
            iface = target[2]
            if (!includes_port(target[1])) next
            exact = (target[1] == ssh_port "/tcp" && action[1] == "ALLOW" && source == "Anywhere")
            public_rule = (exact && iface == "")
            tail_rule = (exact && iface == "tailscale0")
            if ((query == "public" && public_rule) || (query == "tailnet" && tail_rule))
                found[family] = 1
            if (query == "other" && iface != "tailscale0" && !public_rule && action[1] ~ /^(ALLOW|LIMIT)$/)
                print row
            # Check blanket blocks in order. A source- or address-specific exception
            # does not establish that every tailnet or public client is blocked.
            port = target[1]
            sub(/ *\(.*/, "", port)
            any_dest = (port ~ /^(Anywhere|[0-9]+(:[0-9]+)?(,[0-9]+(:[0-9]+)?)*)(\/tcp)?$/)
            any_source = (source ~ /^Anywhere(\/tcp)?([[:space:]]+\((log|log-all)\))?$/)
            tail_grant = (iface == "tailscale0" && any_dest && action[1] ~ /^(ALLOW|LIMIT)$/)
            if (query == "tailnet-access" && tail_grant) found[family] = 1
            if (action[1] ~ /^(DENY|REJECT)$/ && any_dest && any_source) {
                tail_family = (family == "IPv6" ? local_ips ~ /:/ : local_ips ~ /\./)
                if (query == "tailnet-block" && tail_family && !tail_seen[family] &&
                    (iface == "" || iface == "tailscale0")) print row
                if (query == "public-block" && !public_seen[family] && iface == "") print row
            }
            if (tail_grant && any_source && action[1] == "ALLOW") tail_seen[family] = 1
            if (public_rule) public_seen[family] = 1
        }
        END {
            if (query == "public" || query == "tailnet" || query == "tailnet-access") {
                if (found["IPv4"]) printf "IPv4"
                if (found["IPv6"]) printf "%sIPv6", found["IPv4"] ? " " : ""
            }
        }
    ' <<< "$firewall_report"
}

report_firewall() {
    if [[ -n $firewall_report ]]; then printf '%s\n' "$firewall_report"; fi
    if [[ $firewall_state == active ]]; then
        printf 'Public SSH rule (ufw allow 22/tcp): %s\n' "${public_families:-none listed}"
        printf 'TCP/22 allow rule on tailscale0: %s\n' "${tailnet_families:-none listed}"
        printf 'Incoming UFW policy for unmatched traffic: %s\n' "${incoming_policy:-unknown}"
        if [[ -n $other_allows ]]; then
            printf 'Other inbound rules that may allow TCP/22 outside tailscale0:\n%s\n' "$other_allows"
        fi
    elif [[ $firewall_state == inactive ]]; then
        echo 'Public SSH: UNKNOWN (UFW is inactive).'
    else
        echo 'Public SSH: UNKNOWN (UFW status unavailable).'
    fi
}

report_listeners() {
    local listeners
    if listeners=$(ss -H -ltn "sport = :$ssh_port"); then
        listen_addresses=$(awk 'NF {print $4}' <<< "$listeners") || return "$?"
        if [[ -n $listen_addresses ]]; then
            printf 'Local TCP/%s listening addresses:\n%s\n' "$ssh_port" "$listen_addresses"
        else
            echo "Local TCP/$ssh_port listeners: none."
        fi
    else
        echo "Local TCP/$ssh_port listeners: UNKNOWN (ss failed)." >&2
        return 1
    fi
}

listens_on() {
    local addr=$1 endpoint wildcard="0.0.0.0:$ssh_port"
    if [[ $addr == *:* ]]; then wildcard="[::]:$ssh_port"; fi
    while IFS= read -r endpoint; do
        endpoint=${endpoint//%tailscale0/}
        if [[ $endpoint == "*:$ssh_port" || $endpoint == "$wildcard" ||
              $endpoint == "$addr:$ssh_port" || $endpoint == "[$addr]:$ssh_port" ]]; then return 0; fi
    done <<< "$listen_addresses"
    return 1
}

# Require a running daemon and an assigned tailnet IP on the live kernel
# interface. A cached IP alone can survive a stopped or disconnected daemon.
report_tailscale() {
    local summary iface_ips addr
    local -a fields
    tail_ips=()
    if ! command -v tailscale >/dev/null; then
        echo 'Tailscale: not installed.'
        return 0
    fi
    if ! summary=$(tailscale status --json | python3 -c '
import ipaddress, json, sys
try:
    status = json.load(sys.stdin)
    backend = status["BackendState"]
    if not isinstance(backend, str) or not backend.isalpha():
        raise ValueError("invalid backend state")
    node = status.get("Self") or {}
    online = {True: "online", False: "offline"}.get(node.get("Online"), "unknown")
    ips = status.get("TailscaleIPs") or node.get("TailscaleIPs") or []
    print(backend, online, *(ipaddress.ip_address(ip) for ip in ips))
except (ValueError, KeyError, AttributeError, TypeError):
    sys.exit(1)
'); then
        echo 'Tailscale: UNKNOWN (could not read daemon status).' >&2
        return 1
    fi
    read -r -a fields <<< "$summary"
    printf 'Tailscale: %s (self %s).\n' "${fields[0]}" "${fields[1]}"
    [[ ${fields[0]} == Running && ${fields[1]} == online ]] || return 0
    if ! iface_ips=$(ip -o addr show dev tailscale0 up |
        awk '$3 == "inet" || $3 == "inet6" {sub(/\/.*/, "", $4); printf " %s ", $4}'); then
        echo 'Tailscale: could not inspect the tailscale0 interface.' >&2
        return 1
    fi
    for addr in "${fields[@]:2}"; do
        if [[ $iface_ips == *" $addr "* ]]; then tail_ips+=("$addr"); fi
    done
    if (( ${#tail_ips[@]} == 0 )); then
        echo 'Tailscale: no assigned tailnet IP confirmed on an up tailscale0 interface.'
        return 0
    fi
    printf 'Local tailscale0 addresses: %s\n' "${tail_ips[*]}"
}

report_session() {
    local client client_port server port extra route='route unverified'
    if [[ -z ${SSH_CONNECTION:-} ]]; then
        echo 'Current session: no SSH connection information.'
        return
    fi
    read -r client client_port server port extra <<< "$SSH_CONNECTION"
    if [[ -z $port || -n $extra ]]; then
        echo 'Current session: unrecognized SSH_CONNECTION.'
        return
    fi
    if [[ " ${tail_ips[*]} " == *" $server "* ]]; then route='local Tailscale destination'; fi
    printf 'Current SSH session: %s port %s -> %s port %s (%s).\n' "$client" "$client_port" "$server" "$port" "$route"
    if [[ $port != 22 ]]; then echo 'This helper manages TCP/22 only.'; fi
}

reachability_note() {
    echo 'External SSH reachability is unverified. Test a new login from outside the tailnet and one from inside it.'
}

do_status() {
    local rc=0
    read_firewall || rc=$?
    report_firewall
    report_listeners || rc=1
    report_tailscale || rc=1
    report_session
    reachability_note
    return "$rc"
}

check_prior_blocks() {
    local blocks
    blocks=$(ssh_rules "$1-block") || return "$?"
    if [[ -n $blocks ]]; then
        printf 'Error: a prior inbound UFW rule may block %s SSH access:\n%s\n' "$1" "$blocks" >&2
        return 1
    fi
}

do_enable() {
    require_active
    run_ufw allow 22/tcp comment 'SSH public (enable_ssh.sh)'
    require_active
    report_firewall
    if [[ -z $public_families ]]; then
        echo 'Error: UFW did not list the requested unrestricted TCP/22 allow rule.' >&2
        return 1
    fi
    check_prior_blocks public
    report_listeners
    reachability_note
}

verify_tailnet_rule() {
    local required_families=$1 family addr
    shift
    if [[ -z $tailnet_families ]]; then
        echo 'Error: UFW did not list the replacement tailscale0 SSH rule.' >&2
        return 1
    fi
    for family in $required_families; do
        if [[ $tailnet_families != *"$family"* ]]; then
            printf 'Error: missing %s tailscale0 allow rule. Check the UFW rules.\n' "$family" >&2
            return 1
        fi
    done
    for addr in "$@"; do
        family=IPv4
        if [[ $addr == *:* ]]; then family=IPv6; fi
        if [[ $tailnet_families == *"$family"* ]]; then
            check_prior_blocks tailnet
            return
        fi
    done
    echo 'Error: the tailscale0 SSH rule does not cover a usable tailnet address.' >&2
    return 1
}

do_disable() {
    local required_families addr
    local -a ssh_ips
    require_active
    required_families=$public_families
    if ! report_tailscale || (( ${#tail_ips[@]} == 0 )); then
        echo 'Error: verify a working Tailscale connection before removing the public rule.' >&2
        return 1
    fi
    report_session
    echo 'Keep a separate tailnet SSH login open while changing these rules.'
    check_prior_blocks tailnet
    ssh_ips=("${tail_ips[@]}")
    if [[ -n $public_families ]]; then
        report_listeners
        ssh_ips=()
        for addr in "${tail_ips[@]}"; do
            if listens_on "$addr"; then ssh_ips+=("$addr"); fi
        done
        if (( ${#ssh_ips[@]} == 0 )); then
            echo 'Error: no TCP/22 listener confirmed for a local Tailscale address. Keeping the public rule.' >&2
            return 1
        fi
    fi
    run_ufw allow in on tailscale0 to any port 22 proto tcp comment 'SSH via Tailscale'
    run_ufw allow 41641/udp comment 'Tailscale direct connections'

    require_active
    if [[ $public_families != "$required_families" ]]; then
        echo 'Error: the public SSH rule changed during setup. Review UFW and retry.' >&2
        return 1
    fi
    verify_tailnet_rule "$required_families" "${ssh_ips[@]}"
    if [[ -n $public_families ]]; then
        run_ufw delete allow 22/tcp
        require_active
        verify_tailnet_rule "$required_families" "${ssh_ips[@]}"
    else
        echo 'No unrestricted TCP/22 allow rule to remove.'
    fi
    report_firewall
    if [[ -n $public_families || -n $other_allows || ! $incoming_policy =~ ^(deny|reject)$ ]]; then
        echo 'Error: the listed rules or incoming policy could still allow TCP/22 outside tailscale0. Review the UFW report.' >&2
        return 1
    fi
    echo 'UFW lists the tailscale0 SSH allow rule and a restrictive incoming default.'
    reachability_note
}

check_tailscale_access() {
    local destination=${1:-} families addr family
    local -a ip6_filter=(ip6tables)
    if (( EUID != 0 )); then ip6_filter=(sudo ip6tables); fi
    require_active
    if [[ ! $incoming_policy =~ ^(deny|reject)$ || -n $public_families || -n $other_allows ]]; then
        printf 'Error: UFW must deny or reject unmatched incoming traffic and restrict TCP/%s to tailscale0.\n%s\n' \
            "$ssh_port" "$firewall_report" >&2
        return 1
    fi
    report_tailscale
    if (( ${#tail_ips[@]} == 0 )); then echo 'Error: no working tailscale0 address.' >&2; return 1; fi
    if [[ $ssh_port == 22 ]]; then
        # The native Tailscale SSH server intercepts tailnet TCP/22 before sshd.
        # Consume preferences locally and print only the SSH setting.
        tailscale debug prefs | python3 -c '
import json, sys
enabled = json.load(sys.stdin).get("RunSSH")
if enabled is True:
    sys.exit("Error: Tailscale SSH handles tailnet TCP/22. This hardener needs a system OpenSSH login.")
if enabled is not False:
    sys.exit("Error: could not verify which SSH server handles tailnet TCP/22.")
'
    fi
    families=$(ssh_rules tailnet-access)
    # UFW may show no v6 user rules even when it correctly drops incoming v6.
    # Check the live filter. A v4-only tailnet setup needs no new v6 allow rule.
    if [[ -r /proc/net/if_inet6 ]] && read -r _ < /proc/net/if_inet6; then
        if ! "${ip6_filter[@]}" -S INPUT | awk '
            $0 == "-P INPUT DROP" { drop = 1 }
            $0 == "-A INPUT -j ufw6-before-input" { ufw = 1 }
            END { exit !(drop && ufw) }
        '; then
            echo 'Error: IPv6 is active. Cannot verify a restrictive live IPv6 UFW input policy.' >&2
            return 1
        fi
    fi
    check_prior_blocks tailnet
    report_listeners
    for addr in "${tail_ips[@]}"; do
        family=IPv4
        if [[ $addr == *:* ]]; then family=IPv6; fi
        if [[ $families == *"$family"* && ( -z $destination || $addr == "$destination" ) ]] && listens_on "$addr"; then
            printf 'Verified UFW SSH restrictions and a listener on Tailscale address %s port %s.\n' "$addr" "$ssh_port"
            return
        fi
    done
    echo "Error: no matching UFW allow rule and SSH listener for ${destination:-a local Tailscale address}." >&2
    return 1
}

if [[ ${1:-} == --check-tailscale ]]; then
    if (( $# < 2 || $# > 3 )) || [[ ! $2 =~ ^[1-9][0-9]{0,4}$ ]] || (( 10#$2 > 65535 )); then
        usage >&2; exit 2
    fi
    ssh_port=$2
    check_tailscale_access "${3:-}"
    exit
fi
if (( $# > 1 )); then usage >&2; exit 2; fi
if (( $# == 0 )); then set -- --enable; fi
case $1 in
    --enable)     do_enable ;;
    --disable)    do_disable ;;
    --status)     do_status ;;
    -h|--help)    usage ;;
    *)            printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
esac
