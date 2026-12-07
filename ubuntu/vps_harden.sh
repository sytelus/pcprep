#!/usr/bin/env bash
# Harden a prepared Ubuntu 24.04/26.04 VPS. Keep your existing SSH session open.
# From your admin login: sudo bash ubuntu/vps_harden.sh
# The default inspects this host before choosing Tailscale or direct SSH.
# Account selection, options and recovery are in docs/VPS.md.

print_plan() {
    cat <<'PLAN'
System changes made as needed
- Back up SSH settings and /etc/sudoers.d rules under /root.
- Write a private setup log in /var/log.
- Enable daily Ubuntu security updates plus updates from configured cloudflared, Caddy and GitHub CLI sources.
- Enable automatic cleanup of unused kernels and dependencies.
- Schedule required reboots for 03:30 server time by default, even with users logged in.
- Use Fail2ban to ban addresses after repeated SSH failures, optionally across all ports for repeat offenders.
- Install missing tools for audit logging, package checksums and scheduled jobs.
- Disable modem, desktop disk and firmware services on VMs unless marked to keep.
- Disable multipath services only on VMs with confirmed single-path storage.
- Restrict access to kernel logs and kernel memory addresses.
- Restrict unsafe file and pipe creation in shared temporary directories.
- Disable privileged program crash dumps unless Apport manages them.
- Apply protections against TCP floods, broadcast pings and unwanted routing changes where host policy allows.
- Set permissions on .ssh (700), private keys and login files (600), and public keys (644).
- Record changes to sensitive system files, SSH keys and kernel modules in the audit log.
- Schedule package integrity checks weekly (daily if already configured).
- Require SSH keys by default and block direct root login.
- Limit SSH sign-in attempts, connections awaiting login and timeouts for unresponsive clients.
- Log the fingerprint of the SSH key used for each login.
- Block SSH agent forwarding, X11 forwarding, tunnel devices and public reverse forwards by default.
- Include the admin, users with individual SSH rules and review-only cloud logins in a new SSH allowlist.
- In direct mode, enable UFW if needed and restrict unmatched incoming connections.
- In direct mode, add an SSH rule on a fresh firewall or migrate it to the requested SSH_PORT.
- Open SSH to the internet by itself, for keys only, if it is closed there and Tailscale fails for 10 minutes.
- Set a 10-minute rollback timer for access changes until a new admin login confirms them.
- Disable the eligible ubuntu login after verifying OpenSSH access and retain its home directory.
PLAN
}

set -Eeuo pipefail
export LC_ALL=C PYTHONUNBUFFERED=1
umask 077

phase=Preflight
completed=()
findings=()
log_pid=
export SSH_ACCESS_MODE=${SSH_ACCESS_MODE:-auto}
selected=undetermined
backend=undetermined
snapshot_done=0
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
begin() { phase=$1; printf '\n==> %s\n' "$phase"; }
done_phase() { completed+=("$phase"); printf 'OK: %s\n' "$phase"; }
finish() {
    local rc=$?
    trap - EXIT ERR
    set +e
    if (( rc != 0 )) && [[ $phase != Finished ]]; then
        printf '\nFAILED: %s (exit %s). Fix the reported error and rerun.\n' "$phase" "$rc" >&2
        rc=1
    fi
    if (( ${#completed[@]} )); then printf 'Completed phases:\n'; printf '  %s\n' "${completed[@]}"; fi
    if (( ${#findings[@]} )); then printf 'Needs attention:\n'; printf '  %s\n' "${findings[@]}"; fi
    if [[ -n $log_pid ]]; then
        printf '\nAccess summary (requested %s, selected %s, SSH server %s)\n' "$SSH_ACCESS_MODE" "$selected" "$backend"
        if [[ -s $backup/access-findings.txt ]]; then cat -- "$backup/access-findings.txt"; fi
        if [[ -s $backup/access-result.txt ]]; then cat -- "$backup/access-result.txt"
        else echo 'Access changes did not finish. See the failed phase or pending timer below.'; fi
        if [[ -s $backup/provider-review.txt ]]; then cat -- "$backup/provider-review.txt"; fi
        if [[ -s $backup/host-changes.txt ]]; then echo 'Recorded host changes:'; cat -- "$backup/host-changes.txt"; fi
        printf 'Backup directory: %s\nLog: %s\n' "$backup" "$log"
        if (( snapshot_done )); then printf 'Configuration snapshot completed for %s.\n' "${configuration[*]}"
        else echo 'Initial configuration snapshot did not complete.'; fi
        if [[ -f /run/pcprep-vps-pending && $(< /run/pcprep-vps-pending) == "$backup" ]]; then
            printf 'Keep this session open. Confirm from a new login as printed above, or roll back now:\n'
            printf '  sudo /usr/bin/python3 %q rollback %q\n' "$backup/vps_access.py" "$backup"
            echo 'Without confirmation the ten-minute timer restores the staged access changes.'
        elif [[ -f $backup/access-recovery.txt ]]; then
            printf 'To roll back access manually from a working console, review the exact restore steps:\n  sudo cat %q\n' "$backup/access-recovery.txt"
        fi
        if [[ -s $backup/ubuntu-restore.txt ]]; then echo 'To restore the original ubuntu login settings:'; cat -- "$backup/ubuntu-restore.txt"; fi
        if [[ -s $backup/host-recovery.txt ]]; then printf 'Host configuration recovery instructions:\n  sudo cat %q\n' "$backup/host-recovery.txt"; fi
        if [[ -s $backup/unit-states.txt ]]; then printf 'Previous VM unit enablement and activity: %s/unit-states.txt\n' "$backup"; fi
        echo 'The access timer covers staged SSH and UFW changes. Use the host backups for individual settings.'
        echo 'For a whole-server rollback, including packages and file permissions, use your provider snapshot.'
        exec 1>&3 2>&4 3>&- 4>&-
        if ! wait "$log_pid"; then
            printf 'ERROR: Could not finish writing %s. Check disk space and permissions.\n' "$log" >&2
            rc=1
        fi
    fi
    exit "$rc"
}
trap finish EXIT
trap 'printf "ERROR: %s failed at line %s (exit %s).\n" "$phase" "$LINENO" "$?" >&2' ERR

print_plan
(( EUID == 0 )) || die "Run with sudo from the administrator account."
# shellcheck source=/dev/null
. /etc/os-release
[[ $ID == ubuntu && ($VERSION_ID == 24.04 || $VERSION_ID == 26.04) ]] || die "Expected Ubuntu 24.04 or 26.04."
script_dir=$(cd -- "$(dirname -- "$0")" && pwd)
admin=${SSH_ALLOWED_USER:-${SUDO_USER:-}}
if [[ ! $admin =~ ^[a-z_][a-z0-9_-]*$ ]] || ! id -- "$admin" >/dev/null || [[ $(id -u -- "$admin") == 0 ]]; then
    die "Set SSH_ALLOWED_USER to an existing non-root admin."
fi
auto_reboot=${AUTO_REBOOT:-1}
reboot_time=${AUTO_REBOOT_TIME:-03:30}
recidive=${RECIDIVE:-0}
[[ $auto_reboot =~ ^[01]$ && $recidive =~ ^[01]$ ]] || die "AUTO_REBOOT and RECIDIVE accept 0 or 1."
[[ $reboot_time =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || die "Use HH:MM for AUTO_REBOOT_TIME."
reboot_policy=false
recidive_policy=false
if [[ $auto_reboot == 1 ]]; then reboot_policy=true; fi
if [[ $recidive == 1 ]]; then recidive_policy=true; fi
for cmd in ufw nft unattended-upgrade systemctl systemd-run ss sudo \
           flock tee apt-get dpkg-query runuser systemd-detect-virt lsblk run-parts; do
    command -v "$cmd" >/dev/null || die "Missing $cmd. Run prepare_new_vps.sh and retry."
done
/usr/bin/python3 -c 'from systemd import journal' || die "Install python3-systemd."
exec 8>/run/pcprep-vps-setup.lock
flock -n 8 || die "Another VPS setup is running."
if [[ -e /run/pcprep-vps-pending ]]; then
    pending=$(< /run/pcprep-vps-pending)
    printf 'Another access change is pending. To roll it back now:\n  sudo /usr/bin/python3 %q rollback %q\n' \
        "$pending/vps_access.py" "$pending" >&2
    die "Confirm that run or let its ten-minute timer restore access."
fi
backup=$(mktemp -d "/root/vps_setup_backup_$(date +%Y%m%d_%H%M%S)_XXXXXX")
log="/var/log/${backup##*/}.log"
: > "$log"
if [[ -t 1 && -z ${NO_COLOR:-} ]]; then export PCPREP_COLOR=1; fi
exec 3>&1 4>&2
exec > >(exec tee -a "$log" 3>&- 4>&- 8>&-) 2>&1
log_pid=$!
printf 'Backup: %s\nLog: %s\n' "$backup" "$log"
host_phase() { /usr/bin/python3 -B "$script_dir/vps_host.py" "$1" "$backup" "${@:2}"; }
access() { /usr/bin/python3 -B "$script_dir/vps_access.py" "$@"; }

begin "Inspect ingress and select the SSH access mode"
SSH_CONNECTION=$(access login-connection)
export SSH_CONNECTION
port=22
configured_ports=
if command -v sshd >/dev/null; then
    [[ -d /run/sshd ]] || install -d -m 0755 /run/sshd
    if effective=$(sshd -T); then
        configured_ports=$(awk '$1 == "port" {print $2}' <<<"$effective" | sort -u)
        if [[ $configured_ports =~ ^[0-9]+$ ]]; then port=$configured_ports; fi
    fi
fi
if ! access select-mode "$port" >"$backup/access-selection" 2>"$backup/access-findings.txt"; then
    cat -- "$backup/access-findings.txt" >&2
    die "Could not inspect the access route. SSH and UFW have not been changed."
fi
read -r selected backend route <"$backup/access-selection"
cat -- "$backup/access-findings.txt"
printf 'Using %s mode with %s (requested %s, session route %s).\n' "$selected" "$backend" "$SSH_ACCESS_MODE" "$route"
if [[ $backend == openssh ]]; then
    for cmd in sshd ssh-keygen fail2ban-client; do command -v "$cmd" >/dev/null || die "Missing $cmd for OpenSSH hardening."; done
    [[ $configured_ports =~ ^[0-9]+$ ]] || die "Expected one valid OpenSSH port. Check sshd -T."
    sshd -t
fi
access preflight "$admin" "$port" --selection "$backup/access-selection"
done_phase
begin "Back up SSH and sudoers before host changes"
configuration=(/etc/sudoers.d)
if [[ -d /etc/ssh ]]; then configuration+=(/etc/ssh); fi
printf 'Copying %s to %s before hardening.\n' "${configuration[*]}" "$backup"
cp -a -- "${configuration[@]}" "$backup/"
snapshot_done=1
done_phase

begin "Configure and verify daily security updates"
printf 'Automatic reboot: %s. Window: %s server time. Remove unused kernels and dependencies.\n' "$reboot_policy" "$reboot_time"
# Keep the original ownership marker so reruns recognize earlier pcprep releases.
apt_file=/etc/apt/apt.conf.d/92pcprep-updates
cat >"$backup/updates" <<EOF
// Managed by pcprep vps_setup.sh
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
Unattended-Upgrade::Remove-Unused-Kernel-Packages "true";
Unattended-Upgrade::Remove-Unused-Dependencies "true";
Unattended-Upgrade::Automatic-Reboot "$reboot_policy";
Unattended-Upgrade::Automatic-Reboot-WithUsers "true";
Unattended-Upgrade::Automatic-Reboot-Time "$reboot_time";
Unattended-Upgrade::Origins-Pattern {
    "site=pkg.cloudflare.com,origin=cloudflared";
    "site=dl.cloudsmith.io,origin=cloudsmith/caddy/stable";
    "site=cli.github.com,origin=gh";
};
EOF
host_phase install-config "$backup/updates" "$apt_file"
if ! systemctl enable --now unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer ||
   ! /usr/bin/python3 -B "$script_dir/verify_security_updates.py" --vps-policy "$apt_file"; then
    host_phase restore-config "$apt_file"
    die "Security-update configuration or verification failed. Previous APT settings restored."
fi
if [[ -f /run/reboot-required ]]; then printf 'A system reboot is pending.\n'; fi
done_phase

start_jails() {
    fail2ban-client -t && systemctl enable --now fail2ban || return 1
    # systemd can finish before the control socket is ready.
    for _ in {1..20}; do
        if fail2ban-client ping >/dev/null 2>&1; then
            fail2ban-client reload && fail2ban-client status sshd || return 1
            if [[ $recidive == 1 ]]; then fail2ban-client status recidive || return 1; fi
            return 0
        fi
        sleep 0.25
    done
    fail2ban-client ping >&2
    return 1
}

if [[ $backend == openssh ]]; then
    begin "Configure and verify Fail2ban"
    jail=/etc/fail2ban/jail.d/90-pcprep.local
    # Scope the thresholds to the SSH jail. The recidive choice also supersedes an old jail.local.
    # Never ban loopback or Tailscale addresses (100.64.0.0/10, fd7a:115c:a1e0::/48): only your
    # own approved devices get those, and a ban could cut off SSH when it is tailnet-only.
    # 10 failures (any kind: wrong key, password or user) in 10 minutes earn a 1-hour ban.
    ignoreip_default='127.0.0.1/8 ::1 100.64.0.0/10 fd7a:115c:a1e0::/48'
    cat >"$backup/jails" <<EOF
# Managed by pcprep vps_setup.sh
[sshd]
enabled = true
backend = systemd
journalmatch = _SYSTEMD_UNIT=ssh.service + _COMM=sshd + _COMM=sshd-session + _COMM=sshd-auth
port = $port
ignoreip = ${FAIL2BAN_IGNOREIP:-$ignoreip_default}
maxretry = ${FAIL2BAN_MAXRETRY:-10}
findtime = ${FAIL2BAN_FINDTIME:-600}
bantime = ${FAIL2BAN_BANTIME:-3600}

[recidive]
enabled = $recidive_policy
EOF
    if [[ $recidive == 1 ]]; then
        cat >>"$backup/jails" <<EOF
backend = polling
logpath = /var/log/fail2ban.log
banaction = %(banaction_allports)s
ignoreip = ${FAIL2BAN_IGNOREIP:-$ignoreip_default}
maxretry = ${FAIL2BAN_RECIDIVE_MAXRETRY:-5}
findtime = ${FAIL2BAN_RECIDIVE_FINDTIME:-86400}
bantime = ${FAIL2BAN_RECIDIVE_BANTIME:-604800}
EOF
        [[ -e /var/log/fail2ban.log ]] || install -m 0640 /dev/null /var/log/fail2ban.log
    fi
    host_phase install-config "$backup/jails" "$jail"
    if ! start_jails; then
        host_phase restore-config "$jail"
        systemctl restart fail2ban || die "Previous jail file restored, but Fail2ban failed to restart."
        die "Fail2ban failed validation. Previous settings restored."
    fi
    done_phase
else
    echo 'Native Tailscale SSH handles login. Skipping the OpenSSH Fail2ban jail.'
fi

begin "Install audit and integrity prerequisites"
installed() {
    local state rc
    if state=$(dpkg-query -W -f='${Status}' "$1"); then
        [[ $state == 'install ok installed' ]]
    else
        rc=$?
        [[ $rc == 1 ]] || die "dpkg-query failed for $1 (exit $rc)."
        return 1
    fi
}
packages=(auditd audispd-plugins debsums)
if ! installed systemd-cron; then packages+=(cron); fi
missing=()
for pkg in "${packages[@]}"; do
    if installed "$pkg"; then printf 'Already installed: %s\n' "$pkg"; else missing+=("$pkg"); fi
done
if (( ${#missing[@]} )); then
    printf 'Installing: %s\n' "${missing[*]}"
    DEBIAN_FRONTEND=noninteractive apt-get --no-remove --no-install-recommends -y install "${missing[@]}"
    for pkg in "${missing[@]}"; do installed "$pkg" || die "Package $pkg did not finish installing."; done
    printf 'Installed packages: %s\n' "${missing[*]}" >>"$backup/host-changes.txt"
fi
done_phase

begin "Disable unused VM services"
host_phase services
done_phase
begin "Apply and verify kernel settings"
host_phase sysctl
done_phase
begin "Check SSH directory and key permissions"
host_phase ssh-permissions "$admin"
done_phase
begin "Install and verify persistent and live audit rules"
if [[ $backend == native ]]; then host_phase audit "$admin"; else host_phase audit "$admin" "$port"; fi
done_phase
begin "Schedule and run package checksum verification"
host_phase integrity
done_phase

begin "Install the guard against being locked out"
/usr/bin/python3 -B "$script_dir/vps_ssh_guard.py" install
done_phase

# Run last: package checks must not consume the ten-minute confirmation window.
begin "Verify or stage access in $selected mode"
if [[ $backend == native ]]; then
    current=$(access select-mode "$port")
    [[ $current == "$(<"$backup/access-selection")" ]] || die "Access changed since preflight. Inspect the new findings."
    echo 'Verified native Tailscale SSH. Kept OpenSSH, UFW and provider logins as configured.' | tee "$backup/access-result.txt"
    if [[ $selected == direct ]]; then findings+=("Review the public exposure listed above. Administration uses native Tailscale SSH."); fi
else
    access stage "$backup" "$admin"
fi
if ! host_phase verify-sysctl; then
    if [[ -e /run/pcprep-vps-pending ]]; then access rollback "$backup"; fi
    die "Kernel settings changed during firewall activation. Review the reported control."
fi
done_phase
# With the firewall on, so that what it blocks does not count.
begin "Report network exposure and failed systemd units"
report_args=(report)
if [[ $backend == native ]]; then report_args+=(--native-ssh); fi
if /usr/bin/python3 -B "$script_dir/vps_audit.py" "${report_args[@]}"; then
    :
else
    rc=$?
    [[ $rc == 2 ]] || die "Exposure report could not finish (exit $rc)."
    findings+=("Resolve the critical exposure findings printed above.")
fi
failed_units=$(systemctl --failed --no-legend --plain --no-pager)
if [[ -n $failed_units ]]; then
    printf 'WARNING: systemd reports failed units:\n%s\n' "$failed_units"
    findings+=("Inspect the failed systemd units printed above.")
else
    printf 'No failed systemd units.\n'
fi
done_phase

phase=Finished
# vpsman looks for this, to know that pcprep prepared the server.
install -d -m 0755 /etc/pcprep
printf '{"hardened_at": "%s", "pcprep": "%s"}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    "$(git -c safe.directory='*' -C "$script_dir" rev-parse --short HEAD 2>/dev/null || echo unknown)" >/etc/pcprep/prepared.json
chmod 0644 /etc/pcprep/prepared.json
if [[ -e /run/pcprep-vps-pending ]]; then
    printf 'PENDING: keep this session open. Confirm from a new SSH login using the command above.\n'
else
    printf 'Access verified in %s mode. No access change is pending.\n' "$selected"
fi
if (( ${#findings[@]} )); then exit 2; fi
printf 'VPS hardening phases finished.\n'
