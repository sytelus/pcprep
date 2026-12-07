#!/usr/bin/env bash
#
# vps_sec_check.sh - read-only security report for an Ubuntu VPS
#
# WHAT IT DOES
#   Part A, "Signs of compromise": looks for evidence that someone other than
#   you got in. It checks successful and failed logins, accounts and sudo
#   rights, SSH keys, sudo/su activity, persistence (cron, systemd, ld.so
#   preload, PAM, shell init files), suspicious processes and connections,
#   unexpected files, package-file integrity and the auditd trail.
#
#   Part B, "Vulnerabilities & hardening": things that need fixing. It first
#   checks that you can still get in after a reboot: when public SSH is closed,
#   Tailscale must be installed, start at boot, stay logged in and be allowed
#   through the firewall, or the report raises a CRITICAL lockout risk. Then it
#   checks pending security updates, reboots/restarts, automatic updates, OS support
#   status, the effective sshd config, firewall/Tailscale/fail2ban, kernel
#   sysctls, ~/.ssh folders and key files, file permissions and privilege hygiene (passwordless sudo,
#   shared keys).
#
#   It prints one progress line per check while it runs, then a full report,
#   then a summary at the very end with every CRITICAL, ERROR and WARNING
#   item, so nothing important scrolls away.
#
# READ-ONLY
#   The report makes no changes (only --trust-units does). It doesn't run `apt update`, restart services
#   or edit files. The only thing it writes is a private temporary directory,
#   which it deletes when it exits. Reading the logs, /etc/shadow and other
#   processes needs root, so when run as a regular user it re-runs itself
#   under sudo (you'll see a message first).
#
# USAGE
#   ubuntu/vps_sec_check.sh [options]
#
#   --since WHEN      Start of the window to examine. Anything `date -d`
#                     understands: "2026-11-24", "7 days ago". Default: 30 days ago.
#   --trust CIDR      A network your own logins come from, e.g. 203.0.113.0/24 or
#                     2001:db8:1:2::/64. Repeatable. Logins from other networks are
#                     flagged for you to confirm. Trusted networks are also read from
#                     ~/.config/vps_sec_check/trusted_networks (one CIDR per line,
#                     # comments allowed) and VPS_SEC_TRUSTED_NETS (space separated).
#                     Tailscale ranges, loopback and the network of the SSH session
#                     running this script are always trusted. The summary suggests
#                     the line to add when it sees logins from unknown networks.
#   --only IDS        Run only these checks (comma separated; see --list).
#   --trust-units     Instead of a report: record that every service file now on this
#                     server is yours, in /etc/pcprep/known-units. The report warns
#                     about service files that no package installed, and then only
#                     about ones added or changed since. Review them first. Those
#                     of vpsman and pcprep are recognized without this.
#   --quick           Skip the slow full package-integrity scan (dpkg --verify).
#   --verbose, -v     Show every detail line instead of the first few per check.
#   --no-color        Plain output (also NO_COLOR=1). PCPREP_COLOR=1 forces color.
#   --list            List the check IDs and exit.
#   --help, -h        Show this help and exit.
#
# EXIT CODES
#   0  nothing to report       1  warnings only
#   2  at least one CRITICAL   3  some checks could not run (results incomplete)
#   64 bad command-line usage
#
# REQUIREMENTS
#   Ubuntu 24.04/26.04 with bash 5, python3 and coreutils. Optional tools are
#   used when present, and the report says when one is missing: journalctl,
#   ufw, fail2ban-client, auditd (aureport), needrestart, tailscale, pro,
#   ubuntu-distro-info, column.
#
# SEE ALSO
#   docs/VPS.md - what hardening does, and how to get back in.
#   ubuntu/verify_security_updates.py - deeper test of automatic updates.
#
# TEST HOOKS (used by test_vps_sec_check.py; not needed normally)
#   VPS_SEC_ALLOW_NONROOT=1  run without root (checks will report errors)
#   VPS_SEC_AUTHLOG_DIR      directory holding auth.log* and dpkg.log* (default /var/log)
#   VPS_SEC_SSHD_DIR         sshd config directory for change dates (default /etc/ssh)
#   VPS_SEC_UNIT_DIR         directory of local service files (default /etc/systemd/system)
#   VPS_SEC_KNOWN_UNITS      record of trusted service files (default /etc/pcprep/known-units)

set -uo pipefail

# Show UTF-8 symbols only on a UTF-8 terminal; parse command output in the C locale.
if [[ -n ${VPS_SEC_UTF8:-} ]]; then UTF8=$VPS_SEC_UTF8
elif [[ $(locale charmap 2>/dev/null) == UTF-8 ]]; then UTF8=1; else UTF8=0; fi
export LC_ALL=C

SCRIPT_PATH=$(readlink -f -- "${BASH_SOURCE[0]}")
SCRIPT_NAME=${0##*/}
AUTHLOG_DIR=${VPS_SEC_AUTHLOG_DIR:-/var/log}
SSHD_DIR=${VPS_SEC_SSHD_DIR:-/etc/ssh}
SINCE_INPUT='30 days ago'
TRUST_NETS=()
ONLY=''
QUICK=0
TRUST_UNITS=0
KNOWN_UNITS=${VPS_SEC_KNOWN_UNITS:-/etc/pcprep/known-units}
VERBOSE=0
COLOR_MODE=auto
DETAIL_LINES=12
SESSION_IP=${VPS_SEC_SESSION_IP:-$(awk '{print $1}' <<< "${SSH_CONNECTION:-}")}
# Trusted networks live in the invoking user's home, also when started with sudo.
INVOKER_HOME=$HOME
[[ $EUID == 0 && -n ${SUDO_USER:-} ]] && INVOKER_HOME=$(getent passwd "$SUDO_USER" | cut -d: -f6)
TRUST_FILE=${VPS_SEC_TRUST_FILE:-${INVOKER_HOME:-/root}/.config/vps_sec_check/trusted_networks}
SUSPICIOUS_PORTS='1080 3333 4444 5555 6666 6667 6697 7777 9999 14433 14444 45560 45700'
MINER_RE='xmrig|kdevtmpfsi|kinsing|minerd|cpuminer|xmr-stak|nbminer|lolminer|ethminer|phoenixminer|stratum\+tcp'

# id|category|title|function. Category A = compromise, B = hardening.
CHECKS=(
    "logcov|A|Log sources & coverage|check_logcov"
    "logins|A|Successful logins|check_logins"
    "failures|A|Failed logins & brute force|check_failures"
    "accounts|A|Accounts & privilege changes|check_accounts"
    "keys|A|SSH authorized keys|check_keys"
    "privuse|A|sudo/su activity & account edits|check_privuse"
    "persistence|A|Persistence (cron, systemd, PAM, preload)|check_persistence"
    "procs|A|Running processes|check_procs"
    "network|A|Listeners & network connections|check_network"
    "files|A|Suspicious files & SUID binaries|check_files"
    "integrity|A|Package file integrity|check_integrity"
    "audit|A|auditd change trail|check_audit"
    "access|B|Remote access after reboot|check_access"
    "updates|B|Pending security updates|check_updates"
    "reboot|B|Reboot & service restarts|check_reboot"
    "autoupd|B|Automatic updates|check_autoupd"
    "support|B|OS support & Ubuntu Pro status|check_support"
    "sshcfg|B|SSH server configuration|check_sshcfg"
    "firewall|B|Firewall & fail2ban|check_firewall"
    "kernel|B|Kernel & sysctl hardening|check_kernel"
    "sshfiles|B|SSH folders & key files|check_sshfiles"
    "perms|B|Sensitive file permissions|check_perms"
    "privileges|B|Privilege & key hygiene|check_privileges"
)

usage() { sed -n '3,/^# TEST HOOKS/p' "$SCRIPT_PATH" | sed '$d; s/^# \{0,1\}//'; }

die_usage() { printf '%s: %s\nRun %s --help for usage.\n' "$SCRIPT_NAME" "$1" "$SCRIPT_NAME" >&2; exit 64; }

parse_args() {
    while (($#)); do
        case $1 in
            --since) (($# >= 2)) || die_usage "--since needs a value"; SINCE_INPUT=$2; shift ;;
            --since=*) SINCE_INPUT=${1#*=} ;;
            --trust) (($# >= 2)) || die_usage "--trust needs a CIDR"; TRUST_NETS+=("$2"); shift ;;
            --trust=*) TRUST_NETS+=("${1#*=}") ;;
            --only) (($# >= 2)) || die_usage "--only needs check IDs"; ONLY=$2; shift ;;
            --only=*) ONLY=${1#*=} ;;
            --quick) QUICK=1 ;;
            --trust-units) TRUST_UNITS=1 ;;
            -v|--verbose) VERBOSE=1 ;;
            --no-color) COLOR_MODE=never ;;
            --list) for c in "${CHECKS[@]}"; do IFS='|' read -r id cat title _ <<< "$c"; printf '%-12s %s  %s\n' "$id" "$cat" "$title"; done; exit 0 ;;
            -h|--help) usage; exit 0 ;;
            *) die_usage "unknown option: $1" ;;
        esac
        shift
    done
    if [[ -n ${VPS_SEC_TRUSTED_NETS:-} ]]; then read -ra extra <<< "$VPS_SEC_TRUSTED_NETS"; TRUST_NETS+=("${extra[@]}"); fi
    if [[ -f $TRUST_FILE ]]; then
        [[ -r $TRUST_FILE ]] || die_usage "cannot read $TRUST_FILE"
        read -ra extra <<< "$(sed 's/#.*//' "$TRUST_FILE" | tr '\n' ' ')"
        TRUST_NETS+=("${extra[@]}")
    fi
    SINCE_EPOCH=$(date -d "$SINCE_INPUT" +%s 2>/dev/null) || die_usage "--since: cannot parse date '$SINCE_INPUT'"
    (( SINCE_EPOCH <= $(date +%s) )) || die_usage "--since is in the future"
    SINCE=$(date -d "@$SINCE_EPOCH" '+%Y-%m-%d %H:%M:%S')
    SINCE_ISO=${SINCE/ /T}
    if ((${#TRUST_NETS[@]})); then
        python3 -I -c 'import ipaddress,sys
for n in sys.argv[1:]: ipaddress.ip_network(n, strict=False)' "${TRUST_NETS[@]}" 2>/dev/null \
            || die_usage "trusted networks '${TRUST_NETS[*]}' (from --trust, VPS_SEC_TRUSTED_NETS or $TRUST_FILE) include an invalid one; use CIDR such as 203.0.113.0/24"
    fi
    if [[ -n $ONLY ]]; then
        local id ids=" "
        for c in "${CHECKS[@]}"; do ids+="${c%%|*} "; done
        for id in ${ONLY//,/ }; do [[ $ids == *" $id "* ]] || die_usage "--only: unknown check '$id' (see --list)"; done
    fi
}

# Re-run under sudo when not root, keeping the caller's SSH address and color choice.
ensure_root() {
    (( EUID == 0 )) && return 0
    [[ ${VPS_SEC_ALLOW_NONROOT:-0} == 1 ]] && return 0
    echo "This read-only report needs root to read logs and /etc/shadow; re-running with sudo..."
    local color=0
    [[ $COLOR_MODE == auto && -t 1 && -z ${NO_COLOR:-} ]] && color=1
    exec sudo -- env "VPS_SEC_SESSION_IP=$SESSION_IP" "PCPREP_COLOR=${PCPREP_COLOR:-$color}" "VPS_SEC_TRUST_FILE=$TRUST_FILE" "VPS_SEC_UTF8=$UTF8" \
        ${NO_COLOR:+"NO_COLOR=$NO_COLOR"} "VPS_SEC_TRUSTED_NETS=${VPS_SEC_TRUSTED_NETS:-}" \
        bash "$SCRIPT_PATH" "$@"
}

setup_style() {
    local color=0
    if [[ $COLOR_MODE != never && -z ${NO_COLOR:-} ]]; then
        [[ -t 1 || ${PCPREP_COLOR:-} == 1 ]] && color=1
    fi
    if ((color)); then
        C_RED=$'\e[1;31m' C_YEL=$'\e[1;33m' C_GRN=$'\e[1;32m' C_MAG=$'\e[1;35m'
        C_CYN=$'\e[36m' C_BLD=$'\e[1m' C_DIM=$'\e[2m' C_RST=$'\e[0m' C_RVS=$'\e[1;37;41m'
    else
        C_RED='' C_YEL='' C_GRN='' C_MAG='' C_CYN='' C_BLD='' C_DIM='' C_RST='' C_RVS=''
    fi
    if ((UTF8)); then
        I_OK='✔' I_WARN='⚠' I_CRIT='✖' I_ERR='‼' I_INFO='ℹ' RULE_CH='━' BAR='▌' DOT='·' ELL='…'
    else
        I_OK='+' I_WARN='!' I_CRIT='X' I_ERR='E' I_INFO='i' RULE_CH='=' BAR='|' DOT='-' ELL='...'
    fi
    printf -v RULE '%*s' 78 ''
    RULE=${RULE// /$RULE_CH}
}

# --------------------------------------------------------------------------
# Findings. Each check appends "SEV<TAB>ID<TAB>message" to $WORK/findings and
# free-form lines to $WORK/detail.<id>. Checks run in subshells, so files
# (not variables) carry results back.
# --------------------------------------------------------------------------
add_finding() {
    local msg=$2
    msg=${msg//$'\t'/ }
    msg=${msg//$'\n'/ / }
    printf '%s\t%s\t%s\n' "$1" "$CUR_ID" "$msg" >> "$WORK/findings"
}
crit()  { add_finding CRIT "$*"; }
error() { add_finding ERROR "$*"; }
warn()  { add_finding WARN "$*"; }
ok()    { add_finding OK "$*"; }
info()  { add_finding INFO "$*"; }
detail() { printf '%s\n' "$@" >> "$WORK/detail.$CUR_ID"; }

# table TITLE < TSV-with-header-row : append an aligned table to this check's details.
table() {
    local rows
    rows=$(cat)
    [[ -z $rows ]] && return 0
    {
        printf '%s\n' "$1"
        if command -v column >/dev/null; then column -t -s $'\t' <<< "$rows"; else tr '\t' ' ' <<< "$rows"; fi | sed 's/^/  /'
    } >> "$WORK/detail.$CUR_ID"
}

have() { command -v "$1" >/dev/null 2>&1; }

# try DESCRIPTION CMD... : run CMD, pass its stdout through, and record an
# ERROR finding (with the first stderr line) if it exits non-zero.
try() {
    local desc=$1 errf rc=0
    shift
    errf=$(mktemp -p "$WORK")
    "$@" 2>"$errf" || rc=$?
    if ((rc)); then error "$desc failed (exit $rc): $(head -c 240 "$errf" | tr '\n' ' ')"; fi
    rm -f "$errf"
    return "$rc"
}

fmt_epoch() { date -d "@$1" '+%Y-%m-%d %H:%M'; }
in_window() { (( $1 >= SINCE_EPOCH )); }
login_users() { awk -F: '$7 != "" && $7 !~ /(nologin|false|sync|shutdown|halt)$/ {print $1}' /etc/passwd; }
plural() { (( $1 == 1 )) && printf '%s %s' "$1" "$2" || printf '%s %ss' "$1" "$2"; }

# The auth event stream ("YYYY-MM-DDTHH:MM:SS ident: message"), built on first use.
need_stream() {
    [[ -f $WORK/auth.stream ]] || build_auth_stream
    [[ -s $WORK/auth.sources ]] && return 0
    error "no authentication log (journal or auth.log) could be read, so this check cannot run"
    return 1
}

# Effective sshd setting(s) for KEYWORD, optionally for a connection context.
sshd_value() {
    local key=$1 ctx=${2:-}
    if [[ -n $ctx ]]; then sshd -T -C "$ctx" 2>/dev/null; else sshd -T 2>/dev/null; fi | awk -v k="$key" '$1==k {$1=""; sub(/^ /,""); print}'
}

# --- package ownership -----------------------------------------------------
# All files installed by dpkg (plus diversion targets), with /bin,/lib... mapped
# to /usr so merged-/usr paths compare equal.
ensure_pkgfiles() {
    [[ -s $WORK/pkgfiles ]] && return 0
    { cat /var/lib/dpkg/info/*.list; awk 'NR % 3 == 2' /var/lib/dpkg/diversions 2>/dev/null; } \
        | sed -E 's#^/(bin|sbin|lib|lib32|lib64|libx32)(/|$)#/usr/\1\2#' | sort -u > "$WORK/pkgfiles.tmp" \
        && mv "$WORK/pkgfiles.tmp" "$WORK/pkgfiles" && [[ -s $WORK/pkgfiles ]] && return 0
    error "could not build the list of package-owned files from /var/lib/dpkg/info"
    return 1
}

# Paths on stdin -> those not installed by any package.
unowned() {
    ensure_pkgfiles || return 1
    awk 'NR == FNR { own[$0] = 1; next }
         { k = $0; if (k ~ /^\/(bin|sbin|lib|lib32|lib64|libx32)(\/|$)/) k = "/usr" k
           if (!(k in own)) print }' "$WORK/pkgfiles" -
}

# --- IP classification ---------------------------------------------------------
read -r -d '' PY_CLASSIFY <<'PY'
import ipaddress, sys
session, trusted = sys.argv[1], sys.argv[2:]
nets = [(ipaddress.ip_network(n), label) for n, label in (
    ("127.0.0.0/8", "loopback"), ("::1/128", "loopback"),
    ("100.64.0.0/10", "tailnet"), ("fd7a:115c:a1e0::/48", "tailnet"))]
if session:
    ip = ipaddress.ip_address(session.split("%")[0])
    nets.append((ipaddress.ip_network(f"{ip}/{64 if ip.version == 6 else 32}", strict=False),
                 "network of this session"))
nets += [(ipaddress.ip_network(n, strict=False), "trusted " + n) for n in trusted]
for line in sys.stdin:
    text = line.strip()
    if not text:
        continue
    try:
        ip = ipaddress.ip_address(text.split("%")[0])
    except ValueError:
        print(f"{text}\tunparseable")
        continue
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    print(text + "\t" + next((l for n, l in nets if n.version == ip.version and ip in n), "UNKNOWN"))
PY

# IPs on stdin -> "ip<TAB>label" where label is UNKNOWN for unrecognized networks.
classify_ips() {
    python3 -I -c "$PY_CLASSIFY" "$SESSION_IP" "${TRUST_NETS[@]}"
}

# --- SSH keys ----------------------------------------------------------------
# $WORK/keys.tsv rows: F user file mtime mode owner   (one per key file)
#                      K user file fingerprint type comment
ensure_keys() {
    [[ -f $WORK/keys.tsv ]] && return 0
    local u uid home shell akf f mt
    : > "$WORK/keys.tmp"
    while IFS=: read -r u _ uid _ _ home shell; do
        [[ $uid == 0 || $uid -ge 1000 ]] || continue
        [[ $u == nobody || ! -d $home ]] && continue
        akf=$(sshd_value authorizedkeysfile "user=$u,host=localhost,addr=127.0.0.1")
        [[ -z $akf ]] && { error "sshd -T could not report AuthorizedKeysFile for $u"; continue; }
        for f in $akf; do
            [[ $f == none ]] && continue
            f=${f//%h/$home}; f=${f//%u/$u}; f=${f//%%/%}
            [[ $f == /* ]] || f=$home/$f
            [[ -f $f ]] || continue
            mt=$(stat -c %Y -- "$f")
            printf 'F\t%s\t%s\t%s\t%s\t%s\n' "$u" "$f" "$mt" "$(stat -c %a -- "$f")" "$(stat -c %U -- "$f")" >> "$WORK/keys.tmp"
            [[ -s $f ]] || continue
            ssh-keygen -lf "$f" 2>/dev/null | while read -r _ fp rest; do
                printf 'K\t%s\t%s\t%s\t%s\t%s\n' "$u" "$f" "$fp" "$(sed -E 's/.*\(([^)]*)\)$/\1/' <<< "$rest")" \
                    "$(sed -E 's/ *\([^)]*\)$//' <<< "$rest")" >> "$WORK/keys.tmp"
            done
        done
    done < /etc/passwd
    mv "$WORK/keys.tmp" "$WORK/keys.tsv"
}

# --- failed-login events ---------------------------------------------------------
# $WORK/fails.tsv rows: timestamp user ip valid(1/0), de-duplicated per second.
ensure_fails() {
    [[ -f $WORK/fails.tsv ]] && return 0
    need_stream || return 1
    awk '$2 ~ /^sshd(-session|-auth)?:$/ {
            m = $0; sub(/^[^ ]+ [^ ]+ /, "", m)
            user = ""; ip = ""; valid = 1
            n = split(m, w, " ")
            if (m ~ /^Failed /)                    { for (i = 1; i <= n; i++) { if (w[i] == "for") { if (w[i+1] == "invalid") { valid = 0; user = w[i+3] } else user = w[i+1] } if (w[i] == "from") ip = w[i+1] } }
            else if (m ~ /^Invalid user /)          { user = w[3]; valid = 0; for (i = 1; i <= n; i++) if (w[i] == "from") ip = w[i+1] }
            else if (m ~ /^(Connection closed by|Disconnected from) (authenticating|invalid) user /) {
                for (i = 1; i <= n; i++) if (w[i] == "user") { user = w[i+1]; ip = w[i+2]; break }
                if (m ~ / invalid user /) valid = 0 }
            else next
            if (ip == "" || ip == "port") next
            print $1 "\t" user "\t" ip "\t" valid
         }' "$WORK/auth.stream" | sort -u > "$WORK/fails.tsv"
}

# =============================================================================
# PART A - SIGNS OF COMPROMISE
# =============================================================================

# Normalize journal/auth.log lines to "YYYY-MM-DDTHH:MM:SS ident: message"
# for the listed identifiers, inside the window.
normalize_auth() {
    awk -v since="$SINCE_ISO" -v idents="$1" -v badf="${2:-}" '
        BEGIN { n = split(idents, a, " "); for (i = 1; i <= n; i++) ok[a[i]] = 1 }
        $1 !~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]/ { bad++; next }
        {
            ts = substr($1, 1, 19)
            if (ts < since) next
            id = $3; sub(/:$/, "", id); sub(/\[[0-9]+\]$/, "", id)
            if (!(id in ok)) next
            m = $0; sub(/^[^ ]+ [^ ]+ [^ ]+ ?/, "", m)
            print ts " " id ": " m
        }
        END { if (badf != "") print bad + 0 > badf }'
}

AUTH_IDENTS="sshd sshd-session sshd-auth sudo su useradd usermod userdel groupadd groupdel groupmod passwd chpasswd chage gpasswd login systemd-logind"

# Merge journal and auth.log* events in the window into $WORK/auth.stream (de-duplicated).
# Side files: auth.sources (one source per line), auth.jfirst / auth.afirst (oldest
# entry of each log) and auth.bad (auth.log lines with unparseable timestamps).
build_auth_stream() {
    local first f t files=() targs=()
    : > "$WORK/auth.part"; : > "$WORK/auth.sources"
    if have journalctl; then
        journalctl -q --no-pager -o short-iso --lines=+1 2>/dev/null | head -n1 | cut -c1-19 > "$WORK/auth.jfirst"
        for t in $AUTH_IDENTS; do targs+=(-t "$t"); done
        if try "reading the systemd journal" journalctl -q --no-pager -o short-iso --since "$SINCE" "${targs[@]}" \
                | normalize_auth "$AUTH_IDENTS" >> "$WORK/auth.part"; then
            echo "systemd journal" >> "$WORK/auth.sources"
        fi
    fi
    shopt -s nullglob; files=("$AUTHLOG_DIR"/auth.log*); shopt -u nullglob
    if ((${#files[@]})); then
        local afirst=''
        for f in "${files[@]}"; do
            first=$(zcat -f -- "$f" 2>/dev/null | head -n1 | cut -c1-19)
            [[ $first =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T ]] && [[ -z $afirst || $first < $afirst ]] && afirst=$first
        done
        echo "$afirst" > "$WORK/auth.afirst"
        if try "reading $AUTHLOG_DIR/auth.log*" zcat -f -- "${files[@]}" \
                | normalize_auth "$AUTH_IDENTS" "$WORK/auth.bad" >> "$WORK/auth.part"; then
            echo "auth.log (${#files[@]} files)" >> "$WORK/auth.sources"
        fi
    fi
    sort -u "$WORK/auth.part" > "$WORK/auth.stream"
    rm -f "$WORK/auth.part"
}

check_logcov() {
    build_auth_stream
    local jfirst afirst
    jfirst=$(cat "$WORK/auth.jfirst" 2>/dev/null); afirst=$(cat "$WORK/auth.afirst" 2>/dev/null)
    if have journalctl; then
        if [[ -d /var/log/journal ]]; then ok "journal is persistent; oldest entry ${jfirst/T/ }"
        else warn "journal is not persistent (/var/log/journal missing): login history is lost at every reboot"; fi
    else
        warn "journalctl not found; relying on $AUTHLOG_DIR/auth.log only"
    fi
    if [[ -f $WORK/auth.afirst ]]; then
        local bad; bad=$(cat "$WORK/auth.bad" 2>/dev/null || echo 0)
        ((bad)) && info "$bad auth.log lines have non-ISO timestamps and were skipped"
        [[ -s $AUTHLOG_DIR/auth.log ]] || warn "$AUTHLOG_DIR/auth.log is empty or missing although rsyslog normally writes to it constantly — logs may have been cleared"
    else
        info "no $AUTHLOG_DIR/auth.log files (rsyslog not installed?)"
    fi
    local cov=$jfirst
    [[ -n $afirst && ( -z $cov || $afirst < $cov ) ]] && cov=$afirst
    if [[ ! -s $WORK/auth.sources ]]; then
        crit "no authentication logs could be read — logins cannot be checked at all"
    elif [[ -z $cov ]]; then
        warn "could not tell how far back the logs reach"
    elif [[ $cov > $SINCE_ISO ]]; then
        warn "logs only reach back to ${cov/T/ }; the window starts ${SINCE}, so earlier activity cannot be checked"
    else
        ok "logs cover the whole window (oldest entry ${cov/T/ })"
    fi
    ok "collected $(wc -l < "$WORK/auth.stream") authentication events since $SINCE from: $(paste -sd, "$WORK/auth.sources" | sed 's/,/, /g')"
    if have timedatectl; then
        [[ $(timedatectl show -p NTPSynchronized --value 2>/dev/null) == yes ]] \
            && ok "system clock is NTP-synchronized" \
            || warn "system clock is not NTP-synchronized; log timestamps may be wrong"
    fi
}

check_logins() {
    need_stream || return 0
    ensure_keys; ensure_fails
    local logins=$WORK/logins.tsv
    awk '$2 ~ /^sshd(-session)?:$/ && $3 == "Accepted" && $5 == "for" {
            fp = ""; for (i = 9; i <= NF; i++) if ($i ~ /^SHA256:/) fp = $i
            print $1 "\t" $4 "\t" $6 "\t" $8 "\t" fp }' "$WORK/auth.stream" > "$logins"
    local console
    console=$(grep -E ' login: (ROOT LOGIN|LOGIN ON|pam_unix\(login:session\): session opened)' "$WORK/auth.stream")
    if [[ -n $console ]]; then
        while IFS= read -r line; do warn "console login: ${line/T/ } — expected only if you used the provider's console"; done <<< "$console"
    fi
    if [[ ! -s $logins ]]; then ok "no successful SSH logins since $SINCE"; return 0; fi

    cut -f4 "$logins" | sort -u | classify_ips > "$WORK/ipclass.tsv" \
        || { error "could not classify login source addresses (python3 failed)"; return 0; }
    local allow; allow=" $(sshd_value allowusers | tr '\n' ' ') "
    # One row per user/method/source/key: user method ip label count first last key fails allowed
    awk -F'\t' -v allow="$allow" '
        FILENAME == ARGV[1] { label[$1] = $2; next }
        FILENAME == ARGV[2] { if ($1 == "K") keyname[$4] = keyname[$4] (keyname[$4] ? "," : "") $2 ":" $6; next }
        FILENAME == ARGV[3] { fails[$3]++; next }
        {
            k = $3 "\t" $2 "\t" $4 "\t" $5
            n[k]++; if (!(k in first)) first[k] = $1; last[k] = $1
        }
        END {
            for (k in n) {
                split(k, f, "\t"); fp = f[4]
                key = fp == "" ? "-" : (fp in keyname ? keyname[fp] : "NOT-IN-AUTHORIZED_KEYS")
                print f[1] "\t" f[2] "\t" f[3] "\t" label[f[3]] "\t" n[k] "\t" first[k] "\t" last[k] "\t" key "\t" (fails[f[3]] + 0) "\t" (index(allow, " " f[1] " ") || allow ~ /^ *$/ ? 1 : 0)
            }
        }' "$WORK/ipclass.tsv" "$WORK/keys.tsv" "$WORK/fails.tsv" "$logins" | sort -t$'\t' -k6 > "$WORK/logins.agg"

    # AllowUsers violations only count for logins after the SSH config last changed.
    local cfg_mtime
    cfg_mtime=$(stat -c %Y "$SSHD_DIR"/sshd_config "$SSHD_DIR"/sshd_config.d/* 2>/dev/null | sort -n | tail -n1)
    local pw_now; pw_now=$(sshd_value passwordauthentication)
    local user method ip label count firstts lastts key fails allowed total=0 issues=0
    while IFS=$'\t' read -r user method ip label count firstts lastts key fails allowed; do
        total=$((total + count))
        local when="${count}x, ${firstts/T/ } .. ${lastts/T/ }"
        if [[ $user == root ]]; then crit "root logged in over SSH from $ip ($when)"; issues=1; fi
        if [[ $method == password || $method == keyboard-interactive* ]]; then
            if [[ $label == UNKNOWN ]]; then crit "$method login as $user from unrecognized $ip ($when)"; issues=1
            elif [[ $pw_now == no ]]; then info "$method login as $user from $ip ($label; $when); password login has since been turned off"
            else warn "$method login as $user from $ip ($label; $when) — turn off password login"; issues=1; fi
        fi
        if [[ $label == UNKNOWN ]] && ((fails >= 5)); then
            crit "$user logged in from $ip after $fails failed attempts from the same address — possible brute-force success ($when)"; issues=1
        fi
        if [[ $key == NOT-IN-AUTHORIZED_KEYS ]]; then warn "$user logged in from $ip with a key that is no longer in any authorized_keys file ($when)"; issues=1; fi
        if [[ $allowed == 0 ]] && (( $(date -d "${lastts/T/ }" +%s) > ${cfg_mtime:-0} )); then
            warn "$user logged in at ${lastts/T/ } although the SSH config (unchanged since $(fmt_epoch "${cfg_mtime:-0}")) does not allow that account"; issues=1
        fi
    done < "$WORK/logins.agg"
    # Logins from networks that are not trusted: one line per source address.
    local unknown
    unknown=$(awk -F'\t' '$4 == "UNKNOWN" && $9 < 5 {
            k = $3; c[k] += $5; u[k SUBSEP $1] += $5
            if (!((k SUBSEP $1) in seen)) { seen[k SUBSEP $1] = 1; us[k] = us[k] " " $1 }
            if (!(k in f) || $6 < f[k]) f[k] = $6; if ($7 > l[k]) l[k] = $7 }
        END { for (k in c) { s = ""; n = split(us[k], a, " ")
                for (i = 1; i <= n; i++) s = s (s ? ", " : "") a[i] " x" u[k SUBSEP a[i]]
                print k "\t" c[k] "\t" s "\t" f[k] "\t" l[k] } }' "$WORK/logins.agg" | sort -t$'\t' -k4)
    if [[ -n $unknown ]]; then
        local c users f l
        while IFS=$'\t' read -r ip c users f l; do
            warn "$c login(s) from unrecognized address $ip ($users; ${f/T/ } .. ${l/T/ }) — confirm they were yours"
        done <<< "$unknown"
        cut -f1 <<< "$unknown" | python3 -I -c 'import ipaddress, sys
for line in sys.stdin:
    ip = ipaddress.ip_address(line.strip().split("%")[0])
    print(ipaddress.ip_network(f"{ip}/{64 if ip.version == 6 else 32}", strict=False))' | sort -u > "$WORK/trust.suggest"
        issues=1
    fi
    local srcs; srcs=$(cut -f3 "$WORK/logins.agg" | sort -u | wc -l)
    ((issues)) || ok "all $total SSH logins (from $srcs addresses) came from recognized networks with known keys"
    { printf 'USER\tMETHOD\tSOURCE\tNETWORK\tCOUNT\tFIRST\tLAST\tKEY(user:comment)\n'
      awk -F'\t' '{ sub("T", " ", $6); sub("T", " ", $7); print $1 "\t" $2 "\t" $3 "\t" $4 "\t" $5 "\t" substr($6,1,16) "\t" substr($7,1,16) "\t" $8 }' OFS='\t' "$WORK/logins.agg"
    } | table "Successful SSH logins since $SINCE:"
}

check_failures() {
    ensure_fails || return 0
    local total ips invalid valid day
    total=$(wc -l < "$WORK/fails.tsv")
    if ((total == 0)); then ok "no failed SSH login attempts since $SINCE"; return 0; fi
    ips=$(cut -f3 "$WORK/fails.tsv" | sort -u | wc -l)
    invalid=$(awk -F'\t' '$4 == 0' "$WORK/fails.tsv" | wc -l)
    day=$(awk -F'\t' -v d="$(date -d '24 hours ago' +%Y-%m-%dT%H:%M:%S)" '$1 >= d' "$WORK/fails.tsv" | wc -l)
    info "$total failed/refused SSH attempts from $ips addresses since $SINCE ($day in the last 24 h); $invalid used non-existent usernames"
    valid=$(awk -F'\t' '$4 == 1 { print $2 }' "$WORK/fails.tsv" | sort | uniq -c | sort -rn | awk '{ printf "%s%s(%d)", (NR > 1 ? ", " : ""), $2, $1 }')
    [[ -n $valid ]] && info "attempts against real accounts: $valid (key-only login makes password guessing useless)"
    { printf 'ATTEMPTS\tSOURCE\tLAST SEEN\n'
      awk -F'\t' '{ n[$3]++; l[$3] = $1 } END { for (i in n) print n[i] "\t" i "\t" l[i] }' "$WORK/fails.tsv" | sort -rn | head -n 10 | sed 's/T/ /'
    } | table "Top sources of failed attempts:"
    { printf 'ATTEMPTS\tUSERNAME\n'; cut -f2 "$WORK/fails.tsv" | sort | uniq -c | sort -rn | head -n 10 | awk '{ print $1 "\t" $2 }'; } \
        | table "Most-tried usernames:"
}

check_accounts() {
    local u line list
    while IFS=: read -r u _; do crit "account '$u' has UID 0 (root-equivalent)"; done < <(awk -F: '$3 == 0 && $1 != "root"' /etc/passwd)
    if [[ ! -r /etc/shadow ]]; then error "cannot read /etc/shadow (not root?)"; else
        while IFS=: read -r u _; do crit "account '$u' has an EMPTY password"; done < <(awk -F: '$2 == ""' /etc/shadow)
    fi
    if need_stream; then
        list=$(grep -E ' useradd: new user: ' "$WORK/auth.stream" \
               | sed -E 's/^([0-9-]+)T.*name=([^,]+),.*/\2 (\1)/' | paste -sd, - | sed 's/,/, /g')
        [[ -n $list ]] && warn "account(s) created since $SINCE: $list — confirm they are all yours"
        list=$( { grep -E " (useradd|usermod): add '[^']+' to group '(sudo|admin|wheel|root|docker|lxd|adm|disk|shadow)'" "$WORK/auth.stream" \
                    | sed -E "s/^([0-9-]+)T.* add '([^']+)' to group '([^']+)'.*/\2->\3 (\1)/"
                  grep -E " gpasswd: user [^ ]+ added by [^ ]+ to group (sudo|admin|wheel|root|docker|lxd|adm|disk|shadow)" "$WORK/auth.stream" \
                    | sed -E 's/^([0-9-]+)T.* user ([^ ]+) added by [^ ]+ to group ([^ ]+).*/\2->\3 (\1)/'; } | paste -sd, - | sed 's/,/, /g')
        [[ -n $list ]] && warn "admin-level group membership granted since $SINCE: $list — confirm each one"
        list=$(grep -E " userdel: delete user '" "$WORK/auth.stream" | sed -E "s/^([0-9-]+)T.* delete user '([^']+)'.*/\2 (\1)/" | paste -sd, - | sed 's/,/, /g')
        [[ -n $list ]] && info "account(s) deleted since $SINCE: $list (package removals delete their system accounts too)"
    fi
    local f mt changed=()
    for f in /etc/sudoers /etc/sudoers.d/*; do
        [[ -f $f ]] || continue
        mt=$(stat -c %Y -- "$f")
        in_window "$mt" && changed+=("${f##*/} ($(fmt_epoch "$mt"))")
    done
    ((${#changed[@]})) && warn "sudo rule file(s) changed since $SINCE: $(IFS=,; echo "${changed[*]}" | sed 's/,/, /g') — confirm the changes were yours"
    { printf 'ACCOUNT\tUID\tSHELL\tPASSWORD\tGROUPS\n'
      while IFS= read -r u; do
          local pw
          pw=$(awk -F: -v u="$u" '$1 == u { s = $2; print (s == "" ? "EMPTY" : s ~ /^[!*]/ ? "locked" : "set") }' /etc/shadow 2>/dev/null)
          printf '%s\t%s\t%s\t%s\t%s\n' "$u" "$(id -u "$u")" "$(getent passwd "$u" | cut -d: -f7)" "${pw:-?}" "$(id -nG "$u" | tr ' ' ',')"
      done < <(login_users)
    } | table "Accounts that can log in:"
    grep -qP "^(CRIT|WARN)\t$CUR_ID\t" "$WORK/findings" || ok "no unexpected root-equivalent accounts, empty passwords or account changes since $SINCE"
}

check_keys() {
    ensure_keys
    local nkeys naccts
    nkeys=$(grep -c '^K' "$WORK/keys.tsv")
    naccts=$(awk -F'\t' '$1 == "K" { print $2 }' "$WORK/keys.tsv" | sort -u | wc -l)
    local akc; akc=$(sshd_value authorizedkeyscommand)
    [[ -n $akc && $akc != none ]] && warn "sshd also takes keys from AuthorizedKeysCommand '$akc' — keys there are not listed below"
    local kind u file mt mode owner changed=()
    while IFS=$'\t' read -r kind u file mt mode owner; do
        [[ $kind == F ]] || continue
        local n; n=$(awk -F'\t' -v f="$file" '$1 == "K" && $3 == f' "$WORK/keys.tsv" | wc -l)
        if [[ $u == root ]] && ((n)); then warn "root has $n authorized key(s) in $file (unused while PermitRootLogin is no, but remove them)"; fi
        if ((n)) && in_window "$mt"; then changed+=("$u ($(fmt_epoch "$mt"))"); fi
        if [[ $owner != "$u" && $owner != root ]]; then crit "$file is owned by '$owner', not $u"; fi
        if (( (8#$mode & 8#022) != 0 )); then crit "$file is writable by group/others (mode $mode) — anyone in that group can add keys"; fi
        if ((n)) && [[ $(getent passwd "$u" | cut -d: -f7) =~ (nologin|false)$ ]]; then warn "$u has keys in $file but a disabled shell — remove the stale keys"; fi
    done < "$WORK/keys.tsv"
    ((${#changed[@]})) && warn "authorized_keys changed since $SINCE for: $(IFS=,; echo "${changed[*]}" | sed 's/,/, /g') — confirm every key in the table below is yours"
    grep -lE '^[[:space:]]*(command|environment|tunnel|permitopen|from)=' $(awk -F'\t' '$1 == "F" { print $3 }' "$WORK/keys.tsv") /dev/null 2>/dev/null \
        | while read -r file; do info "$file has keys with options (command=/from=/...) — review them"; done
    ok "$nkeys authorized key(s) across $naccts account(s); compare them against your own keys below"
    { printf 'ACCOUNT\tTYPE\tFINGERPRINT\tCOMMENT\tFILE MODIFIED\n'
      awk -F'\t' '$1 == "F" { mt[$3] = $4 } $1 == "K" { print $2 "\t" $5 "\t" $4 "\t" $6 "\t" $3 }' "$WORK/keys.tsv" \
        | while IFS=$'\t' read -r u t fp c f; do printf '%s\t%s\t%s\t%s\t%s\n' "$u" "$t" "$fp" "${c:--}" "$(fmt_epoch "$(stat -c %Y -- "$f")")"; done
    } | table "Authorized SSH keys:"
}

check_privuse() {
    need_stream || return 0
    local sudo_lines
    sudo_lines=$(grep -E '^[^ ]+ sudo: +[^ ]+ : ' "$WORK/auth.stream")
    { printf 'USER\tSUDO COMMANDS\tLAST USED\n'
      awk '{ u = $3; n[u]++; l[u] = $1 } END { for (u in n) print u "\t" n[u] "\t" l[u] }' <<< "$sudo_lines" | grep -v '^\s' | sed 's/T/ /'
    } | table "sudo usage since $SINCE:"
    local bad
    bad=$(grep -E '^[^ ]+ sudo: +[^ ]+ : [^;=]*(incorrect password attempt|NOT in sudoers|command not allowed)' <<< "$sudo_lines")
    [[ -n $bad ]] && while IFS= read -r l; do warn "sudo refused: ${l/T/ }"; done <<< "$bad"
    local sus_re='(curl|wget)[^|;]*\|[[:space:]]*(sudo[[:space:]]+)?(ba|z|da)?sh|base64[[:space:]]+(-d|--decode)|/dev/tcp/|[[:space:]]nc[[:space:]].*-e|chmod[[:space:]]+[ugoa]*\+s|chattr[[:space:]]|history[[:space:]]+-c|>[[:space:]]*/var/log/|(stop|disable|mask)[[:space:]]+(auditd|fail2ban|rsyslog|systemd-journald|ufw)|ufw[[:space:]]+(disable|reset)|auditctl[[:space:]]+-D|journalctl[[:space:]].*--vacuum|LD_PRELOAD'
    while IFS= read -r l; do
        [[ -z $l ]] && continue
        warn "risky sudo command — confirm it was you: $(cut -c1-220 <<< "${l/T/ }")"
    done < <(grep -E "COMMAND=.*($sus_re)" <<< "$sudo_lines" | grep -v "$SCRIPT_NAME")
    local su_lines
    su_lines=$(grep -E ' su: ' "$WORK/auth.stream")
    [[ -n $su_lines ]] && info "$(grep -c . <<< "$su_lines") su events since $SINCE"
    grep -E 'FAILED SU|su: .*authentication failure' <<< "$su_lines" | while IFS= read -r l; do warn "failed su: ${l/T/ }"; done
    local changes
    changes=$(grep -E ' (useradd|usermod|userdel|groupadd|groupdel|groupmod|passwd|chpasswd|chage|gpasswd): ' "$WORK/auth.stream" | grep -vE 'shadow group|gshadow|pam_unix\(passwd:chauthtok\)')
    if [[ -n $changes ]]; then
        info "$(grep -c . <<< "$changes") account/password change events since $SINCE (listed in details)"
        detail "Account and password changes:" "$(sed -E 's/^/  /; s/T/ /' <<< "$changes" | cut -c1-160)"
    fi
    [[ -z $bad ]] && ok "no failed sudo attempts; $(grep -c . <<< "$sudo_lines") sudo commands logged"
}

# Service files that no package installed: local ones, and unowned files in the vendor directory.
local_units() {
    { find "${VPS_SEC_UNIT_DIR:-/etc/systemd/system}" /etc/systemd/user -type f 2>/dev/null
      find /home /root -path '*/.config/systemd/user/*' -type f 2>/dev/null
      find /usr/lib/systemd/system /usr/lib/systemd/user -maxdepth 1 -type f 2>/dev/null | unowned; }
}

# Whether a service file is known: unchanged since --trust-units recorded it, or written by
# vpsman or pcprep. Names and first lines can be faked, so the report still lists those.
unit_known() {
    local f=$1 name=${1##*/} first app
    if [[ -f $KNOWN_UNITS ]] && sha256sum -- "$f" 2>/dev/null | grep -qxFf - -- "$KNOWN_UNITS"; then return 0; fi
    [[ ${f%/*} == "${VPS_SEC_UNIT_DIR:-/etc/systemd/system}" ]] || return 1
    IFS= read -r first < "$f" || :
    case $name in
        app-*.service|app-*.timer)
            # vpsman's apps are registered in a root-only folder.
            for app in /etc/vpsman/apps/*.json; do
                app=${app##*/} app=${app%.json}
                [[ $name == "app-$app".* || $name == "app-$app"-* ]] && return 0
            done
            return 1 ;;
        vpsman-*) [[ $first == '# Written by vpsman'* ]] ;;
        cloudflared.service) [[ $first == *'Written by vpsman.' || $first == *'Written by pcprep vps_tunnel.sh.' ]] ;;
        var-lib-pcprep-swapfile.swap|pcprep-ssh-guard.*) [[ $first == '# Managed by pcprep '* ]] ;;
        *) return 1 ;;
    esac
}

# --trust-units
trust_units() {
    local f n=0
    WORK=$(mktemp -d -t vps_sec_check.XXXXXX) || return 3
    trap 'rm -rf "$WORK"' EXIT
    install -d -m 0755 -- "${KNOWN_UNITS%/*}" || return 3
    while IFS= read -r f; do
        sha256sum -- "$f" >> "$WORK/known" || return 3
        printf '  %s\n' "$f"
        n=$((n + 1))
    done < <(local_units | sort)
    touch "$WORK/known"
    install -m 0644 -- "$WORK/known" "$KNOWN_UNITS" || return 3
    echo "Recorded $(plural "$n" 'service file') in $KNOWN_UNITS. The report will warn when one changes or a new one appears."
}

check_persistence() {
    local f found=0
    if [[ -f /etc/ld.so.preload ]] && grep -qvE '^[[:space:]]*(#|$)' /etc/ld.so.preload; then
        crit "/etc/ld.so.preload loads libraries into every process: $(grep -vE '^[[:space:]]*(#|$)' /etc/ld.so.preload | tr '\n' ' ') — classic rootkit technique"
        found=1
    fi
    grep -qs 'LD_PRELOAD' /etc/environment /etc/profile /etc/profile.d/* /etc/bash.bashrc \
        && { crit "LD_PRELOAD is set in a system-wide shell/environment file"; found=1; }
    shopt -s nullglob
    for f in /var/spool/cron/crontabs/*; do
        local jobs; jobs=$(grep -vE '^[[:space:]]*(#|$)' "$f")
        [[ -n $jobs ]] && { warn "user crontab for ${f##*/}: $(head -n2 <<< "$jobs" | tr '\n' ';' | cut -c1-160)"; detail "Crontab ${f##*/}:" "$(sed 's/^/  /' <<< "$jobs")"; found=1; }
    done
    for f in /var/spool/cron/atjobs/*; do
        [[ ${f##*/} == .SEQ ]] && continue
        warn "pending 'at' job: $f"; found=1
    done
    local cronfiles; cronfiles=$(find /etc/crontab /etc/anacrontab /etc/cron.d /etc/cron.hourly /etc/cron.daily /etc/cron.weekly /etc/cron.monthly /etc/cron.yearly -maxdepth 1 -type f 2>/dev/null)
    while IFS= read -r f; do
        [[ -z $f ]] && continue
        warn "cron file not installed by any package: $f ($(stat -c '%y' -- "$f" | cut -c1-16)) — review it"; found=1
    done < <(unowned <<< "$cronfiles")
    local units known=0 strange=0; units=$(local_units)
    while IFS= read -r f; do
        [[ -z $f ]] && continue
        local mt; mt=$(stat -c %Y -- "$f")
        if unit_known "$f"; then
            detail "Known service file: $f (modified $(fmt_epoch "$mt"))"; known=$((known + 1))
        elif [[ $f == /usr/* ]] || in_window "$mt"; then
            warn "systemd unit not from a package: $f (modified $(fmt_epoch "$mt")) — confirm you created it"; found=1; strange=1
        else
            detail "Local systemd unit (older than window): $f"
        fi
    done <<< "$units"
    ((known)) && info "$(plural "$known" 'service file') from vpsman, pcprep or --trust-units (listed in details)"
    ((strange)) && info "once you have confirmed that the systemd units above are yours: bash $SCRIPT_PATH --trust-units"
    local wants; wants=$(find /etc/systemd/system -type l -lname '*' 2>/dev/null | while read -r l; do t=$(readlink -f -- "$l"); [[ $t == /tmp/* || $t == /home/* || $t == /dev/shm/* || $t == /var/tmp/* ]] && echo "$l -> $t"; done)
    [[ -n $wants ]] && while IFS= read -r l; do crit "systemd unit link points into a user/temp directory: $l"; found=1; done <<< "$wants"
    [[ -x /etc/rc.local ]] && { warn "/etc/rc.local exists and is executable — review it"; found=1; }
    # PAM modules and configuration.
    local pam; pam=$(find /usr/lib/*/security /lib/*/security /usr/lib/security -maxdepth 1 -type f -name '*.so' 2>/dev/null | unowned)
    [[ -n $pam ]] && while IFS= read -r f; do crit "PAM module not installed by any package: $f — PAM backdoors capture passwords"; found=1; done <<< "$pam"
    # common-* files are generated by pam-auth-update and say so in their header.
    while IFS= read -r f; do
        [[ -z $f ]] && continue
        [[ ${f##*/} == common-* ]] && grep -q 'pam-auth-update' -- "$f" && continue
        warn "PAM config not from a package: $f"; found=1
    done < <(find /etc/pam.d -type f | unowned)
    grep -lE '^[^#]*pam_exec' /etc/pam.d/* 2>/dev/null | while read -r f; do warn "$f runs a program on login via pam_exec: $(grep -E '^[^#]*pam_exec' "$f" | head -n1)"; done
    # Shell start-up files with download-and-run or reverse-shell patterns.
    local re='(curl|wget)[^|]*\|[[:space:]]*(ba|z|da)?sh|/dev/tcp/|base64[[:space:]]+(-d|--decode)[^|]*\|[[:space:]]*(ba)?sh|nc[[:space:]][^|]*-e[[:space:]]|alias[[:space:]]+sudo='
    local rcfiles=(/etc/profile /etc/bash.bashrc /etc/environment /etc/profile.d/* /root/.bashrc /root/.profile /root/.bash_profile)
    local h; for h in /home/*; do rcfiles+=("$h"/.bashrc "$h"/.profile "$h"/.bash_profile "$h"/.bash_login "$h"/.bash_aliases "$h"/.zshrc); done
    shopt -u nullglob
    for f in "${rcfiles[@]}"; do
        [[ -f $f ]] || continue
        # "alias sudo='sudo '" (lets aliases expand after sudo) is common and harmless.
        local hit; hit=$(grep -nE "$re" -- "$f" | grep -vE "alias[[:space:]]+sudo=(['\"])sudo \\1[[:space:]]*$" | head -n2)
        [[ -n $hit ]] && { warn "shell start-up file $f contains a download-and-run/reverse-shell pattern: $(tr '\n' ' ' <<< "$hit" | cut -c1-160)"; found=1; }
        local mt; mt=$(stat -c %Y -- "$f")
        in_window "$mt" && detail "Shell start-up file changed $(fmt_epoch "$mt"): $f"
    done
    ((found)) || ok "no preload hooks, user crontabs, unknown cron/systemd/PAM files or suspicious shell start-up code"
    info "enabled timers: $(systemctl list-timers --all --no-legend 2>/dev/null | awk '{ for (i = 1; i <= NF; i++) if ($i ~ /\.timer$/) { printf "%s ", $i; break } }' | sed 's/\.timer//g')"
}

check_procs() {
    local d pid exe cmd user nproc=0 found=0 stale=()
    for d in /proc/[0-9]*; do
        pid=${d#/proc/}
        exe=$(readlink "$d/exe" 2>/dev/null) || continue   # kernel threads and vanished processes
        cmd=$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null) || continue
        user=$(stat -c %U "$d" 2>/dev/null) || continue
        nproc=$((nproc + 1))
        local desc="pid $pid, user $user: $(cut -c1-100 <<< "$cmd")"
        if [[ $cmd == \[* ]]; then crit "process disguised as a kernel thread runs $exe ($desc)"; found=1; fi
        if [[ $exe == /memfd:* ]]; then warn "process runs from an in-memory file (fileless): $exe ($desc)"; found=1
        elif [[ $exe =~ ^/(tmp|var/tmp|dev/shm)/ ]]; then crit "process runs from a temp directory: $exe ($desc)"; found=1
        elif [[ $exe == *' (deleted)' ]]; then stale+=("${exe% (deleted)}|$desc")
        fi
        if [[ $user == root && $exe == /home/* ]]; then warn "root runs a binary from a home directory: $exe ($desc)"; found=1; fi
        if grep -qiE "$MINER_RE" <<< "$exe $cmd"; then crit "process looks like a cryptocurrency miner: $exe ($desc)"; found=1; fi
    done
    local s path desc
    for s in "${stale[@]}"; do
        path=${s%%|*}; desc=${s#*|}
        if [[ -n $(unowned <<< "$path") ]]; then warn "running binary was deleted from disk and is not package-owned: $path ($desc)"; found=1
        else info "running an upgraded (deleted) package binary — restart to load the new one: $path ($desc)"; fi
    done
    local hot
    hot=$(ps -eo pid=,user=,pcpu=,etimes=,comm= --sort=-pcpu | awk '$3 > 80 && $4 > 900')
    [[ -n $hot ]] && while read -r pid user pc et comm; do warn "process $comm (pid $pid, $user) has averaged ${pc}% CPU for $((et / 60)) min — expected?"; found=1; done <<< "$hot"
    ((found)) || ok "$nproc processes checked: none disguised, running from temp dirs, deleted unexpectedly or mining"
    { printf 'PROCESSES\tUSER\n'; ps -eo user= | sort | uniq -c | sort -rn | awk '{ print $1 "\t" $2 }'; } | table "Processes per user:"
}

# Host part of an ss address (strip port, brackets and %iface).
ss_host() { local a=${1%:*}; a=${a#[}; a=${a%]}; echo "${a%%\%*}"; }

# The systemd socket unit listening on TCP port $1 (for listeners ss shows as "systemd").
socket_unit() {
    systemctl list-sockets --no-legend --all 2>/dev/null | awk -v p="$1" '$1 ~ (":" p "$") { print $2; exit }'
}

check_network() {
    local listeners found=0
    listeners=$(try "listing sockets (ss)" ss -H -tulpn) || return 0
    local ssh_ports; ssh_ports=" $(sshd_value port | tr '\n' ' ') "
    # Whether ufw keeps a port off the internet decides how much an open listener matters.
    # Tailscale accepts tailnet traffic before ufw sees it, so tailnet devices reach it either way.
    ensure_exposure
    local fw; read -r fw _ < "$WORK/exposure"
    local netid state rq sq local peer proc host port pname
    { printf 'PROTO\tADDRESS\tPROCESS\tEXPOSURE\n'
      while read -r netid state rq sq local peer proc; do
          host=$(ss_host "$local"); port=${local##*:}
          pname=$(grep -oE '"[^"]+"' <<< "$proc" | head -n1 | tr -d '"')
          local exposure
          case $host in
              127.*|::1|::ffff:127.*) exposure=loopback ;;
              100.*|fd7a:115c:a1e0:*) exposure=tailnet ;;
              *) exposure=all-interfaces ;;
          esac
          if [[ $exposure == all-interfaces && $netid == tcp ]]; then
              if [[ $ssh_ports == *" $port "* && ( $pname == sshd || $pname == systemd ) ]]; then :
              elif [[ $pname == tailscaled ]]; then :
              else
                  local who=$pname unit pub=any
                  [[ $pname == systemd ]] && unit=$(socket_unit "$port") && [[ -n $unit ]] && who="$unit (socket-activated)"
                  [[ $fw == active ]] && read -r pub _ < <(ufw_ssh_rules "$port" < "$WORK/ufw.status")
                  if [[ $pub == none ]]; then
                      info "$who listens on $local: the firewall blocks it from the internet, and your tailnet devices can reach it"
                  else
                      warn "$who listens on $local and the firewall lets internet traffic reach it — bind it to 127.0.0.1 or close the port"; found=1
                  fi
              fi
          fi
          printf '%s\t%s\t%s\t%s\n' "$netid" "$local" "${pname:-?}" "$exposure"
      done <<< "$listeners" | sort -u
    } | table "Listening sockets:"
    local est; est=$(try "listing connections (ss)" ss -H -tnp state established) || return 0
    : > "$WORK/peers"
    { printf 'PROCESS\tCONNECTIONS\tREMOTE ADDRESSES (sample)\n'
      while read -r rq sq local peer proc; do
          [[ -z $local ]] && continue
          pname=$(grep -oE '"[^"]+"' <<< "$proc" | head -n1 | tr -d '"')
          port=${local##*:}
          if [[ $ssh_ports == *" $port "* ]]; then echo "$(ss_host "$peer")" >> "$WORK/peers"; fi
          local rport=${peer##*:}
          [[ " $SUSPICIOUS_PORTS " == *" $rport "* ]] && echo "SUSPICIOUS ${pname:-?} $peer" >> "$WORK/peers.bad"
          printf '%s\t%s\n' "${pname:-?}" "$(ss_host "$peer")"
      done <<< "$est" | awk -F'\t' '{ n[$1]++; if (!index(s[$1], $2) && c[$1]++ < 3) s[$1] = s[$1] (s[$1] ? " " : "") $2 } END { for (p in n) print p "\t" n[p] "\t" s[p] }' | sort -t$'\t' -k2 -rn
    } | table "Established connections:"
    if [[ -s $WORK/peers.bad ]]; then
        while read -r _ pname peer; do crit "$pname is connected to $peer — a port typical of miners, IRC bots or proxies"; done < "$WORK/peers.bad"
    fi
    if [[ -s $WORK/peers ]]; then
        while IFS=$'\t' read -r ip label; do
            if [[ $label == UNKNOWN ]]; then warn "an SSH session is open right now from unrecognized address $ip"; else info "SSH session open from $ip ($label)"; fi
        done < <(sort -u "$WORK/peers" | classify_ips)
    fi
    local promisc; promisc=$(ip -o link show 2>/dev/null | grep -i promisc | awk -F': ' '{ print $2 }')
    [[ -n $promisc ]] && warn "interface(s) in promiscuous mode (packet sniffing): $promisc"
    if have docker; then
        local pub
        pub=$(docker ps --format '{{.Names}} {{.Ports}}' 2>/dev/null | grep -E '(0\.0\.0\.0|\[::\]|:::)[0-9]+->' || true)
        [[ -n $pub ]] && while IFS= read -r l; do warn "Docker container publishes ports past the firewall (Docker bypasses ufw): $l"; done <<< "$pub"
    fi
    grep -qP "^(CRIT|WARN)\t$CUR_ID\t" "$WORK/findings" 2>/dev/null || ok "no unexpected public listeners, suspicious remote ports or unrecognized SSH sessions"
}

check_files() {
    local found=0 f
    local tmpx
    tmpx=$(find /tmp /var/tmp /dev/shm -xdev -type f \( -perm /111 -o -name '.*' \) 2>/dev/null | head -n 50)
    if [[ -n $tmpx ]]; then
        while IFS= read -r f; do
            if [[ $(head -c4 -- "$f" 2>/dev/null | od -An -c | tr -d ' ') == 177ELF ]]; then crit "compiled program in a temp directory: $f ($(stat -c '%U %y' -- "$f" | cut -c1-30))"
            else warn "executable or hidden file in a temp directory: $f ($(stat -c '%U %y' -- "$f" | cut -c1-30))"; fi
            found=1
        done <<< "$tmpx"
    fi
    local odd; odd=$(find / -xdev \( -name '...' -o -name '.. ' -o -name ' ' -o -name '. ' \) 2>/dev/null | head)
    [[ -n $odd ]] && while IFS= read -r f; do crit "deceptively named file/directory: '$f'"; found=1; done <<< "$odd"
    # SUID/SGID programs that no package installed.
    local suid; suid=$(find / -xdev -type f \( -perm -4000 -o -perm -2000 \) 2>"$WORK/find.err")
    [[ -s $WORK/find.err ]] && info "SUID scan could not read $(wc -l < "$WORK/find.err") path(s)"
    while IFS= read -r f; do [[ -n $f ]] && { crit "set-uid/set-gid program not installed by any package: $f ($(stat -c '%U %a %y' -- "$f" | cut -c1-40))"; found=1; }; done < <(unowned <<< "$suid")
    # Programs in system directories that no package installed.
    local bins; bins=$(find /usr/bin /usr/sbin -maxdepth 1 -type f)
    local un; un=$(unowned <<< "$bins")
    if [[ -n $un ]]; then
        while IFS= read -r f; do warn "program in a system directory not installed by any package: $f ($(stat -c '%y' -- "$f" | cut -c1-16))"; found=1; done <<< "$un"
    fi
    local local_bins; local_bins=$(find /usr/local/bin /usr/local/sbin -type f 2>/dev/null)
    [[ -n $local_bins ]] && detail "Programs in /usr/local (not package-managed):" "$(sed 's/^/  /' <<< "$local_bins")"
    local ww; ww=$(find /etc /usr /boot -xdev -type f -perm -0002 2>/dev/null | head)
    [[ -n $ww ]] && while IFS= read -r f; do crit "world-writable system file: $f"; found=1; done <<< "$ww"
    local changed; changed=$(find /etc -xdev -type f -newermt "$SINCE" 2>/dev/null)
    if [[ -n $changed ]]; then
        info "$(grep -c . <<< "$changed") files under /etc changed since $SINCE (normal after updates/edits; listed in details)"
        detail "Files under /etc changed since $SINCE:" "$(sed 's/^/  /' <<< "$changed")"
    fi
    ((found)) || ok "no programs in temp dirs, unknown SUID binaries, unowned system programs or world-writable system files"
}

check_integrity() {
    # Packages installed or removed in the window: an intruder's tools show up here too.
    local dlogs=()
    shopt -s nullglob; dlogs=("$AUTHLOG_DIR"/dpkg.log*); shopt -u nullglob
    if ((${#dlogs[@]})); then
        local pk
        pk=$(zcat -f -- "${dlogs[@]}" | awk -v s="$SINCE" '($3 == "install" || $3 == "remove" || $3 == "purge") && ($1 " " $2) >= s {
                 print $1 " " substr($2, 1, 5) "  " $3 "  " $4 }' | sort -u)
        if [[ -n $pk ]]; then
            info "$(grep -c ' install ' <<< "$pk") package install(s) and $(grep -cE ' (remove|purge) ' <<< "$pk") removal(s) since $SINCE (upgrades not counted; listed in details) — confirm you made them"
            detail "Packages installed/removed since $SINCE:" "$(sed 's/^/  /' <<< "$pk")"
        else
            ok "no packages installed or removed since $SINCE (upgrades aside)"
        fi
    else
        info "no $AUTHLOG_DIR/dpkg.log files, so package install history is unavailable"
    fi
    if ((QUICK)); then info "skipped (--quick); run without --quick to verify package files"; return 0; fi
    local out rc=0
    out=$(dpkg --verify 2>"$WORK/dpkg.err") || rc=$?
    if ((rc > 1)); then error "dpkg --verify failed (exit $rc): $(head -c 200 "$WORK/dpkg.err")"; return 0; fi
    local bin conf missing
    bin=$(awk '$2 != "c" && substr($1, 3, 1) == "5" { print $2 }' <<< "$out")
    conf=$(awk '$2 == "c" { print $3 }' <<< "$out")
    missing=$(awk '$1 == "missing" && $2 != "c" { print $2 }' <<< "$out")
    if [[ -n $bin ]]; then
        while IFS= read -r f; do crit "installed package file was modified (checksum mismatch): $f ($(dpkg -S "$f" 2>/dev/null | cut -d: -f1))"; done <<< "$bin"
    fi
    local miss_etc miss_sys
    miss_etc=$(grep '^/etc/' <<< "$missing"); miss_sys=$(grep -v '^/etc/' <<< "$missing")
    [[ -n $miss_sys ]] && warn "$(grep -c . <<< "$miss_sys") installed package file(s) were deleted: $(head -n3 <<< "$miss_sys" | tr '\n' ' ') — reinstall the owning package"
    [[ -n $miss_etc ]] && info "$(grep -c . <<< "$miss_etc") package path(s) under /etc are missing (often an emptied directory): $(head -n3 <<< "$miss_etc" | tr '\n' ' ')"
    [[ -n $conf ]] && { info "$(grep -c . <<< "$conf") configuration file(s) differ from package defaults (normal for edited settings; listed in details)"; detail "Edited configuration files:" "$(sed 's/^/  /' <<< "$conf")"; }
    [[ -z $bin && -z $miss_sys ]] && ok "every installed program and library matches its package checksum"
    # Package sources: anything that switches off signature checking is critical.
    local src
    src=$(grep -rhsE '^[^#]*(trusted=yes|Trusted: *yes|allow-insecure=yes)' /etc/apt/sources.list /etc/apt/sources.list.d/ 2>/dev/null)
    [[ -n $src ]] && while IFS= read -r l; do crit "APT source skips signature checks: $l"; done <<< "$src"
    detail "APT sources: $(grep -rhsv '^[[:space:]]*#' /etc/apt/sources.list /etc/apt/sources.list.d/ | grep -oE '(https?|file)://[^ ]+' | sort -u | tr '\n' ' ')"
}

check_audit() {
    if ! have aureport; then warn "auditd is not installed — there is no record of who changed sudoers, SSH or account files (fix: sudo bash ubuntu/vps_harden.sh)"; return 0; fi
    systemctl is-active --quiet auditd || warn "auditd is installed but not running"
    local rules; rules=$(auditctl -l 2>/dev/null | grep -vc '^No rules')
    ((rules > 0)) || warn "auditd has no watch rules loaded (fix: sudo bash ubuntu/vps_harden.sh)"
    local start; start=$(date -d "$SINCE" '+%m/%d/%y %H:%M:%S')
    local out
    out=$(LC_ALL=C aureport -k -i --start $start 2>"$WORK/aur.err")
    if [[ -s $WORK/aur.err ]] && ! grep -q '<no matches>' "$WORK/aur.err"; then error "aureport failed: $(head -c 200 "$WORK/aur.err")"; return 0; fi
    # Columns: N. date time key success exe auid event. Ignore rule loading and package manager runs.
    # Rows: N. date time key success exe auid event. Drop rule loading; make dates ISO.
    local events
    events=$(awk '$1 ~ /^[0-9]+\.$/ && $6 !~ /\/(auditctl|augenrules)$/ { split($2, d, "/"); $2 = "20" d[3] "-" d[1] "-" d[2]; print }' <<< "$out")
    local sysmod
    sysmod=$(awk '$4 == "kernel_modules" && $6 ~ /\/kmod$/ && $7 == "unset"' <<< "$events")
    [[ -n $sysmod ]] && info "$(grep -c . <<< "$sysmod") kernel module load(s) requested by the system (not by a logged-in user)"
    events=$(awk '!($4 == "kernel_modules" && $6 ~ /\/kmod$/ && $7 == "unset")' <<< "$events")
    local pkg mine
    pkg=$(awk '$6 ~ /\/(dpkg|apt|apt-get|unattended-upgrade|python3[.0-9]*|needrestart|systemd)$/' <<< "$events")
    mine=$(awk '$6 !~ /\/(dpkg|apt|apt-get|unattended-upgrade|python3[.0-9]*|needrestart|systemd)$/' <<< "$events")
    [[ -n $pkg ]] && info "$(grep -c . <<< "$pkg") watched-file changes made by the package manager/systemd (normal)"
    if [[ -n $mine ]]; then
        awk '{ k = $4; n[k]++; u[k] = u[k] ~ $7 ? u[k] : u[k] (u[k] ? "," : "") $7; e[k] = e[k] ~ $6 ? e[k] : e[k] (e[k] ? "," : "") $6; last[k] = $2 " " $3 }
             END { for (k in n) print k "\t" n[k] "\t" u[k] "\t" e[k] "\t" last[k] }' <<< "$mine" > "$WORK/audit.agg"
        while IFS=$'\t' read -r key n users exes last; do
            local sev=warn
            [[ $key == preload ]] && sev=crit
            $sev "$n change(s) to watched '$key' files by user(s) $users via $exes (last $last) — confirm they were yours"
        done < "$WORK/audit.agg"
        { printf 'DATE\tTIME\tKEY\tOK\tPROGRAM\tUSER\n'; awk '{ print $2 "\t" $3 "\t" $4 "\t" $5 "\t" $6 "\t" $7 }' <<< "$mine" | tail -n 40; } | table "Audited changes (most recent 40):"
    else
        ok "no watched security files were changed outside the package manager since $SINCE"
    fi
    local first; first=$(LC_ALL=C aureport -t 2>/dev/null | awk '/^1\./ { print $2, $3 }')
    [[ -n $first ]] && info "audit log starts $(awk '{ split($1, d, "/"); print "20" d[3] "-" d[1] "-" d[2] " " $2 }' <<< "$first")"
}

# =============================================================================
# PART B - VULNERABILITIES & HARDENING
# =============================================================================

# Tailscale facts as "state online expiry ip4 shields runssh boot_enabled active persistent":
ts_facts() {
    local js prefs ip4 boot=0 active=0 persistent=1 unit
    js=$(tailscale status --json 2>/dev/null)
    prefs=$(tailscale debug prefs 2>/dev/null)
    ip4=$(tailscale ip -4 2>/dev/null | head -n1)
    systemctl is-enabled --quiet tailscaled 2>/dev/null && boot=1
    systemctl is-active --quiet tailscaled 2>/dev/null && active=1
    # State kept only in memory (--state=mem:) is lost at reboot: the node must be re-authorized.
    unit="$(systemctl show tailscaled -p ExecStart --value 2>/dev/null) $(grep -E '^FLAGS=' /etc/default/tailscaled 2>/dev/null)"
    if [[ $unit == *mem:* ]]; then persistent=0
    elif [[ $unit =~ --state=([^ ;\"]+) && ${BASH_REMATCH[1]} != *'$'* ]]; then [[ -s ${BASH_REMATCH[1]} ]] || persistent=0
    elif [[ -d /var/lib/tailscale ]]; then [[ -s /var/lib/tailscale/tailscaled.state ]] || persistent=0
    fi
    python3 -I -c 'import json, sys
def load(text):
    try: return json.loads(text) if text.strip() else {}
    except ValueError: return {}
status, prefs = load(sys.argv[1]), load(sys.argv[2])
me = status.get("Self") or {}
print(status.get("BackendState") or "unknown", me.get("Online", False), me.get("KeyExpiry") or "none",
      sys.argv[3] or "-", prefs.get("ShieldsUp", False), prefs.get("RunSSH", False), *sys.argv[4:])' \
        "$js" "$prefs" "$ip4" "$boot" "$active" "$persistent"
}

check_access() {
    ensure_exposure; ensure_keys
    local ufw public sources tailnet outgoing ports
    read -r ufw public sources tailnet outgoing < "$WORK/exposure"
    ports=$(cat "$WORK/ssh.ports")
    # What could turn a problem into an outage on its own: a pending or automatic reboot.
    local when='' cfg; cfg=$(apt-config dump 2>/dev/null)
    [[ -f /var/run/reboot-required ]] && when="a reboot is already pending"
    if [[ $(awk -F'"' '/^Unattended-Upgrade::Automatic-Reboot /{ print $2 }' <<< "$cfg") == true ]]; then
        when+="${when:+; }automatic reboots are on (at $(awk -F'"' '/^Unattended-Upgrade::Automatic-Reboot-Time /{ print $2 }' <<< "$cfg"))"
    fi
    local risk="you could lose all remote access${when:+ — $when}"

    # 1. sshd itself must start at boot with a valid config.
    if have sshd; then
        sshd -t >/dev/null 2>"$WORK/sshd-t.err" \
            || crit "sshd's config is invalid ($(head -c 150 "$WORK/sshd-t.err" | tr '\n' ' ')): the running daemon keeps the old one, but after a reboot SSH will not start — $risk"
        local u boot_ssh=0
        for u in ssh.socket ssh.service sshd.service; do systemctl is-enabled --quiet "$u" 2>/dev/null && boot_ssh=1; done
        ((boot_ssh)) || crit "neither ssh.socket nor ssh.service is enabled, so SSH will not start after a reboot — $risk"
        local la; la=$(sshd_value listenaddress | sed -E 's/:[0-9]+$//; s/^\[//; s/\]$//')
        if grep -qE '^(100\.|fd7a:115c:a1e0:)' <<< "$la"; then
            warn "sshd listens on a Tailscale address ($(grep -E '^(100\.|fd7a)' <<< "$la" | tr '\n' ' ')); if tailscale0 is not up when sshd starts at boot, it cannot bind. Listen on 0.0.0.0/:: and let the firewall restrict access"
        fi
        local loopback_only=1
        grep -qvE '^(127\.|::1$|localhost)' <<< "$la" && loopback_only=0
    fi

    # 2. Tailscale facts (when installed).
    local ts=0 state=none online=False expiry=none ip4=- shields=False runssh=False tboot=0 tactive=0 tpersist=0
    if have tailscale; then
        ts=1
        read -r state online expiry ip4 shields runssh tboot tactive tpersist <<< "$(ts_facts)"
    fi
    local problems=()
    if ((ts == 0)); then problems+=("Tailscale is not installed")
    else
        ((tboot)) || problems+=("tailscaled is not enabled at boot (fix: sudo systemctl enable tailscaled)")
        ((tactive)) || problems+=("tailscaled is not running (fix: sudo systemctl start tailscaled)")
        [[ $state == Running && $online == True ]] || problems+=("Tailscale is not connected (state: $state; fix: sudo tailscale up)")
        ((tpersist)) || problems+=("Tailscale keeps its login only in memory, so after a reboot the server must be authorized again")
        [[ $shields == True ]] && problems+=("Tailscale 'shields up' blocks every incoming connection (fix: sudo tailscale set --shields-up=false)")
        if ((tailnet == 0)) && [[ $runssh != True ]]; then
            problems+=("the firewall has no rule allowing SSH (port $ports) on tailscale0 (fix: sudo ufw allow in on tailscale0 to any port ${ports%% *} proto tcp)")
        fi
        if [[ ${loopback_only:-0} == 1 && $runssh != True ]]; then problems+=("sshd listens only on loopback, so SSH cannot be reached over Tailscale either"); fi
        [[ $outgoing == deny || $outgoing == reject ]] && warn "ufw blocks outgoing traffic by default; make sure outbound UDP 41641 and TCP 443 are allowed or Tailscale cannot connect"
        if [[ $expiry != none ]]; then
            local left=$(( ($(date -d "$expiry" +%s) - $(date +%s)) / 86400 ))
            if ((left < 0)); then problems+=("the Tailscale node key EXPIRED on $expiry; re-authenticate (sudo tailscale up) and disable key expiry for this machine in the admin console")
            elif ((left <= 14)); then problems+=("the Tailscale node key expires in $left day(s) ($expiry); disable key expiry for this machine in the Tailscale admin console")
            else warn "the Tailscale node key expires $expiry ($left days); after that the server leaves the tailnet — disable key expiry for it in the admin console"; fi
        fi
    fi

    # 3. Decide: if SSH is closed to the internet, every Tailscale problem is a lockout risk.
    local p
    case $public in
        any)
            if grep -qs '"open": true' /run/pcprep-ssh-guard.json; then
                crit "Tailscale does not work, so the guard opened SSH to the internet, for keys only: journalctl -u pcprep-ssh-guard"
            else
                ok "SSH (port $ports) is open to the internet, so access does not depend on Tailscale"
            fi
            ((ts)) && ((${#problems[@]})) && info "Tailscale would not be a working fallback: $(IFS=';'; echo "${problems[*]}")"
            ;;
        restricted)
            info "SSH from the internet is allowed only from: ${sources//,/, }"
            for p in "${problems[@]}"; do warn "if those addresses change, Tailscale is your way in, but $p"; done
            ;;
        none)
            if ((${#problems[@]})); then
                for p in "${problems[@]}"; do crit "LOCKOUT RISK: SSH is closed to the internet and $p — $risk. Fix it, or reopen SSH first with ubuntu/enable_ssh.sh"; done
            else
                ok "SSH is closed to the internet and reachable over Tailscale ($ip4), which starts at boot, keeps its login and is allowed through the firewall"
            fi
            local guard=${VPS_SEC_GUARD_STATE:-/run/pcprep-ssh-guard.json}
            if systemctl is-active --quiet pcprep-ssh-guard.timer 2>/dev/null && [[ -n $(find "$guard" -mmin -15 2>/dev/null) ]] &&
                ! grep -q '"risk"' "$guard"; then ok "if Tailscale ever fails, SSH opens to the internet by itself, for keys only"
            else warn "nothing would open SSH to the internet again if Tailscale ever fails, which would lock you out (see: sudo python3 ubuntu/vps_ssh_guard.py status)"; fi
            ;;
        *)
            info "could not tell whether SSH is reachable from the internet (ufw: $ufw); the provider's own firewall is not visible from here"
            ;;
    esac
    [[ $runssh == True ]] && info "Tailscale SSH is on: tailnet users can log in through Tailscale's own SSH server, not sshd"

    # 4. At least one account must be able to log in with a key and then use sudo.
    local allowed; allowed=" $(sshd_value allowusers | sed 's/@.*//' | tr '\n' ' ') "
    local today=$(( $(date +%s) / 86400 )) admins=0
    { printf 'ACCOUNT\tSSH ALLOWED\tKEYS\tSUDO\tPROBLEMS\n'
      while IFS= read -r u; do
          local ok_ssh=yes keys sudo=no why=() exp home
          [[ $allowed =~ ^\ +$ || $allowed == *" $u "* ]] || ok_ssh=no
          keys=$(awk -F'\t' -v u="$u" '$1 == "K" && $2 == u' "$WORK/keys.tsv" | wc -l)
          ((keys)) || why+=("no authorized key")
          exp=$(getent shadow "$u" 2>/dev/null | cut -d: -f8)
          if [[ -n $exp ]]; then
              ((exp <= today)) && why+=("account expired")
              ((exp > today && exp - today <= 30)) && echo "EXPIRING $u $((exp - today))" >> "$WORK/access.notes"
          fi
          home=$(getent passwd "$u" | cut -d: -f6)
          local f
          for f in "$home" "$home/.ssh" $(awk -F'\t' -v u="$u" '$1 == "F" && $2 == u { print $3 }' "$WORK/keys.tsv"); do
              [[ -e $f ]] || continue
              (( (8#$(stat -c %a -- "$f") & 8#022) != 0 )) && why+=("$f is group/world-writable, so sshd ignores the key")
          done
          sudo -n -l -U "$u" 2>/dev/null | grep -qE '\((ALL|root)[^)]*\)[[:space:]]+(NOPASSWD: *)?ALL' && sudo=yes
          [[ $ok_ssh == yes && ${#why[@]} == 0 && $sudo == yes ]] && echo ADMIN >> "$WORK/access.notes"
          printf '%s\t%s\t%s\t%s\t%s\n' "$u" "$ok_ssh" "$keys" "$sudo" "$(IFS=';'; echo "${why[*]:--}")"
      done < <(login_users | grep -vx root)
    } | table "Accounts that could get you back in:"
    admins=$(grep -c '^ADMIN' "$WORK/access.notes" 2>/dev/null)
    if ((admins == 0)); then crit "no account can log in over SSH with a key and then use sudo — $risk (see the table below)"
    else ok "$admins account(s) can log in over SSH with a key and use sudo"; fi
    grep '^EXPIRING' "$WORK/access.notes" 2>/dev/null | while read -r _ u d; do warn "account $u expires in $d day(s); it cannot log in after that (sudo chage -E -1 $u)"; done

    # 5. Things that block logins or the tailnet path at runtime.
    local f
    for f in /etc/nologin /run/nologin; do
        [[ -e $f ]] && crit "$f exists, so only root may log in — and root SSH login is disabled (remove it: sudo rm $f)"
    done
    if have fail2ban-client && systemctl is-active --quiet fail2ban && [[ $public != any ]]; then
        local ign; ign=$(fail2ban-client get sshd ignoreip 2>/dev/null)
        grep -q '100.64.0.0/10' <<< "$ign" || warn "fail2ban can ban your own Tailscale address after a few failed logins, blocking your SSH for the ban time; exempt the tailnet: printf '[sshd]\\nignoreip = 127.0.0.1/8 ::1 100.64.0.0/10 fd7a:115c:a1e0::/48\\n' | sudo tee /etc/fail2ban/jail.d/91-tailscale.local && sudo systemctl try-reload-or-restart fail2ban"
    fi
    local fs use
    while read -r use fs; do
        use=${use%\%}
        if ((use >= 98)); then crit "$fs is ${use}% full — logins, updates and logging start failing"
        elif ((use >= 90)); then warn "$fs is ${use}% full"; fi
    done < <(df -P / /var /home /tmp 2>/dev/null | awk 'NR > 1 { print $5, $6 }' | sort -u)
    # Last resort when SSH fails: the provider console, which needs a password.
    if ! getent shadow 2>/dev/null | awk -F: -v l="$(login_users | tr '\n' ' ')" 'BEGIN { split(l, a, " "); for (i in a) u[a[i]] = 1 } ($1 in u) && $2 !~ /^[!*]/ && $2 != "" { found = 1 } END { exit !found }'; then
        info "no account has a password, so the provider's browser console cannot log you in; your fallback is the provider's rescue mode (docs/VPS.md)"
    fi
}

check_updates() {
    local newest age
    newest=$(stat -c %Y /var/lib/apt/lists/*_InRelease 2>/dev/null | sort -n | tail -n1)
    if [[ -n $newest ]]; then
        age=$(( ($(date +%s) - newest) / 3600 ))
        ((age > 48)) && warn "package lists are $((age / 24)) days old, so new fixes may be missing below — run: sudo apt update (this report never refreshes them)"
    else
        warn "no APT package lists found — run: sudo apt update"
    fi
    local sim rc=0
    sim=$(apt-get -s -o Debug::NoLocking=1 dist-upgrade 2>"$WORK/apt.err") || rc=$?
    if ((rc)); then error "apt-get simulation failed (exit $rc): $(head -c 200 "$WORK/apt.err")"; return 0; fi
    local sec other
    sec=$(awk '/^Inst / && /-security|UbuntuESM/ { print $2 }' <<< "$sim")
    other=$(awk '/^Inst / && !/-security|UbuntuESM/ { print $2 }' <<< "$sim")
    if [[ -n $sec ]]; then
        warn "$(grep -c . <<< "$sec") security update(s) waiting: $(head -n 12 <<< "$sec" | tr '\n' ' ')$( (( $(grep -c . <<< "$sec") > 12 )) && echo "$ELL") — run: sudo apt upgrade"
    else
        ok "no pending security updates (as of the last package-list refresh)"
    fi
    [[ -n $other ]] && info "$(grep -c . <<< "$other") non-security update(s) available"
    local held; held=$(apt-mark showhold 2>/dev/null)
    [[ -n $held ]] && warn "held packages never get updates, including security fixes: $(tr '\n' ' ' <<< "$held")"
    { printf 'PACKAGE\tINSTALLED\tAVAILABLE\tFROM\n'
      awk '/^Inst / { from = ($0 ~ /-security/) ? "security" : "updates"; print $2 "\t" substr($3, 2, length($3) - 2) "\t" substr($4, 2) "\t" from }' <<< "$sim" | sort -t$'\t' -k4r -k1
    } | table "Available upgrades:"
}

check_reboot() {
    if [[ -f /var/run/reboot-required ]]; then
        warn "a reboot is required to finish installing: $(tr '\n' ' ' < /var/run/reboot-required.pkgs 2>/dev/null)"
    fi
    local running newest
    running=$(uname -r)
    newest=$(ls /boot/vmlinuz-* 2>/dev/null | sed 's#/boot/vmlinuz-##' | sort -V | tail -n1)
    if [[ -n $newest && $newest != "$running" ]]; then warn "running kernel $running but $newest is installed — reboot to use the patched kernel"
    else ok "running the newest installed kernel ($running)"; fi
    if have needrestart; then
        local nr; nr=$(try "needrestart" needrestart -b -r l) || return 0
        local svcs; svcs=$(awk '/^NEEDRESTART-SVC:/ { print $2 }' <<< "$nr")
        [[ -n $svcs ]] && warn "$(grep -c . <<< "$svcs") service(s) still run old (pre-update) library code — restart them or reboot: $(tr '\n' ' ' <<< "$svcs")"
        local ksta; ksta=$(awk '/^NEEDRESTART-KSTA:/ { print $2 }' <<< "$nr")
        [[ $ksta == 2 || $ksta == 3 ]] && warn "needrestart reports a pending kernel upgrade (status $ksta)"
        [[ -z $svcs ]] && ok "no services are running outdated libraries"
    else
        info "needrestart is not installed, so services running outdated libraries are not detected"
    fi
    local up; up=$(awk '{ print int($1 / 86400) }' /proc/uptime)
    ((up > 60)) && info "up for $up days"
}

check_autoupd() {
    if ! dpkg -s unattended-upgrades >/dev/null 2>&1; then crit "unattended-upgrades is not installed — security fixes are never applied automatically"; return 0; fi
    local cfg; cfg=$(apt-config dump 2>/dev/null)
    local lists upg
    lists=$(awk -F'"' '/^APT::Periodic::Update-Package-Lists /{ print $2 }' <<< "$cfg")
    upg=$(awk -F'"' '/^APT::Periodic::Unattended-Upgrade /{ print $2 }' <<< "$cfg")
    [[ ${lists:-0} =~ ^0*$ ]] && crit "APT::Periodic::Update-Package-Lists is off — package lists never refresh"
    [[ ${upg:-0} =~ ^0*$ ]] && crit "APT::Periodic::Unattended-Upgrade is off — security updates never install"
    grep -qE 'Allowed-Origins.*security|Origins-Pattern.*security|-security' <<< "$(grep -E '^Unattended-Upgrade::(Allowed-Origins|Origins-Pattern)' <<< "$cfg")" \
        || crit "unattended-upgrades is not configured for the -security archive"
    local t
    for t in apt-daily.timer apt-daily-upgrade.timer; do
        systemctl is-enabled --quiet "$t" 2>/dev/null && systemctl is-active --quiet "$t" 2>/dev/null || warn "$t is not enabled and active"
    done
    local log=/var/log/unattended-upgrades/unattended-upgrades.log last
    if [[ -f $log ]]; then
        last=$(grep 'Starting unattended upgrades script' "$log" | tail -n1 | cut -c1-19)
        if [[ -z $last ]]; then warn "unattended-upgrades has never run according to $log"
        elif (( $(date +%s) - $(date -d "$last" +%s) > 3 * 86400 )); then warn "unattended-upgrades last ran $last (more than 3 days ago)"
        else ok "unattended-upgrades last ran $last"; fi
        local errs; errs=$(grep -E ' (ERROR|CRITICAL) ' "$log" | awk -v s="$(date -d '7 days ago' '+%Y-%m-%d')" '$1 >= s' | tail -n3)
        [[ -n $errs ]] && warn "unattended-upgrades logged errors in the last 7 days: $(tr '\n' ' ' <<< "$errs" | cut -c1-200)"
    else
        warn "$log does not exist — automatic updates may never have run"
    fi
    local reboot rtime
    reboot=$(awk -F'"' '/^Unattended-Upgrade::Automatic-Reboot /{ print $2 }' <<< "$cfg")
    rtime=$(awk -F'"' '/^Unattended-Upgrade::Automatic-Reboot-Time /{ print $2 }' <<< "$cfg")
    if [[ $reboot == true ]]; then info "automatic reboot after kernel/libc updates at ${rtime:-now}"
    else info "automatic reboot is off — reboot yourself when the 'reboot' check says so"; fi
    detail "For a deeper test (refreshes indexes and simulates a run), use: /usr/bin/python3 -I ubuntu/verify_security_updates.py"
}

check_support() {
    local code; code=$(. /etc/os-release && echo "${VERSION_CODENAME:-}")
    local pretty; pretty=$(. /etc/os-release && echo "${PRETTY_NAME:-unknown}")
    if have ubuntu-distro-info; then
        if ubuntu-distro-info --supported | grep -qx "$code"; then ok "$pretty is a supported release"
        elif ubuntu-distro-info --supported-esm 2>/dev/null | grep -qx "$code"; then warn "$pretty is past standard support; security fixes need Ubuntu Pro (ESM)"
        else crit "$pretty is end-of-life and gets no security fixes — upgrade the release"; fi
    else
        info "ubuntu-distro-info not installed; release support status not checked"
    fi
    if have pro; then
        local json
        json=$(pro security-status --format json 2>"$WORK/pro.err") || { error "pro security-status failed: $(head -c 200 "$WORK/pro.err")"; return 0; }
        local summary
        summary=$(python3 -I -c 'import json,sys
s = json.load(sys.stdin)["summary"]
print(s.get("num_esm_apps_updates", 0), s.get("num_esm_infra_updates", 0), s.get("num_universe_packages", 0), s.get("num_third_party_packages", 0), s.get("num_unknown_packages", 0), s["ua"]["attached"])' <<< "$json") \
            || { error "could not parse 'pro security-status' output"; return 0; }
        read -r apps infra universe third unknown attached <<< "$summary"
        if [[ $attached != True ]] && ((apps + infra > 0)); then
            warn "$((apps + infra)) security fix(es) are available only through Ubuntu Pro (free for personal use on up to 5 machines): sudo pro attach <token>"
        fi
        info "$universe universe package(s) get community-only security support without Ubuntu Pro; $third from third-party repositories; $unknown of unknown origin"
        ((unknown > 0)) && warn "$unknown installed package(s) come from no configured repository (manually installed .deb or removed repo) and won't get updates: see 'pro security-status --unavailable'"
    fi
}

check_sshcfg() {
    if ! have sshd; then info "OpenSSH server is not installed"; return 0; fi
    try "sshd config test (sshd -t)" sshd -t >/dev/null || return 0
    local cfg; cfg=$(try "reading effective sshd config" sshd -T) || return 0
    v() { awk -v k="$1" '$1 == k { $1 = ""; sub(/^ /, ""); print; exit }' <<< "$cfg"; }
    local prl pa kbd pep
    prl=$(v permitrootlogin); pa=$(v passwordauthentication); kbd=$(v kbdinteractiveauthentication); pep=$(v permitemptypasswords)
    case $prl in
        no) ok "root login is disabled" ;;
        yes) crit "PermitRootLogin yes — root can log in over SSH" ;;
        *) warn "PermitRootLogin $prl — root can still log in with a key; set it to no" ;;
    esac
    [[ $pa == yes ]] && crit "PasswordAuthentication yes — SSH accepts passwords, so brute force can succeed"
    [[ $kbd == yes && $(v usepam) == yes ]] && crit "KbdInteractiveAuthentication yes with PAM — passwords are accepted through keyboard-interactive login"
    [[ $pep == yes ]] && crit "PermitEmptyPasswords yes"
    [[ $pa != yes && $kbd != yes ]] && ok "SSH accepts keys only (password and keyboard-interactive login off)"
    [[ $(v hostbasedauthentication) == yes ]] && warn "HostbasedAuthentication yes — trust is delegated to other hosts"
    [[ $(v permituserenvironment) == yes ]] && warn "PermitUserEnvironment yes — users can set LD_PRELOAD-style variables at login"
    [[ $(v strictmodes) == no ]] && warn "StrictModes no — sshd accepts key files with unsafe permissions"
    [[ $(v x11forwarding) == yes ]] && warn "X11Forwarding yes — not needed on a server (fix: sudo bash ubuntu/vps_harden.sh)"
    [[ $(v permittunnel) != no ]] && warn "PermitTunnel $(v permittunnel) — SSH can create VPN tunnels into this network"
    [[ $(v gatewayports) != no ]] && warn "GatewayPorts $(v gatewayports) — forwarded ports can be exposed to the internet"
    local tcp; tcp=$(v allowtcpforwarding)
    [[ $tcp != no ]] && info "AllowTcpForwarding $tcp — a key holder can pivot through this server (needed for VS Code Remote)"
    (( $(v maxauthtries) > 4 )) && warn "MaxAuthTries $(v maxauthtries) — 3 is enough"
    local au ag; au=$(awk '$1 == "allowusers" { printf "%s ", $2 }' <<< "$cfg"); ag=$(awk '$1 == "allowgroups" { printf "%s ", $2 }' <<< "$cfg")
    if [[ -z $au && -z $ag ]]; then warn "no AllowUsers/AllowGroups — every account with a key and shell can log in"
    else ok "SSH is limited to: ${au}${ag:+groups: $ag}"; fi
    [[ $(v loglevel) == VERBOSE ]] || info "LogLevel $(v loglevel) — VERBOSE also logs which key each login used"
    local weak
    weak=$(awk '$1 ~ /^(ciphers|macs|kexalgorithms|hostkeyalgorithms|pubkeyacceptedalgorithms)$/' <<< "$cfg" \
           | tr ' ,' '\n\n' | grep -E '(-cbc|arcfour|hmac-md5|diffie-hellman-group1-|ssh-dss)' | sort -u | tr '\n' ' ')
    [[ -n $weak ]] && warn "broken SSH algorithms enabled: $weak"
    local legacy
    legacy=$(awk '$1 ~ /^(macs|kexalgorithms)$/' <<< "$cfg" | tr ' ,' '\n\n' | grep -E '^(hmac-sha1|hmac-sha1-etm@openssh.com|diffie-hellman-group14-sha1|diffie-hellman-group-exchange-sha1)$' | tr '\n' ' ')
    [[ -n $legacy ]] && info "legacy SHA-1 SSH algorithms are enabled (OpenSSH default, not broken; ssh-audit flags them): $legacy"
    ls /etc/ssh/ssh_host_dsa_key >/dev/null 2>&1 && warn "a DSA host key exists (/etc/ssh/ssh_host_dsa_key) — DSA is obsolete"
    # Per-account overrides from Match blocks.
    local u
    while IFS= read -r u; do
        local ucfg; ucfg=$(sshd -T -C "user=$u,host=localhost,addr=203.0.113.1" 2>/dev/null) || continue
        [[ $(awk '$1 == "passwordauthentication" { print $2 }' <<< "$ucfg") == yes ]] && crit "a Match block allows password login for $u"
        [[ $(awk '$1 == "permitrootlogin" { print $2 }' <<< "$ucfg") == yes && $u == root ]] && crit "a Match block allows root login"
    done < <(login_users)
    # Conflicting values across drop-ins: sshd silently uses the first one it reads.
    local conflicts
    conflicts=$(for f in /etc/ssh/sshd_config.d/*.conf /etc/ssh/sshd_config; do
                    [[ -f $f ]] && awk -v f="$f" 'tolower($1) == "match" { exit } /^[[:space:]]*[A-Za-z]/ { print tolower($1) "\t" $2 "\t" f }' "$f"
                done | awk -F'\t' '$1 != "include" && $1 != "allowusers" && $1 != "allowgroups" && $1 != "acceptenv" && $1 != "hostkey" && $1 != "subsystem" {
                    if (($1 in v) && v[$1] != $2 && !seen[$1]++) print $1 ": " v[$1] " (" f[$1] ") overrides " $2 " (" $3 ")"
                    if (!($1 in v)) { v[$1] = $2; f[$1] = $3 } }')
    [[ -n $conflicts ]] && while IFS= read -r l; do info "conflicting sshd setting, first wins — $l"; done <<< "$conflicts"
    detail "OpenSSH: $(ssh -V 2>&1)"
}

# How SSH can be reached, from one `ufw status verbose` snapshot. Writes
# $WORK/exposure: "ufw public sources tailnet outgoing ports" where
#   ufw      active | inactive | missing | error
#   public   any (whole internet) | restricted (listed sources only) | none | unknown
#   sources  comma-separated allowed sources when restricted, else "-"
#   tailnet  1 if a rule allows SSH on tailscale0 or from the Tailscale ranges
#   outgoing ufw's default outgoing policy
ensure_exposure() {
    [[ -f $WORK/exposure ]] && return 0
    local ports; ports=$(sshd_value port | paste -sd' ' -)
    [[ -z $ports ]] && ports=22
    local ufw=missing public=unknown sources=- tailnet=0 outgoing=allow st
    if have ufw; then
        if st=$(try "ufw status" ufw status verbose); then
            if grep -q '^Status: active' <<< "$st"; then
                ufw=active
                read -r public sources tailnet outgoing < <(ufw_ssh_rules "$ports" <<< "$st")
            else
                ufw=inactive; public=any
            fi
            printf '%s\n' "$st" > "$WORK/ufw.status"
        else
            ufw=error
        fi
    fi
    printf '%s %s %s %s %s\n' "$ufw" "$public" "$sources" "$tailnet" "$outgoing" > "$WORK/exposure"
    printf '%s\n' "$ports" > "$WORK/ssh.ports"
}

# ufw status verbose on stdin, SSH ports as $1 -> "public sources tailnet outgoing".
ufw_ssh_rules() {
    awk -v ports="$1" '
        BEGIN { n = split(ports, P, " "); for (i = 1; i <= n; i++) want[P[i]] = 1; pub = "none"; tail = 0; out = "allow"; src = "" }
        /^Default:/ { for (i = 1; i <= NF; i++) { if ($i ~ /\(incoming\)/) inc = $(i-1); if ($i ~ /\(outgoing\)/) out = $(i-1) }
                      sub(/,$/, "", inc); sub(/,$/, "", out); next }
        {
            line = $0; sub(/[[:space:]]+#.*/, "", line)
            if (!match(line, /[[:space:]]+(ALLOW|LIMIT) IN[[:space:]]+/)) next
            to = substr(line, 1, RSTART - 1); from = substr(line, RSTART + RLENGTH)
            gsub(/ \(v6\)/, "", to); gsub(/ \(v6\)/, "", from); sub(/[[:space:]]+$/, "", from)
            iface = ""; if (split(to, t, / on /) > 1) { to = t[1]; iface = t[2] }
            nw = split(to, w, " "); spec = w[nw]
            if (spec ~ /\/udp$/) next
            sub(/\/tcp$/, "", spec)
            hit = 0
            if (spec == "Anywhere" || spec ~ /^[0-9]+\.[0-9.]+(\/[0-9]+)?$/ || spec ~ /:.*:/) hit = 1   # address only: all ports
            else if (spec == "OpenSSH") hit = ("22" in want)
            else { m = split(spec, parts, ",")
                   for (i = 1; i <= m; i++) { k = split(parts[i], e, ":"); lo = e[1] + 0; hi = (k > 1 ? e[2] : e[1]) + 0
                                              for (p in want) if (p + 0 >= lo && p + 0 <= hi) hit = 1 } }
            if (!hit) next
            tailsrc = (from ~ /^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\./ || from ~ /^fd7a:115c:a1e0:/)
            if (iface == "tailscale0" || (iface == "" && tailsrc)) tail = 1
            else if (from ~ /^Anywhere/) pub = "any"
            else { if (pub != "any") pub = "restricted"; src = src (src ? "," : "") from (iface ? "@" iface : "") }
        }
        END { if (inc == "allow") pub = "any"; print pub, (src == "" ? "-" : src), tail, out }'
}

check_firewall() {
    ensure_exposure
    local ufw public sources tailnet outgoing
    read -r ufw public sources tailnet outgoing < "$WORK/exposure"
    case $ufw in
        active)
            local st; st=$(cat "$WORK/ufw.status")
            local inc; inc=$(awk '/^Default:/ { for (i = 1; i <= NF; i++) if ($i ~ /\(incoming\)/) print $(i-1) }' <<< "$st" | tr -d ,)
            [[ $inc == deny || $inc == reject ]] && ok "ufw is active and blocks incoming traffic by default" || crit "ufw default incoming policy is '$inc' — should be deny"
            # ufw starts at boot only if both the unit and its own ENABLED flag say so.
            if ! systemctl is-enabled --quiet ufw 2>/dev/null || ! grep -qx 'ENABLED=yes' /etc/ufw/ufw.conf 2>/dev/null; then
                crit "ufw is active now but will NOT be enabled after a reboot (systemd unit or ENABLED=yes in /etc/ufw/ufw.conf missing) — run: sudo ufw enable"
            fi
            local open
            open=$(awk '/ALLOW IN|LIMIT IN/ && !/ on / && /Anywhere/' <<< "$st" | awk '{ print $1 }' | sort -u | tr '\n' ' ')
            [[ -n $open ]] && info "open to the whole internet: $open"
            [[ $public == any ]] && info "SSH is reachable from the internet; consider Tailscale-only SSH (sudo bash ubuntu/enable_ssh.sh --disable)"
            [[ $(awk -F= '/^IPV6=/{ print $2 }' /etc/default/ufw 2>/dev/null) == yes ]] || { ip -6 addr show scope global 2>/dev/null | grep -q inet6 && crit "ufw IPv6 filtering is off but the server has a public IPv6 address"; }
            detail "ufw rules:" "$(sed -n '/^To/,$p' <<< "$st" | sed 's/^/  /')"
            ;;
        inactive) crit "the ufw firewall is INACTIVE — every listening port is reachable" ;;
        error) ;;  # try() already recorded the failure
        missing)
            if have nft && [[ -n $(nft list ruleset 2>/dev/null) ]]; then info "ufw not installed; nftables rules exist (not analyzed)"
            else crit "no firewall (ufw/nftables) is configured"; fi ;;
    esac
    if have fail2ban-client; then
        if systemctl is-active --quiet fail2ban; then
            local jail; jail=$(fail2ban-client status sshd 2>/dev/null)
            if [[ -n $jail ]]; then
                ok "fail2ban protects SSH ($(awk -F: '/Currently banned/{ gsub(/[ \t]/, "", $2); print $2 }' <<< "$jail") banned now, $(awk -F: '/Total banned/{ gsub(/[ \t]/, "", $2); print $2 }' <<< "$jail") in total)"
            else warn "fail2ban is running without an sshd jail"; fi
        else
            [[ $public == any ]] && warn "fail2ban is installed but not running" || info "fail2ban is not running (SSH is not public)"
        fi
    else
        [[ $public == any ]] && warn "fail2ban is not installed while SSH is open to the internet"
    fi
}

check_kernel() {
    local spec key want op have_v weak=()
    local fwd; fwd=$(sysctl -n net.ipv4.ip_forward 2>/dev/null)
    for spec in \
        "net.ipv4.conf.all.accept_redirects = 0" "net.ipv6.conf.all.accept_redirects = 0" \
        "net.ipv4.conf.all.secure_redirects = 0" "net.ipv4.conf.all.accept_source_route = 0" \
        "net.ipv6.conf.all.accept_source_route = 0" "net.ipv4.conf.all.log_martians = 1" \
        "net.ipv4.tcp_syncookies = 1" "net.ipv4.icmp_echo_ignore_broadcasts = 1" \
        "kernel.kptr_restrict >= 1" "kernel.dmesg_restrict = 1" "kernel.unprivileged_bpf_disabled >= 1" \
        "kernel.yama.ptrace_scope >= 1" "kernel.randomize_va_space = 2" "fs.protected_symlinks = 1" \
        "fs.protected_hardlinks = 1" "fs.protected_fifos >= 1" "fs.protected_regular >= 1" "fs.suid_dumpable = 0"; do
        read -r key op want <<< "$spec"
        have_v=$(sysctl -n "$key" 2>/dev/null) || continue
        if [[ $op == '=' && $have_v != "$want" ]] || [[ $op == '>=' && $have_v -lt $want ]]; then weak+=("$key=$have_v (want $op $want)"); fi
    done
    if [[ $fwd == 0 && $(sysctl -n net.ipv4.conf.all.send_redirects 2>/dev/null) != 0 ]]; then weak+=("net.ipv4.conf.all.send_redirects=1 (want 0)"); fi
    if ((${#weak[@]})); then warn "$(plural ${#weak[@]} 'kernel setting') weaker than recommended (fix: sudo bash ubuntu/vps_harden.sh): ${weak[*]}"
    else ok "network and kernel hardening sysctls are set"; fi
    [[ $fwd == 1 ]] && info "IP forwarding is on (expected only with Docker or a Tailscale subnet router/exit node)"
    if [[ $(cat /sys/module/apparmor/parameters/enabled 2>/dev/null) == Y ]]; then
        local prof; prof=$(aa-status --enforced 2>/dev/null || echo '?')
        ok "AppArmor is enabled ($prof profiles enforced)"
    else
        warn "AppArmor is disabled"
    fi
    local vuln
    vuln=$(grep -H '^Vulnerable' /sys/devices/system/cpu/vulnerabilities/* 2>/dev/null | sed 's#.*/##')
    [[ -n $vuln ]] && info "CPU reports unmitigated vulnerabilities (fixed by the host's microcode and kernel updates, mostly outside your control on a VPS): $(tr '\n' ';' <<< "$vuln" | cut -c1-200)"
    findmnt -no OPTIONS /dev/shm | grep -qw noexec || info "/dev/shm is mounted without noexec (programs can run from shared memory)"
}

check_perms() {
    local f mode bad=0
    chk() { # path max-mode severity reason
        [[ -e $1 ]] || return 0
        local m; m=$(stat -L -c %a -- "$1")
        if (( (8#$m & ~8#$2) != 0 )); then $3 "$1 has mode $m (should be at most $2): $4"; bad=1; fi
        [[ $(stat -L -c %u -- "$1") == 0 ]] || { crit "$1 is not owned by root"; bad=1; }
    }
    chk /etc/shadow 640 crit "password hashes become readable"
    chk /etc/gshadow 640 crit "group password hashes become readable"
    chk /etc/passwd 644 crit "accounts can be edited"
    chk /etc/group 644 crit "group membership can be edited"
    chk /etc/sudoers 440 crit "sudo rules can be edited"
    for f in /etc/sudoers.d/*; do chk "$f" 640 crit "sudo rules can be edited"; done
    chk /etc/ssh/sshd_config 644 crit "SSH settings can be changed"
    for f in /etc/ssh/sshd_config.d/*; do chk "$f" 644 crit "SSH settings can be changed"; done
    for f in /etc/ssh/ssh_host_*_key; do chk "$f" 600 crit "the server's identity key can be stolen"; done
    for f in /etc/crontab /etc/cron.d /etc/cron.hourly /etc/cron.daily /etc/cron.weekly /etc/cron.monthly; do chk "$f" 755 crit "anyone could schedule commands as root"; done
    chk /root 700 warn "root's files are visible to other users"
    [[ $(stat -c %a /tmp) == 1777 ]] || { crit "/tmp lacks the sticky bit (mode $(stat -c %a /tmp)) — users can delete each other's files"; bad=1; }
    # Directories in root's PATH must not be writable by anyone else.
    local p sp; sp=$(sed -nE 's/^Defaults[[:space:]]+secure_path="?([^"]*)"?/\1/p' /etc/sudoers 2>/dev/null)
    for p in ${sp//:/ }; do
        [[ -d $p ]] || continue
        local m; m=$(stat -L -c %a -- "$p")
        if (( (8#$m & 8#022) != 0 )) || [[ $(stat -L -c %u -- "$p") != 0 ]]; then crit "$p is in root's sudo PATH but writable by a non-root user (mode $m, owner $(stat -L -c %U -- "$p"))"; bad=1; fi
    done
    local home u
    while IFS=: read -r u _ uid _ _ home _; do
        [[ $uid -ge 1000 && -d $home && $home == /home/* ]] || continue
        local hm; hm=$(stat -c %a -- "$home")
        (( (8#$hm & 8#007) != 0 )) && { warn "$home is accessible by all users (mode $hm) — use 750 or 700"; bad=1; }
        (( (8#$hm & 8#020) != 0 )) && { warn "$home is group-writable (mode $hm)"; bad=1; }
    done < /etc/passwd
    ((bad)) || ok "account, sudo, SSH, cron and home-directory permissions are tight"
}

# Accounts whose SSH files matter, as "user<TAB>home": root and regular accounts.
ssh_accounts() {
    awk -F: '($3 == 0 || $3 >= 1000) && $1 != "nobody" { print $1 "\t" $6 }' /etc/passwd
}

# ~/.ssh folders and the files in them. sshd's StrictModes ignores authorized_keys
# unless the home folder, ~/.ssh and the file belong to the user (or root) and only
# the owner can write them, so a mistake here can also lock you out. The
# authorized_keys owner and mode themselves are checked under "keys".
check_sshfiles() {
    ensure_keys
    local u home d o m f fo fm bad=0 n=0 plain=() akfs
    akfs=$(awk -F'\t' '$1 == "F" { print $3 }' "$WORK/keys.tsv")
    while IFS=$'\t' read -r u home; do
        [[ -d $home ]] || continue
        o=$(stat -c %U -- "$home")
        if [[ $o != "$u" && $o != root ]]; then
            crit "$home is owned by '$o', not $u: that account can replace $u's SSH keys, and sshd ignores them (sudo chown $u: $home)"; bad=1
        fi
        d=$home/.ssh
        [[ -e $d || -L $d ]] || continue
        n=$((n + 1))
        if [[ -L $d || ! -d $d ]]; then warn "$d is a symlink or not a folder; sshd may ignore $u's keys"; bad=1; continue; fi
        o=$(stat -c %U -- "$d"); m=$(stat -c %a -- "$d")
        if [[ $o != "$u" && $o != root ]]; then crit "$d is owned by '$o', not $u: that account can change $u's keys (sudo chown -R $u: $d)"; bad=1; fi
        if (( (8#$m & 8#022) != 0 )); then crit "$d is writable by group/others (mode $m): they can add keys, and sshd ignores $u's keys (chmod 700 $d)"; bad=1
        elif (( (8#$m & 8#077) != 0 )); then warn "$d has mode $m (should be 700: chmod 700 $d)"; bad=1; fi
        for f in "$d"/* "$d"/.[!.]*; do
            [[ -f $f && ! -L $f ]] || continue
            grep -Fxq -- "$f" <<< "$akfs" && continue
            fo=$(stat -c %U -- "$f"); fm=$(stat -c %a -- "$f")
            if [[ $fo != "$u" && $fo != root ]]; then warn "$f is owned by '$fo', not $u (sudo chown $u: $f)"; bad=1; fi
            if head -c 100 -- "$f" 2>/dev/null | grep -q 'PRIVATE KEY'; then
                if (( (8#$fm & 8#077) != 0 )); then crit "private key $f is readable by others (mode $fm: chmod 600 $f)"; bad=1
                elif ssh-keygen -y -P '' -f "$f" < /dev/null > /dev/null 2>&1; then plain+=("$f"); fi
            elif (( (8#$fm & 8#022) != 0 )); then
                warn "$f is writable by group/others (mode $fm); ssh refuses such files (chmod 600 $f)"; bad=1
            fi
        done
    done < <(ssh_accounts)

    # authorized_keys contents: lines sshd can't use, and key types it rejects or will.
    local total valid bits type
    for f in $akfs; do
        [[ -s $f ]] || continue
        total=$(grep -cvE '^[[:space:]]*(#|$)' -- "$f")
        valid=$(awk -F'\t' -v f="$f" '$1 == "K" && $3 == f' "$WORK/keys.tsv" | wc -l)
        if ((total > valid)); then warn "$f has $((total - valid)) line(s) that are not valid keys, so sshd skips them (a key pasted across several lines?)"; bad=1; fi
        while read -r bits _ _ type; do
            type=${type##*(}; type=${type%)}
            case $type in
                DSA) warn "$f has a DSA key, which current OpenSSH rejects; replace it with an ed25519 key"; bad=1 ;;
                RSA) if ((bits < 2048)); then warn "$f has a $bits-bit RSA key, which sshd rejects or will soon; replace it with an ed25519 key"; bad=1
                     elif ((bits < 3072)); then info "$f has a $bits-bit RSA key; ed25519 or RSA 3072+ is recommended"; fi ;;
            esac
        done < <(ssh-keygen -lf "$f" 2>/dev/null | awk '{ print $1, $2, "x", $NF }')
    done
    ((${#plain[@]})) && info "private key(s) with no passphrase on this server: ${plain[*]}. Anyone who gets into the account can use them; give each one (e.g. a GitHub deploy key) only the access it needs"
    ((bad)) || ok "~/.ssh folders and key files of $n account(s) have safe owners and permissions, and every authorized key is valid"
}

check_privileges() {
    local rules
    rules=$(grep -hE '^[^#]*NOPASSWD' /etc/sudoers /etc/sudoers.d/* 2>/dev/null | sed -E 's/[[:space:]]+/ /g')
    if [[ -n $rules ]]; then
        local who acct
        while IFS= read -r who; do
            acct=${who%% *}
            if [[ $acct == %* ]]; then warn "group ${acct#%} can run commands as root without a password: $who"; continue; fi
            if ! getent passwd "$acct" >/dev/null; then warn "stale sudo rule for non-existent account: $who"; continue; fi
            local shell exp
            shell=$(getent passwd "$acct" | cut -d: -f7)
            exp=$(getent shadow "$acct" | cut -d: -f8)
            if [[ $shell =~ (nologin|false)$ ]] || [[ -n $exp && $exp -le $(( $(date +%s) / 86400 )) ]]; then
                warn "stale sudo rule for disabled account $acct — delete it: $who"
            elif [[ $who =~ NOPASSWD:[[:space:]]*ALL ]]; then
                warn "$acct can become root with no password; anyone holding $acct's SSH key owns the server"
            else
                info "$acct has passwordless sudo for specific commands: $who"
            fi
        done <<< "$rules"
    else
        ok "no passwordless sudo rules"
    fi
    local priv
    priv=$(for g in docker lxd libvirt disk; do getent group "$g" | awk -F: -v g="$g" '$4 != "" { print g ": " $4 }'; done)
    [[ -n $priv ]] && while IFS= read -r l; do warn "members of group ${l%%:*} are effectively root: ${l#*: }"; done <<< "$priv"
    ensure_keys
    local shared
    shared=$(awk -F'\t' '$1 == "K" { if (!index(a[$4], $2)) a[$4] = a[$4] (a[$4] ? "," : "") $2; c[$4] = $6 }
                         END { for (k in a) if (a[k] ~ /,/) print c[k] " (" k ") -> " a[k] }' "$WORK/keys.tsv")
    [[ -n $shared ]] && while IFS= read -r l; do warn "one SSH key unlocks several accounts, so separating them adds no protection: $l"; done <<< "$shared"
    local sudoers
    sudoers=$(getent group sudo admin wheel | awk -F: '{ print $4 }' | tr ',' '\n' | grep . | sort -u | tr '\n' ' ')
    info "accounts in sudo/admin groups: ${sudoers:-none}"
    [[ $(getent shadow root | cut -d: -f2) =~ ^[!*] ]] && ok "root's password is locked" || info "root has a password set (only usable on the console)"
}

# =============================================================================
# DRIVER
# =============================================================================

sev_counts() { # id -> "crit warn err ok info"
    awk -F'\t' -v id="$1" '$2 == id { n[$1]++ } END { printf "%d %d %d %d %d", n["CRIT"], n["WARN"], n["ERROR"], n["OK"], n["INFO"] }' "$WORK/findings"
}

status_word() { # crit warn err -> colored status
    if (($1)); then printf '%s%s %d CRITICAL%s' "$C_RED" "$I_CRIT" "$1" "$C_RST"
    elif (($3)); then printf '%s%s %s%s' "$C_MAG" "$I_ERR" "$(plural "$3" error)" "$C_RST"
    elif (($2)); then printf '%s%s %s%s' "$C_YEL" "$I_WARN" "$(plural "$2" warning)" "$C_RST"
    else printf '%s%s ok%s' "$C_GRN" "$I_OK" "$C_RST"; fi
}

run_checks() {
    local total=0 i=0 c id cat title fn
    for c in "${CHECKS[@]}"; do [[ -z $ONLY || ",$ONLY," == *",${c%%|*},"* ]] && total=$((total + 1)); done
    printf '%sRunning %d read-only checks (window: since %s)%s\n' "$C_BLD" "$total" "$SINCE" "$C_RST"
    SELECTED=()
    for c in "${CHECKS[@]}"; do
        IFS='|' read -r id cat title fn <<< "$c"
        [[ -z $ONLY || ",$ONLY," == *",$id,"* ]] || continue
        SELECTED+=("$c")
        i=$((i + 1))
        local label="$title"
        [[ $id == integrity && $QUICK == 0 ]] && label+=" (slow)"
        printf '  [%2d/%d] %s %s ' "$i" "$total" "$label" "$(printf '%*s' $((46 - ${#label})) '' | tr ' ' '.')"
        local t0=${EPOCHREALTIME/./} rc=0
        CUR_ID=$id
        # Subshell: a crash (e.g. an unset variable) ends only this check, and
        # "exit 0" runs only when the check function returned normally.
        ( "$fn"; exit 0 ) 2>"$WORK/stderr.$id" || rc=$?
        if ((rc)); then error "check stopped unexpectedly (exit $rc): $(tail -n1 "$WORK/stderr.$id" | cut -c1-200)"; fi
        if [[ -s $WORK/stderr.$id ]] && ((rc == 0)); then
            error "unexpected error output: $(head -n1 "$WORK/stderr.$id" | cut -c1-200)"
            detail "stderr:" "$(sed 's/^/  /' "$WORK/stderr.$id" | head -n 20)"
        fi
        local cr wa er
        read -r cr wa er _ _ <<< "$(sev_counts "$id")"
        local ms=$(( (${EPOCHREALTIME/./} - t0) / 1000 ))
        printf '%s %s(%d.%01ds)%s\n' "$(status_word "$cr" "$wa" "$er")" "$C_DIM" $((ms / 1000)) $((ms % 1000 / 100)) "$C_RST"
    done
}

print_finding() { # sev message
    case $1 in
        CRIT)  printf '    %s%s CRITICAL%s %s%s%s\n' "$C_RVS" "$I_CRIT" "$C_RST" "$C_RED" "$2" "$C_RST" ;;
        ERROR) printf '    %s%s ERROR   %s %s\n' "$C_MAG" "$I_ERR" "$C_RST" "$2" ;;
        WARN)  printf '    %s%s WARNING %s %s\n' "$C_YEL" "$I_WARN" "$C_RST" "$2" ;;
        OK)    printf '    %s%s ok      %s %s\n' "$C_GRN" "$I_OK" "$C_RST" "$2" ;;
        INFO)  printf '    %s%s info    %s %s%s%s\n' "$C_CYN" "$I_INFO" "$C_RST" "$C_DIM" "$2" "$C_RST" ;;
    esac
}

print_report() {
    local part c id cat title fn n=0
    for part in A B; do
        local heading
        [[ $part == A ]] && heading="PART A $DOT SIGNS OF COMPROMISE" || heading="PART B $DOT VULNERABILITIES & HARDENING"
        local any=0
        for c in "${SELECTED[@]}"; do [[ $(cut -d'|' -f2 <<< "$c") == "$part" ]] && any=1; done
        ((any)) || continue
        printf '\n%s%s%s\n%s %s%s\n%s%s%s\n' "$C_BLD" "$RULE" "$C_RST" "$C_BLD" "$heading" "$C_RST" "$C_BLD" "$RULE" "$C_RST"
        for c in "${SELECTED[@]}"; do
            IFS='|' read -r id cat title fn <<< "$c"
            [[ $cat == "$part" ]] || continue
            n=$((n + 1))
            local cr wa er
            read -r cr wa er _ _ <<< "$(sev_counts "$id")"
            printf '\n%s%s %s%s  %s\n' "$C_BLD" "$BAR" "$title" "$C_RST" "$(status_word "$cr" "$wa" "$er")"
            local sev
            for sev in CRIT ERROR WARN OK INFO; do
                awk -F'\t' -v id="$id" -v s="$sev" '$2 == id && $1 == s { print $3 }' "$WORK/findings" \
                    | while IFS= read -r msg; do print_finding "$sev" "$msg"; done
            done
            if [[ -s $WORK/detail.$id ]]; then
                local lines; lines=$(wc -l < "$WORK/detail.$id")
                if ((VERBOSE || lines <= DETAIL_LINES + 2)); then sed "s/^/      /; s/^/$C_DIM/; s/\$/$C_RST/" "$WORK/detail.$id"
                else
                    head -n "$DETAIL_LINES" "$WORK/detail.$id" | sed "s/^/      /; s/^/$C_DIM/; s/\$/$C_RST/"
                    printf '      %s%s %d more detail lines (use --verbose)%s\n' "$C_DIM" "$ELL" $((lines - DETAIL_LINES)) "$C_RST"
                fi
            fi
        done
    done
}

print_summary() {
    local a_crit a_warn b_crit b_warn errs
    count() { awk -F'\t' -v s="$1" -v ids="$2" 'BEGIN { split(ids, a, " "); for (i in a) want[a[i]] = 1 } $1 == s && ($2 in want)' "$WORK/findings" | wc -l; }
    local ids_a='' ids_b='' c
    for c in "${SELECTED[@]}"; do
        [[ $(cut -d'|' -f2 <<< "$c") == A ]] && ids_a+="${c%%|*} " || ids_b+="${c%%|*} "
    done
    a_crit=$(count CRIT "$ids_a"); a_warn=$(count WARN "$ids_a")
    b_crit=$(count CRIT "$ids_b"); b_warn=$(count WARN "$ids_b")
    errs=$(awk -F'\t' '$1 == "ERROR"' "$WORK/findings" | wc -l)
    local a_err b_err; a_err=$(count ERROR "$ids_a"); b_err=$(count ERROR "$ids_b")
    printf '\n%s%s%s\n%s SUMMARY %s %s %s %s%s\n%s%s%s\n' "$C_BLD" "$RULE" "$C_RST" "$C_BLD" "$DOT" "$(hostname)" "$DOT" "$(date '+%Y-%m-%d %H:%M %Z')" "$C_RST" "$C_BLD" "$RULE" "$C_RST"
    if [[ -n $ids_a ]]; then
        if ((a_crit)); then printf '  %s %s POSSIBLE COMPROMISE: %s %s\n' "$C_RVS" "$I_CRIT" "$(plural "$a_crit" 'critical indicator')" "$C_RST"
        elif ((a_warn)); then printf '  %s%s Signs of compromise: %s to review (likely your own activity; please confirm)%s\n' "$C_YEL" "$I_WARN" "$(plural "$a_warn" item)" "$C_RST"
        elif ((a_err)); then printf '  %s%s Signs of compromise: none found, but some checks could not run (see errors)%s\n' "$C_MAG" "$I_ERR" "$C_RST"
        else printf '  %s%s Signs of compromise: none found%s\n' "$C_GRN" "$I_OK" "$C_RST"; fi
    fi
    if [[ -n $ids_b ]]; then
        if ((b_crit)); then printf '  %s%s Vulnerabilities: %s to fix now, %s%s\n' "$C_RED" "$I_CRIT" "$(plural "$b_crit" 'critical issue')" "$(plural "$b_warn" 'improvement')" "$C_RST"
        elif ((b_warn)); then printf '  %s%s Vulnerabilities & hardening: %s to fix%s\n' "$C_YEL" "$I_WARN" "$(plural "$b_warn" item)" "$C_RST"
        elif ((b_err)); then printf '  %s%s Vulnerabilities & hardening: nothing found, but some checks could not run (see errors)%s\n' "$C_MAG" "$I_ERR" "$C_RST"
        else printf '  %s%s Vulnerabilities & hardening: nothing to fix%s\n' "$C_GRN" "$I_OK" "$C_RST"; fi
    fi
    ((errs)) && printf '  %s%s %s could not finish — the report is INCOMPLETE%s\n' "$C_MAG" "$I_ERR" "$(plural "$errs" 'check problem')" "$C_RST"
    if ((a_crit + a_warn + b_crit + b_warn + errs)); then
        printf '\n  %sAction items (most severe first):%s\n' "$C_BLD" "$C_RST"
        local titles; titles=$(printf '%s\n' "${CHECKS[@]}" | awk -F'|' '{ print $1 "\t" $3 }')
        local sev
        # Every CRITICAL and ERROR; at most 3 warnings per check (the report above has them all).
        for sev in CRIT ERROR WARN; do
            awk -F'\t' -v s="$sev" 'NR == FNR { t[$1] = $2; next }
                $1 == s { n[$2]++; if (s != "WARN" || n[$2] <= 3) print t[$2] "\t" $3 }
                END { if (s == "WARN") for (k in n) if (n[k] > 3) print t[k] "\t" ("+" (n[k] - 3) " more warning(s) in this section of the report") }' \
                <(echo "$titles") "$WORK/findings" \
                | while IFS=$'\t' read -r t msg; do print_finding "$sev" "[$t] $msg"; done
        done
    fi
    if [[ -s $WORK/trust.suggest ]]; then
        printf '\n  %sLogins came from networks not marked as yours. If they were you, add them once:%s\n' "$C_BLD" "$C_RST"
        printf '    mkdir -p %s && printf "%%s\\n" %s >> %s\n' "${TRUST_FILE%/*}" "$(tr '\n' ' ' < "$WORK/trust.suggest" | sed 's/ $//')" "$TRUST_FILE"
    fi
    if ((a_crit)); then
        printf '\n  %sIf you did not cause the CRITICAL items: keep this session open, do not reboot, snapshot the\n  VPS in the provider console, and rebuild from a clean image rather than cleaning up in place.%s\n' "$C_RED" "$C_RST"
    fi
    EXIT_CODE=0
    ((a_warn + b_warn)) && EXIT_CODE=1
    ((errs)) && EXIT_CODE=3
    ((a_crit + b_crit)) && EXIT_CODE=2
    printf '\n  %sExit code %d %s 0 clean %s 1 warnings %s 2 critical %s 3 incomplete. Details: --verbose; one area: --only <id>.%s\n' \
        "$C_DIM" "$EXIT_CODE" "$DOT" "$DOT" "$DOT" "$DOT" "$C_RST"
}

main() {
    parse_args "$@"
    ensure_root "$@"
    if ((TRUST_UNITS)); then trust_units; exit; fi
    setup_style
    WORK=$(mktemp -d -t vps_sec_check.XXXXXX) || { echo "cannot create a temporary directory" >&2; exit 3; }
    chmod 700 "$WORK"
    trap 'rm -rf "$WORK"' EXIT
    trap 'echo; echo "Interrupted - no report produced." >&2; exit 130' INT TERM
    : > "$WORK/findings"
    local os; os=$(. /etc/os-release && echo "$PRETTY_NAME")
    printf '%s%s%s\n%s VPS SECURITY CHECK %s %s %s %s%s\n' "$C_BLD" "$RULE" "$C_RST" "$C_BLD" "$DOT" "$(hostname)" "$DOT" "$(date '+%Y-%m-%d %H:%M %Z')" "$C_RST"
    printf ' %s %s kernel %s %s up %s\n' "$os" "$DOT" "$(uname -r)" "$DOT" "$(uptime -p | sed 's/^up //')"
    printf ' Trusted networks: tailnet, loopback%s%s\n' "${SESSION_IP:+, this session ($SESSION_IP)}" "${TRUST_NETS[*]:+, ${TRUST_NETS[*]}}"
    printf ' Read-only: nothing on the system is changed.\n%s%s%s\n' "$C_BLD" "$RULE" "$C_RST"
    run_checks
    print_report
    print_summary
    exit "$EXIT_CODE"
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi
