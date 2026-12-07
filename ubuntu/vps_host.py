"""Host hardening phases used by vps_harden.sh on Ubuntu 24.04 and 26.04."""
from fnmatch import fnmatchcase
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import struct
import subprocess
import sys
import time

from vps_access import approved_users, authorized_key_paths, connection_config, run, write


MARKER = "# Managed by pcprep vps_harden.sh"
PROC_SYS = Path("/proc/sys")
SYSCTL = Path("/etc/sysctl.d/99-zz-pcprep-vps.conf")
AUDIT = Path("/etc/audit/rules.d/50-pcprep-vps.rules")
DEBSUMS = Path("/etc/default/debsums")


def recovery_note(backup, line):
    with (backup / "host-recovery.txt").open("a") as notes:
        print(line, file=notes)


def record_change(backup, message):
    print(message)
    with (backup / "host-changes.txt").open("a") as summary:
        print(message, file=summary)


def install_config(backup, dest, data, *, package_file=False, mode=0o644):
    """Snapshot the original even on a rerun so a failed verification can restore it."""
    if dest.is_symlink():
        raise ValueError(f"Refusing to replace symlink {dest}.")
    if dest.exists():
        old = dest.read_text()
        if not package_file and old.splitlines()[:1] != data.splitlines()[:1]:
            raise ValueError(f"Operator-owned file at {dest}. Review it before rerunning.")
        original = backup / (dest.name + ".before")
        shutil.copy2(dest, original)
        print(f"Backed up {dest} to {original}.")
        stat = dest.stat()
        if old == data and stat.st_mode & 0o777 == mode and stat.st_uid == os.geteuid():
            print(f"Already configured: {dest}")
            return
        undo = ["sudo", "cp", "-p", "--", str(original), str(dest)]
    else:
        undo = ["sudo", "rm", "--", str(dest)]
    recovery_note(backup, f"To restore the previous configuration of {dest}:\n  {shlex.join(undo)}")
    write(dest, data, mode)
    record_change(backup, f"Installed {dest}")


def restore_config(backup, dest):
    old = backup / (dest.name + ".before")
    if old.exists():
        write(dest, old.read_text(), old.stat().st_mode & 0o777)
    else:
        dest.unlink(missing_ok=True)
    record_change(backup, f"Restored previous configuration for {dest}.")


def unit_state(unit):
    result = subprocess.run(["systemctl", "show", "-p", "LoadState,ActiveState,UnitFileState,Job", unit],
                            stdout=subprocess.PIPE, text=True)
    state = dict(line.split("=", 1) for line in result.stdout.splitlines())
    if result.returncode and not (result.returncode == 4 and state.get("LoadState") == "not-found"):
        result.check_returncode()
    return state


def multipath_reason():
    """Return a reason to keep the service unless all visible disks are single-path."""
    types = run("lsblk", "--list", "--noheadings", "--output", "TYPE", capture=True).split()
    if "mpath" in types or "disk" not in types:
        return "multipath storage is present or no complete disk is visible"
    if any("mpath-" in path.read_text() for path in Path("/sys/class/block").glob("dm-*/dm/uuid")):
        return "the kernel has a multipath device"
    if shutil.which("multipath"):
        maps = subprocess.run(["multipath", "-ll"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, check=True).stdout.strip()
        if maps:
            return f"multipath reports configured paths or a diagnostic: {maps}"
    return ""


def services(backup):
    groups = [("ModemManager.service",), ("udisks2.service",),
              ("fwupd-refresh.timer", "fwupd-refresh.service", "fwupd.service"),
              ("multipathd.socket", "multipathd.service")]
    keep = set(os.environ.get("VPS_KEEP_UNITS", "").split())
    unknown = keep.difference(unit for group in groups for unit in group)
    if unknown:
        raise ValueError("Unrecognized VPS_KEEP_UNITS: " + ", ".join(sorted(unknown)))
    print("Keeping atd because the base setup installs at for scheduled jobs.")
    vm = subprocess.run(["systemd-detect-virt", "--vm"], text=True, stdout=subprocess.PIPE)
    if vm.returncode == 1 and vm.stdout.strip() == "none":
        print("SKIP hardware services: this host was not identified as a virtual machine.")
        return
    vm.check_returncode()
    for group in groups:
        if keep.intersection(group):
            print(f"SKIP {' '.join(group)}: retained by VPS_KEEP_UNITS.")
            continue
        states = {unit: unit_state(unit) for unit in group}
        with (backup / "unit-states.txt").open("a") as saved:
            for unit, state in states.items():
                print(unit, state, file=saved)
        present = []
        for unit, state in states.items():
            if state["LoadState"] == "not-found":
                print(f"SKIP {unit}: not installed.")
            elif state["LoadState"] == "masked" and state["ActiveState"] == "inactive" and state["UnitFileState"] == "masked":
                print(f"Already stopped and masked: {unit}")
            elif state["LoadState"] in ("loaded", "masked"):
                present.append(unit)
            else:
                raise ValueError(f"Cannot inspect {unit}: {state}")
        if not present:
            continue
        if "multipathd.service" in group:
            try:
                reason = multipath_reason()
            except (OSError, subprocess.CalledProcessError) as exc:
                reason = f"disk topology could not be verified ({exc})"
            if reason:
                print(f"SKIP multipathd and its socket: {reason}.")
                continue
        print(f"Stopping and masking {' '.join(present)} on this {vm.stdout.strip()} VM.")
        for unit in present:
            state = states[unit]
            recovery_note(backup, f"{unit} was {state['UnitFileState']} and {state['ActiveState']}. "
                          f"To remove the new mask: sudo systemctl unmask {unit}. "
                          "Restore enablement and activity according to unit-states.txt.")
            if states[unit]["UnitFileState"] in ("enabled", "enabled-runtime"):
                run("systemctl", "disable", unit)
        run("systemctl", "mask", "--now", *present)
        for unit in present:
            state = unit_state(unit)
            if state["ActiveState"] == "failed":
                # A timer fails when the service it starts is masked under it.
                run("systemctl", "reset-failed", unit)
                state = unit_state(unit)
            if state["UnitFileState"] != "masked" or state["ActiveState"] != "inactive":
                raise ValueError(f"{unit} did not stop and mask: {state}")
            record_change(backup, f"Stopped and masked {unit}.")


def sysctl_policy(proc):
    settings = {"kernel/kptr_restrict": "2", "kernel/dmesg_restrict": "1",
                "fs/protected_fifos": "2", "fs/protected_regular": "2",
                "net/ipv4/icmp_echo_ignore_broadcasts": "1", "net/ipv4/tcp_syncookies": "1",
                "net/ipv4/conf/*/log_martians": "1"}
    handler = (proc / "kernel/core_pattern").read_text().split()
    if handler and handler[0] == "|/usr/share/apport/apport":
        print("SKIP fs/suid_dumpable: the active Apport crash handler sets this value on startup.")
    else:
        settings["fs/suid_dumpable"] = "0"
    families = ["ipv4"]
    if (proc / "net/ipv6/conf/all").is_dir():
        families.append("ipv6")
    else:
        print("SKIP IPv6 settings: the kernel has no IPv6 interface controls.")
    routing = (proc / "net/ipv4/ip_forward").read_text().strip() != "0"
    for family in families:
        settings[f"net/{family}/conf/*/accept_source_route"] = "0"
        routing |= any(p.read_text().strip() != "0" for p in proc.glob(f"net/{family}/conf/*/forwarding"))
    if routing or shutil.which("docker") or shutil.which("dockerd"):
        print("SKIP redirect settings: IP forwarding is enabled or Docker is installed.")
    else:
        settings["net/ipv4/conf/*/send_redirects"] = "0"
        settings["net/ipv4/conf/*/secure_redirects"] = "0"
        for family in families:
            settings[f"net/{family}/conf/*/accept_redirects"] = "0"
    return settings


def ufw_controls():
    # UFW sources this package-owned shell config before applying IPT_SYSCTL
    # on activation and reload. Respect an operator's alternate file or opt-out.
    name = run("/bin/sh", "-ec", '. /etc/default/ufw\nprintf "%s" "${IPT_SYSCTL:-}"', capture=True)
    if not name:
        return {}
    path = Path(name)
    if not path.is_absolute():
        raise ValueError(f"Review the relative IPT_SYSCTL path {name!r} in /etc/default/ufw.")
    if not path.exists():
        print(f"SKIP UFW sysctl file {name}: file is absent.")
        return {}
    settings = {}
    for line in path.read_text().splitlines():
        line = re.split(r"[#;]", line, maxsplit=1)[0].strip()
        if line:
            key, value = (part.strip() for part in line.split("=", 1))
            key = key.lstrip("-")
            # sysctl permits slash notation for dotted interface names.
            if "." in key.partition("/")[0]:
                key = key.translate(str.maketrans("./", "/."))
            settings[key] = value
    return settings


def sysctls(backup, verify_only=False):
    ufw = ufw_controls()
    lines = [MARKER]
    previous = {}
    for pattern, value in sysctl_policy(PROC_SYS).items():
        shared = {k: v for k, v in ufw.items() if fnmatchcase(k, pattern) or fnmatchcase(pattern, k)}
        conflicts = [f"{k}={v}" for k, v in shared.items() if v != value]
        if conflicts:
            print(f"SKIP {pattern}: retaining UFW policy {', '.join(conflicts)}.")
            continue
        if any(k != pattern and any(c in k for c in "*?[") for k in shared):
            print(f"SKIP {pattern}: retaining overlapping UFW wildcard {', '.join(shared)}.")
            continue
        if not verify_only:
            print(f"Checking {pattern} = {value}")
            if shared:
                print("  UFW owns: " + ", ".join(shared))
            if pattern not in shared:
                lines.append(f"{pattern} = {value}")
                # An explicit exclusion keeps systemd-sysctl's glob from
                # assigning the same interface key as UFW at boot.
                lines.extend(f"-{k}" for k in shared)
        paths = sorted(PROC_SYS.glob(pattern))
        if not paths:
            raise ValueError(f"Kernel does not provide required sysctl {pattern}.")
        for path in paths:
            key = path.relative_to(PROC_SYS).as_posix()
            if not verify_only and any(fnmatchcase(key, k) for k in shared):
                continue
            previous[path] = (path.read_text().strip(), value)
    if verify_only:
        drift = [f"{path} is {actual}, expected {expected}" for path, (actual, expected) in previous.items()
                 if actual != expected]
        if drift:
            raise ValueError("Kernel settings differ after UFW activation: " + ", ".join(drift))
        print(f"Verified {len(previous)} live kernel settings after the access phase.")
        return
    # Slash notation also handles interface names containing dots. The boot-time
    # globs cover future interfaces. Never replay unrelated site sysctl files.
    install_config(backup, SYSCTL, "\n".join([*lines, ""]))
    originals = [f"{path.relative_to(PROC_SYS).as_posix()} = {old}"
                 for path, (old, value) in previous.items() if old != value]
    if originals:
        original = backup / "sysctl-live.before"
        write(original, "\n".join(originals) + "\n")
        recovery_note(backup, f"To restore the previous live kernel values:\n  sudo sysctl -p {shlex.quote(str(original))}")
    changed = []
    try:
        for path, (old, value) in previous.items():
            if old != value:
                path.write_text(value + "\n")
                changed.append(path)
            if path.read_text().strip() != value:
                raise ValueError(f"Kernel did not accept {path} = {value}.")
    except (OSError, ValueError):
        for path in reversed(changed):
            try:
                path.write_text(previous[path][0] + "\n")
            except OSError as exc:
                print(f"ERROR restoring {path}: {exc}", file=sys.stderr)
        restore_config(backup, SYSCTL)
        raise
    print(f"Verified {len(previous)} live kernel settings ({len(changed)} changed).")
    if changed:
        record_change(backup, f"Applied {len(changed)} live kernel settings.")


def ssh_accounts(admin):
    named = set(approved_users(admin))
    return [a for a in pwd.getpwall() if a.pw_name in named or a.pw_uid == 0 or
            (1000 <= a.pw_uid < 65534 and Path(a.pw_shell).name not in ("false", "nologin"))]


def ssh_permissions(admin):
    helper = Path(__file__).with_name("ssh_perms.sh")
    for account in ssh_accounts(admin):
        folder = Path(account.pw_dir) / ".ssh"
        if not folder.exists() and not folder.is_symlink():
            print(f"SKIP {account.pw_name}: {folder} does not exist.")
            continue
        # Open the trusted script before dropping privilege: the checkout may
        # be in the admin's private home. Never run a user's shell startup files.
        with helper.open("rb") as script:
            subprocess.run(["runuser", "-u", account.pw_name, "--", "env", "-i",
                            "PATH=/usr/bin:/bin", f"HOME={account.pw_dir}",
                            "/bin/bash", "-s"], stdin=script, check=True)


def audit_rules(admin, port=None):
    watches = {"/etc/passwd": "identity", "/etc/shadow": "identity", "/etc/group": "identity",
               "/etc/sudoers": "sudoers", "/etc/sudoers.d": "sudoers", "/etc/ssh/sshd_config": "sshd",
               "/etc/ssh/sshd_config.d": "sshd", "/etc/cron.d": "cron", "/var/spool/cron": "cron",
               "/etc/systemd/system": "systemd", "/etc/ld.so.preload": "preload", "/etc/pam.d": "pam"}
    accounts = ssh_accounts(admin)
    directories = {Path(a.pw_dir) / ".ssh" for a in accounts}
    keys = {p for a in accounts if port for p in authorized_key_paths(a, connection_config(a.pw_name, port))
            if not any(p.is_relative_to(d) for d in directories)}
    optional = {"/etc/ld.so.preload"}
    if port is None:
        optional.update(("/etc/ssh/sshd_config", "/etc/ssh/sshd_config.d"))
    for path in sorted(directories | keys):
        watches.setdefault(str(path), "ssh_keys")
        optional.add(str(path))
    rules = []
    for name, key in watches.items():
        path = Path(name)
        if not path.exists() and name not in optional:
            raise ValueError(f"Required audit path {path} is missing.")
        if not path.exists() or path.is_symlink():
            print(f"SKIP audit watch {path}: path absent or a symlink.")
            continue
        if not re.fullmatch(r"/[\w./@+-]+", name) or ".." in path.parts:
            raise ValueError(f"Cannot safely represent {name!r} in audit.rules.")
        rules.append(f"-w {name} -p wa -k {key}")
    arch = struct.calcsize("P") * 8
    rules.append(f"-a always,exit -F arch=b{arch} -S init_module,finit_module,delete_module -k kernel_modules")
    return rules


def audit_coverage(lines):
    """Compare unfiltered watches/syscalls, ignoring key labels, permission and syscall order."""
    covered = set()
    for line in lines:
        fields = shlex.split(line, comments=True)
        options = list(zip(fields[::2], fields[1::2]))
        options = [(k, v) for k, v in options if k != "-k" and not (k == "-F" and v.startswith("key="))]
        args = dict(options)
        if "-w" in args and set(args) <= {"-w", "-p"}:
            covered.update(("watch", os.path.normpath(args["-w"]), p) for p in args.get("-p", "rwxa"))
        elif (args.get("-a") in ("always,exit", "exit,always") and set(args) == {"-a", "-F", "-S"}
              and [v for k, v in options if k == "-F"] == [args["-F"]] and args["-F"].startswith("arch=")):
            covered.update(("syscall", args["-F"], call)
                           for k, v in options if k == "-S" for call in v.split(","))
    return covered


def missing_audit_rules(wanted, lines):
    covered = audit_coverage(lines)
    return [rule for rule in wanted if not audit_coverage([rule]) <= covered]


def ready_audit_daemon():
    state = unit_state("auditd.service")
    if state["UnitFileState"] != "enabled":
        run("systemctl", "enable", "auditd.service")
    if state["ActiveState"] != "active":
        run("systemctl", "start", "auditd.service")
    run("systemctl", "is-active", "--quiet", "auditd.service")
    run("systemctl", "is-enabled", "--quiet", "auditd.service")
    # On 26.04 auditd Wants a separate oneshot loader. Starting an already
    # active auditd can launch that loader again and clear the kernel rules.
    # Also wait for any job queued by package installation or a genuine start.
    for _ in range(120):
        loader = unit_state("audit-rules.service")
        if loader["LoadState"] == "not-found":  # 24.04 loads rules with auditd
            return
        if loader["LoadState"] != "loaded" or loader["ActiveState"] == "failed":
            raise ValueError(f"Audit rule loader unavailable: {loader}. Inspect journalctl -u audit-rules.service.")
        if not loader["Job"] and loader["ActiveState"] in ("inactive", "active"):
            return
        time.sleep(0.25)
    raise ValueError("Timed out waiting for audit-rules.service to finish loading the distribution rules.")


def audit(backup, admin, port=None):
    ready_audit_daemon()
    status = dict(line.split()[:2] for line in run("auditctl", "-s", capture=True).splitlines() if line.strip())
    if status.get("enabled") not in ("1", "2") or int(status.get("pid", 0)) <= 0:
        raise ValueError("The kernel audit subsystem or its logging daemon is disabled.")
    wanted = audit_rules(admin, port)
    other = [line for path in sorted(AUDIT.parent.glob("*.rules")) if path != AUDIT
             for line in path.read_text().splitlines()]
    owned = missing_audit_rules(wanted, other)
    install_config(backup, AUDIT, "\n".join([MARKER, *owned, ""]), mode=0o640)
    compiled = AUDIT.parent.parent / "audit.rules"
    active = run("auditctl", "-l", capture=True).splitlines()
    missing = missing_audit_rules(wanted, active)
    if status["enabled"] == "2" and (missing or not compiled.exists() or
                                     missing_audit_rules(wanted, compiled.read_text().splitlines())):
        raise ValueError(f"Audit is immutable. Rules are staged in {AUDIT}. Reboot in your maintenance "
                         "window, then rerun to verify them.")
    # Compile the distribution's files for boot. Loading the whole set into
    # the live kernel would execute other files' -D or -e 2 directives.
    run("augenrules")
    persistent = compiled.read_text().splitlines()
    if missing_audit_rules(wanted, persistent):
        raise ValueError(f"Compiled rules in {compiled} do not cover the requested watches and syscalls.")
    if any(line.split()[:2] in (["-a", "never,task"], ["-a", "task,never"])
           for line in [*active, *persistent]):
        raise ValueError("An operator audit rule suppresses task auditing. Review the never,task policy.")
    needed = audit_coverage(wanted) - audit_coverage(active)
    for rule in persistent:
        coverage = audit_coverage([rule])
        if needed & coverage:
            print(f"Adding live audit rule: {rule}")
            run("auditctl", *shlex.split(rule, comments=True))
            needed -= coverage
    remaining = missing_audit_rules(wanted, run("auditctl", "-l", capture=True).splitlines())
    if remaining:
        raise ValueError("Missing live audit rules: " + "; ".join(remaining))
    print(f"Verified {len(wanted)} audit rules on disk and in the kernel "
          f"({len(wanted) - len(owned)} supplied by other rules files).")


def integrity(backup):
    # Reuse debsums' packaged run-parts job. Preserve a more frequent daily check
    # and every unrelated line in its package-owned POSIX configuration file.
    config = DEBSUMS.read_text()
    schedule = re.compile(r"""(?m)^([ \t]*CRON_CHECK=)(['"]?)(never|monthly|weekly|daily)\2([ \t]*(?:#.*)?)$""")
    matches = list(schedule.finditer(config))
    if len(matches) != 1 or len(re.findall(r"(?m)^[ \t]*(?:export[ \t]+)?CRON_CHECK=", config)) != 1:
        raise ValueError(f"Review the custom CRON_CHECK setting in {DEBSUMS}.")
    frequency = "daily" if matches[0][3] == "daily" else "weekly"
    jobs = f"/etc/cron.{frequency}"
    if f"{jobs}/debsums" not in run("run-parts", "--test", jobs, capture=True).splitlines():
        raise ValueError(f"The packaged debsums job is missing or disabled in {jobs}.")
    updated = schedule.sub(lambda m: f"{m[1]}{m[2]}{frequency}{m[2]}{m[4]}", config)
    install_config(backup, DEBSUMS, updated, package_file=True, mode=DEBSUMS.stat().st_mode & 0o777)
    timer = f"cron-{frequency}.timer"
    if unit_state(timer)["LoadState"] == "loaded":  # systemd-cron
        run("systemctl", "start", timer)
        scheduler = timer
    else:
        scheduler = "cron.service"
        run("systemctl", "enable", "--now", scheduler)
    run("systemctl", "is-enabled", "--quiet", scheduler)
    run("systemctl", "is-active", "--quiet", scheduler)
    print(f"Verified the {frequency} debsums job via {scheduler}. Running the initial checksum scan.")
    run("debsums", "-s")
    print("Package checksum scan passed.")


def main():
    action, directory, *args = sys.argv[1:]
    backup = Path(directory)
    if action == "install-config":
        install_config(backup, Path(args[1]), Path(args[0]).read_text())
    elif action == "restore-config":
        restore_config(backup, Path(args[0]))
    elif action == "services":
        services(backup)
    elif action == "sysctl":
        sysctls(backup)
    elif action == "verify-sysctl":
        sysctls(backup, verify_only=True)
    elif action == "ssh-permissions":
        ssh_permissions(*args)
    elif action == "audit":
        audit(backup, *args)
    elif action == "integrity":
        integrity(backup)
    else:
        raise ValueError(f"Unknown hardening phase {action}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"ERROR: {exc}")
