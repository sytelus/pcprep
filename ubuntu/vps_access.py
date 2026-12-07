#!/usr/bin/python3
"""Protect access while vps_harden.sh changes Ubuntu's OpenSSH configuration.

The hardener calls preflight before host changes and stage as its last phase.
Stage snapshots the files it will change and arms a one-time, ten-minute
systemd rollback before applying them. Keep the original login open. From a
new OpenSSH login as the selected admin, run the confirm command printed by
stage, using the recovery copy of this helper in /root/vps_setup_backup_*.
A run with no staged access changes needs no timer. Confirmation or a verified
rerun can disable the eligible ubuntu account. Earlier host phases have their own
backups and are outside this transaction. See docs/VPS.md for access modes.
"""
import argparse
from datetime import date, timedelta
import fnmatch
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

SSH = Path("/etc/ssh/sshd_config")
DROP = SSH.parent / "sshd_config.d/00-00-pcprep.conf"
USERS = DROP.with_name("00-pcprep-users.conf")
PENDING = Path("/run/pcprep-vps-pending")
UNCONFIRMED = Path("/var/lib/pcprep/access-unconfirmed")  # the same across a restart, for vps_ssh_guard.py
UFW = [Path("/etc/default/ufw"), Path("/etc/ufw/ufw.conf"),
       Path("/etc/ufw/user.rules"), Path("/etc/ufw/user6.rules")]
TAG = "pcprep SSH"
JAIL = Path("/etc/fail2ban/jail.d/90-pcprep.local")
CLOUD_SUDOERS = Path("/etc/sudoers.d/90-cloud-init-users")
# A single-user Match block, as add_user.sh writes for each account it creates.
MATCH_USER = re.compile(r"(?im)^[ \t]*Match[ \t]+User[ \t]+([a-z_][a-z0-9_-]*)[ \t]*(?:#.*)?$")
# The first line marks files pcprep owns. Older releases wrote it from
# vps_setup.sh, which vps_harden.sh replaced; keep the text unchanged so reruns
# still recognize and update files written by those releases.
# OpenSSH already chooses modern ciphers and key exchange, and from 10.x (Ubuntu
# 26.04) slows repeat offenders with PerSourcePenalties; fail2ban covers 24.04.
# On top of key-only login, the policy:
# - blocks agent forwarding, so root on this server (or an agent with sudo)
#   can't use the SSH keys on your computer;
# - disables tunnel devices and public reverse binds, while retaining the
#   operator's TCP and Unix-socket forwarding policy for Remote-SSH;
# - allows 3 key attempts per connection and 30 seconds to log in;
# - closes sessions whose client stops answering for 15 minutes;
# - logs the fingerprint of the key used for each login (LogLevel VERBOSE),
#   which tells apart accounts that share keys.
POLICY = """# Managed by pcprep vps_setup.sh
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PubkeyAuthentication yes
AuthenticationMethods publickey
X11Forwarding no
AllowAgentForwarding no
PermitTunnel no
GatewayPorts no
MaxAuthTries 3
MaxStartups 10:30:60
LoginGraceTime 30
ClientAliveInterval 300
ClientAliveCountMax 3
LogLevel VERBOSE
"""


def run(*args, capture=False):
    return subprocess.run(args, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def active(unit):
    result = subprocess.run(["systemctl", "is-active", "--quiet", unit])
    if result.returncode not in (0, 3, 4):  # inactive or unknown unit
        result.check_returncode()
    return result.returncode == 0


def read(path):
    return path.read_text() if path.exists() else ""


def write(path, data, mode=0o600):
    # Stage beside the destination for atomic replacement. Never follow a
    # site-specific symlink or overwrite another tool's dedicated snippet.
    if path.is_symlink():
        raise ValueError(f"Refusing to replace symlink {path}")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data.encode())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.chmod(mode)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def values(config, key):
    return [v for line in config.splitlines() if line.startswith(key + " ")
            for v in line.split()[1:]]


def admin_covered(entries, admin):
    # Retain user@host restrictions and glob patterns verbatim in their file.
    # Never turn a restricted grant into an unrestricted one.
    patterns = [entry.partition("@")[0] for entry in entries]
    if any(p.startswith("!") and fnmatch.fnmatchcase(admin, p[1:]) for p in patterns):
        raise ValueError(f"A negated AllowUsers entry restricts {admin}. Review the existing allowlist.")
    return any(fnmatch.fnmatchcase(admin, p) for p in patterns)


def match_users(texts):
    """Accounts that have their own single-user Match block in sshd_config."""
    names = []
    for text in texts:
        for name in MATCH_USER.findall(text):
            if name not in names:
                names.append(name)
    return names


def local_user(name):
    try:
        return pwd.getpwnam(name)
    except KeyError:
        return None


def approved_users(admin):
    """The admin, then every existing non-root account with its own Match block.
    Accounts created without add_user.sh need a Match block or AllowUsers entry."""
    files = [SSH, *sorted(SSH.parent.glob("sshd_config.d/*.conf"))]
    users = [admin]
    for name in match_users(read(path) for path in files):
        entry = local_user(name)
        if entry and entry.pw_uid != 0 and name not in users:
            users.append(name)
    return users


def connection_config(user, port):
    fields = os.environ.get("SSH_CONNECTION", "").split()
    client, local = (fields[0], fields[2]) if len(fields) == 4 else ("127.0.0.1", "127.0.0.1")
    return run("sshd", "-T", "-C", f"user={user},host={client},addr={client},laddr={local},lport={port}",
               capture=True)


def authorized_key_paths(account, config):
    tokens = {"%h": account.pw_dir, "%u": account.pw_name, "%U": str(account.pw_uid), "%%": "%"}
    for name in values(config, "authorizedkeysfile"):
        if name != "none":
            yield Path(account.pw_dir) / re.sub(r"%[huU%]", lambda m: tokens[m[0]], name)


def check_admin_key(admin, port):
    account = pwd.getpwnam(admin)
    if account.pw_uid == 0:
        raise ValueError("SSH_ALLOWED_USER must name a non-root administrator.")
    paths = authorized_key_paths(account, connection_config(admin, port))
    for path in paths:
        if path.is_file():
            with path.open("rb") as keys:
                for line in keys:
                    if line.lstrip().startswith(b"#") or not re.search(rb"(?:^|\s)(?:ssh-|ecdsa-|sk-)\S+\s+", line):
                        continue
                    # Parsing individual public lines also rejects a private key
                    # accidentally named as an AuthorizedKeysFile.
                    result = subprocess.run(["ssh-keygen", "-lf", "-"], input=line, stdout=subprocess.DEVNULL)
                    if result.returncode == 0:
                        print(f"Verified a public key for {admin} in {path}.")
                        return
            print(f"No usable public key in {path}.", file=sys.stderr)
    raise ValueError(f"No verified SSH key for {admin}. Add your public key to this account's "
                     f"AuthorizedKeysFile (normally ssh-copy-id {admin}@<server>), test a new login and rerun.")


def provider_users(keep):
    """Separate ubuntu from other cloud-init logins that merit a manual review."""
    names = {"ubuntu"}
    for line in read(CLOUD_SUDOERS).splitlines():
        match = re.match(r"\s*([a-z_][a-z0-9_-]*)\s+ALL\s*=", line)
        if match:
            names.add(match[1])
    eligible = sorted(name for name in names - set(keep)
                      if (entry := local_user(name)) and entry.pw_uid >= 1000)
    return [n for n in eligible if n == "ubuntu"], [n for n in eligible if n != "ubuntu"]


def list_provider_users(admin, folder=None):
    selected, review = provider_users([*approved_users(admin), os.environ.get("SUDO_USER", "")])
    report = ("Eligible ubuntu login: " + (", ".join(selected) or "none") +
              "\nOther cloud-init logins to review manually: " + (", ".join(review) or "none found"))
    print(report)
    if folder is not None:
        write(folder / "provider-review.txt", report + "\n")
    return selected, review


def disable_provider_users(names, folder):
    # Also enforce the ubuntu-only policy for names from an older state file.
    if "ubuntu" not in names:
        return "No provider login changed."
    fields = run("getent", "shadow", "ubuntu", capture=True).strip().split(":")
    if len(fields) != 9 or fields[0] != "ubuntu":
        raise ValueError("Cannot verify ubuntu's original lock and expiry settings.")
    shell = pwd.getpwnam("ubuntu").pw_shell
    locked = fields[1].startswith(("!", "*"))
    if locked and fields[7] == "1" and shell == "/usr/sbin/nologin":
        return "The ubuntu login was already disabled."
    expiry = (date(1970, 1, 1) + timedelta(days=int(fields[7]))).isoformat() if fields[7] else ""
    unlock = [] if locked else (["--unlock"] if fields[1] else ["--password", ""])
    undo = ["sudo", "usermod", *unlock, "--expiredate", expiry, "--shell", shell, "ubuntu"]
    # Save only the inverse command, never a password hash.
    write(folder / "ubuntu-restore.txt", shlex.join(undo) + "\n")
    print(f"Saved ubuntu's previous login settings. To restore them:\n  {shlex.join(undo)}", flush=True)
    run("usermod", *([] if locked else ["--lock"]), "--expiredate", "1", "--shell", "/usr/sbin/nologin", "ubuntu")
    return "Disabled the ubuntu login and retained its home."


def port_number(text):
    if not re.fullmatch(r"[1-9][0-9]{0,4}", text) or int(text) > 65535:
        raise ValueError(f"Invalid TCP port: {text}")
    return text


def access_mode():
    mode = os.environ.get("SSH_ACCESS_MODE", "auto")
    if mode not in ("auto", "preserve", "tailscale", "direct"):
        raise ValueError("SSH_ACCESS_MODE must be auto, preserve, tailscale or direct.")
    return mode


def detect_access(port, helper=None, connection=None):
    helper = helper or Path(__file__).with_name("enable_ssh.sh")
    env = os.environ.copy()
    if connection is not None:
        env["SSH_CONNECTION"] = connection
    result = subprocess.run(["bash", str(helper), "--detect-access", port], env=env,
                            check=True, text=True, stdout=subprocess.PIPE)
    fields = result.stdout.split()
    if (len(fields) != 3 or fields[0] not in ("direct", "tailscale") or
        fields[1] not in ("openssh", "native") or fields[2] not in ("direct", "tailnet", "unknown", "no-tailnet")):
        raise ValueError("Invalid access detection result. No firewall plan was applied.")
    return tuple(fields)


def selected_access(port):
    mode = access_mode()
    if mode == "auto":
        return detect_access(port)
    return mode, "openssh", "explicit"


def check_access_route(mode, old, new, route="explicit"):
    if not active("ssh.socket") and not active("ssh.service"):
        raise ValueError("OpenSSH is stopped. An active ssh.service or ssh.socket is required. "
                         "Tailscale's built-in SSH server is managed separately.")
    if mode != "direct" and old != new:
        raise ValueError("SSH_PORT migration requires SSH_ACCESS_MODE=direct. "
                         "Keep the current port to preserve your firewall.")
    if mode == "tailscale" and route == "explicit":
        run("bash", str(Path(__file__).with_name("enable_ssh.sh")), "--check-tailscale", old)


def managed_ssh_policy(port):
    if DROP.is_symlink():
        raise ValueError(f"Refusing to replace symlink {DROP}.")
    if not DROP.exists():
        return ""
    owned = read(DROP)
    marker, *directives = POLICY.splitlines()
    if not owned.startswith(marker + "\n"):
        raise ValueError(f"Existing operator configuration at {DROP}.")
    # Older pcprep versions emitted a subset of today's directives. Anything
    # else, including a ListenAddress binding or tighter limit, belongs to the operator.
    expected = {*directives, f"Port {port}"}
    for line in owned.splitlines()[1:]:
        directive = line.partition("#")[0].strip()
        if directive and directive not in expected:
            raise ValueError(f"Local SSH setting {directive.split()[0]} in {DROP}. "
                             "Keeping the file intact. Review the customization before hardening.")
    return owned


def ufw_policy():
    """Read the active incoming default or UFW's saved default when inactive."""
    status = run("ufw", "status", "verbose", capture=True)
    if status.splitlines()[:1] == ["Status: active"]:
        match = re.search(r"^Default: (allow|deny|reject) \(incoming\),", status, re.M)
        if match:
            return True, match[1]
    elif status.splitlines()[:1] == ["Status: inactive"]:
        match = re.search(r'^DEFAULT_INPUT_POLICY="?(ACCEPT|DROP|REJECT)"?\s*$', read(UFW[0]), re.M)
        if match:
            return False, {"ACCEPT": "allow", "DROP": "deny", "REJECT": "reject"}[match[1]]
    raise ValueError("Could not determine UFW's incoming policy. Inspect sudo ufw status verbose and /etc/default/ufw.")


def ssh_ports(config):
    return set(values(config, "port")) | {addr.rsplit(":", 1)[-1]
                                          for addr in values(config, "listenaddress")}


def migrate_main(text, old):
    # Legacy pcprep versions wrote Port directly to the main file. Only remove
    # a plain global directive for the old port on an explicit migration.
    head, *tail = re.split(r"(?im)(?=^\s*Match[\s=])", text, maxsplit=1)
    head = re.sub(r"(?im)^[ \t]*Port(?:[ \t]+|=)" + old +
                  r"[ \t]*(?:#[^\n]*)?\n", "", head)
    return head + "".join(tail)


def firewall_plan(output, old, new, enabled, tightening=False):
    """Clone simple destination rules, retaining source, address family and action.
    Leave complex site policy to the operator rather than guessing at precedence.
    """
    rules = [shlex.split(line)[1:] for line in output.splitlines() if line.startswith("ufw ")]
    adds, cleanup = [], []
    old_found = new_found = old_allowed = False
    for rule in rules:
        bare = rule[:rule.index("comment")] if "comment" in rule else rule
        if "out" in bare or bare[:1] == ["route"]:
            continue
        old_tokens = {old, old + "/tcp"}
        if old == "22":
            old_tokens.add("OpenSSH")
        if "proto" in bare and bare[bare.index("proto") + 1] == "udp":
            continue
        targets = [i for i, token in enumerate(bare)
                   if token in old_tokens and
                   (i == 1 or bare[i-1] in ("port", "app", "in"))]
        if new != old and any(t in (new, new + "/tcp") for t in bare):
            new_found = True
        if not targets:
            continue
        i = targets[-1]
        if "from" in bare and "port" in bare and (("to" not in bare) or i < bare.index("to")):
            continue
        old_found = True
        if bare[0] in ("allow", "limit"):
            old_allowed = True
        if old == new:
            continue
        if bare[0] not in ("limit", "allow", "deny", "reject"):
            raise ValueError("Review the existing SSH firewall policy before migrating.")
        clone = list(bare)
        if bare[i] == "OpenSSH" and i > 1 and bare[i-1] == "app":
            clone[i-1:i+1] = ["port", new, "proto", "tcp"]
        elif i == 1 or bare[i-1] == "in":
            clone[i] = new + "/tcp"
        else:
            clone[i] = new
            if "proto" not in clone:
                clone += ["proto", "tcp"]
        adds.append(clone + ["comment", TAG])
        if rule[len(bare):] == ["comment", TAG]:
            cleanup.append(bare)
    if new != old and new_found:
        raise ValueError("Destination port already has UFW rules. Review them before migrating SSH.")
    if new != old:
        # A broader, compound or profile rule may affect either port. Refuse
        # automatic translation unless every inbound rule has a known destination.
        for rule in rules:
            bare = rule[:rule.index("comment")] if "comment" in rule else rule
            if "out" in bare or bare[:1] == ["route"]:
                continue
            spec = bare[1:]
            if spec[:1] == ["in"]:
                spec = spec[1:]
            if len(spec) == 1 and (spec[0].endswith("/udp") or spec[0] == "OpenSSH" or
                                   re.fullmatch(r"\d+(?:/(?:tcp|udp))?", spec[0])):
                continue
            if ("to" in spec and "port" in spec[spec.index("to"):] and
                spec[spec.index("port", spec.index("to"))+1].isdigit() and
                "port" not in spec[:spec.index("to")]):
                continue
            raise ValueError("Complex inbound UFW rules require a manual SSH port migration.")
    if not old_found and not rules:
        if enabled:
            raise ValueError("Active firewall has no saved SSH rule. Review access before applying.")
        adds.insert(0, ["allow", old + "/tcp", "comment", TAG])
        if old != new:
            adds.append(["allow", new + "/tcp", "comment", TAG])
            cleanup.append(["allow", old + "/tcp"])
    elif not old_found and (not enabled or new != old):
        raise ValueError("Existing UFW policy has no explicit SSH rule. Add a scoped SSH rule first.")
    if tightening and rules and not old_allowed:
        raise ValueError("Switching UFW to deny incoming could block SSH. First add an allow rule "
                         "scoped to your administration route.")
    return adds, cleanup


def direct_firewall_plan(old, new, route="explicit"):
    enabled, incoming = ufw_policy()
    saved = run("ufw", "show", "added", capture=True)
    adds, cleanup = firewall_plan(saved, old, new, enabled, tightening=incoming == "allow")
    if adds and not enabled and not any(line.startswith("ufw ") for line in saved.splitlines()):
        if route == "unknown":
            raise ValueError("Tailscale is online and the login route is unknown. A new unrestricted SSH rule "
                             "would be needed. Pass SSH_CONNECTION through sudo or select direct explicitly.")
        if route == "tailnet":
            def scoped(port):
                return ["allow", "in", "on", "tailscale0", "to", "any", "port", port, "proto", "tcp"]
            ports = [old, new] if old != new else [old]
            adds = [scoped(port) + ["comment", TAG] for port in ports]
            cleanup = [scoped(old)] if old != new else []
    return enabled, incoming, adds, cleanup


def reload_ssh(socket, ports_changed):
    run("sshd", "-t")
    if socket and ports_changed:
        run("systemctl", "daemon-reload")
        # Ubuntu's socket generator reads the ports on daemon-reload. Restart
        # both units together so sshd relinquishes any inherited listening FDs.
        run("systemctl", "restart", "ssh.socket", "ssh.service")
    elif active("ssh.service"):
        run("systemctl", "reload", "ssh.service")
    elif not socket:
        raise ValueError("Neither SSH service nor socket is active.")


def ssh_acl(lines, port):
    """Compare UFW's compiled TCP rules within one address family, in order."""
    acl = []
    for line in lines.splitlines():
        if not re.match(r"^-A ufw6?-user-input ", line):
            continue
        rule = shlex.split(line)
        if "-p" not in rule or rule[rule.index("-p") + 1] != "tcp" or "--dport" not in rule:
            continue
        dest = rule.index("--dport") + 1
        if rule[dest] != port:
            continue
        rule[dest] = "SSH"
        # Application-profile labels appear only on the original rule.
        if "--comment" in rule:
            idx = rule.index("--comment")
            if rule[idx-2:idx] == ["-m", "comment"]:
                del rule[idx-2:idx+2]
        acl.append(rule)
    return acl


def check_listeners(ports):
    # A successful service reload can return before sshd finishes rebinding.
    for _ in range(20):
        listeners = run("ss", "-H", "-ltnp", capture=True).splitlines()
        for port in ports:
            rows = [row for row in listeners if row.split()[3].rsplit(":", 1)[-1] == port]
            if not rows or any('"sshd"' not in row and '"systemd"' not in row for row in rows):
                break
        else:
            return
        time.sleep(0.1)
    raise ValueError(f"SSH listener missing or conflicting on {port}")


def validate(ports, user, target, others=()):
    config = run("sshd", "-T", capture=True)
    allowed = values(config, "allowusers")
    if ssh_ports(config) != set(ports) or not all(admin_covered(allowed, u) for u in (user, *others)):
        raise ValueError("SSH includes conflict with the intended ports or approved users.")
    opts = connection_config(user, target)
    settings = dict(line.lower().split() for line in POLICY.splitlines()[1:])
    for context, effective in (("global policy", config.lower()), (user, opts.lower())):
        for key, value in settings.items():
            if values(effective, key) != [value]:
                raise ValueError(f"SSH configuration overrides {key} for {context} (expected {value}).")
    if values(connection_config("root", target), "permitrootlogin") != ["no"]:
        raise ValueError("A Match block overrides PermitRootLogin for root.")
    for name in approved_users(user)[1:]:
        effective = connection_config(name, target).lower()
        differences = [f"{key}={' '.join(values(effective, key))}" for key, value in settings.items()
                       if values(effective, key) != [value]]
        if differences:
            print(f"PRESERVED SSH exceptions for {name}: {', '.join(differences)}")


def finish(state):
    try:
        run("systemctl", "stop", state["unit"] + ".timer")
    except subprocess.CalledProcessError:
        pass  # after a restart there is no timer left
    PENDING.unlink()
    UNCONFIRMED.unlink(missing_ok=True)


def access_result(folder, message):
    write(folder / "access-result.txt", message + "\n")
    print(message, flush=True)


def restore(folder, state):
    scope = "SSH and firewall settings" if state["firewall"] else "SSH settings"
    print(f"Restoring previous {scope}.", flush=True)
    if state["firewall"] and not state["enabled"]:
        run("ufw", "--force", "disable")
    for name, backup in state["backups"].items():
        path = Path(name)
        if backup:
            shutil.copy2(folder / backup, path)
        else:
            path.unlink(missing_ok=True)
    if state["firewall"] and state["enabled"]:
        run("ufw", "reload")
    reload_ssh(state["socket"], state["migrate"])
    if state["migrate"]:
        run("fail2ban-client", "reload", "--restart", "sshd")
    finish(state)
    access_result(folder, f"Rolled back the staged access changes and restored previous {scope}.")


def ancestors():
    pid = os.getppid()
    while pid > 1:
        proc = Path(f"/proc/{pid}/stat").read_text()
        name, fields = proc.split("(", 1)[1].rsplit(")", 1)
        items = fields.split()
        yield Path(f"/proc/{pid}"), name, int(items[19])
        pid = int(items[1])


def login_connection():
    """Recover SSH_CONNECTION across sudo only from this SSH login's ancestry."""
    def normalized(value):
        try:
            client, client_port, server, port = value.split()
            return " ".join((str(ipaddress.ip_address(client)), port_number(client_port),
                             str(ipaddress.ip_address(server)), port_number(port)))
        except ValueError:
            return ""
    connection = normalized(os.environ.get("SSH_CONNECTION", ""))
    if connection:
        return connection
    try:
        for proc, name, _ in ancestors():
            if not connection:
                for field in (proc / "environ").read_bytes().split(b"\0"):
                    if field.startswith(b"SSH_CONNECTION="):
                        connection = normalized(os.fsdecode(field.partition(b"=")[2]))
                        break
            if name in ("sshd", "sshd-session", "tailscaled") and connection:
                return connection
    except (FileNotFoundError, PermissionError):
        pass  # No usable login evidence; detection can still inspect local policy.
    return ""


def fresh_ssh_session(ready_ticks):
    return any(name in ("sshd", "sshd-session") and ticks >= ready_ticks for _, name, ticks in ancestors())


def confirm(folder, state, connection):
    parts = connection.split()
    if (os.environ.get("SUDO_USER") != state["admin"] or len(parts) != 4 or
        parts[3] != state["new"] or connection == state["original"] or
        not fresh_ssh_session(state["ready_ticks"])):
        raise ValueError("Confirm using sudo in a new SSH connection on the target port.")
    if state.get("mode") == "tailscale":
        helper = folder / "enable_ssh.sh"
        if state.get("automatic"):
            if detect_access(state["new"], helper, connection) != ("tailscale", "openssh", "tailnet"):
                raise ValueError("Tailscale-only access or this login's route changed. Rollback is still armed.")
        else:
            run("bash", str(helper), "--check-tailscale", state["new"], parts[2])
    if state["migrate"]:
        write(DROP, state["final"])
        validate([state["new"]], state["admin"], state["new"])
        reload_ssh(state["socket"], True)
        check_listeners([state["new"]])
        write(JAIL, state["jail_final"], 0o644)
        run("fail2ban-client", "reload", "--restart", "sshd")
        for rule in state["cleanup"]:
            run("ufw", "--force", "delete", *rule)
    finish(state)
    access_result(folder, "SSH login and sudo confirmed. Staged access changes are permanent.")
    selected, _ = list_provider_users(state["admin"]) if "ubuntu" in state.get("providers", []) else ([], [])
    provider_result = disable_provider_users(selected, folder)
    access_result(folder, "SSH login and sudo confirmed. " + provider_result)


def stage(folder, admin):
    if PENDING.exists():
        raise ValueError("Finish the pending SSH change or wait for its rollback timer.")
    global_config = run("sshd", "-T", capture=True)
    ports = ssh_ports(global_config)
    if len(ports) != 1:
        raise ValueError("Multiple existing SSH ports require an explicit operator migration.")
    old = port_number(ports.pop())
    new = port_number(os.environ.get("SSH_PORT") or old)
    selection = selected_access(old)
    mode, backend, route = selection
    planned = read(folder / "access-selection").split()
    if planned and tuple(planned) != selection:
        message = (f"Access changed since preflight ({' '.join(planned)} to {' '.join(selection)}). "
                   "Stopped before changing SSH or UFW. Inspect the new findings and rerun.")
        access_result(folder, message)
        raise ValueError(message)
    if backend == "native":
        raise ValueError("Native Tailscale SSH needs no OpenSSH staging.")
    check_access_route(mode, old, new, route)
    migrate = old != new
    if migrate and run("ss", "-H", "-ltn", f"sport = :{new}", capture=True).strip():
        raise ValueError(f"TCP {new} is already in use.")
    owned = managed_ssh_policy(old)
    final = POLICY
    if migrate or re.search(r"(?m)^Port ", owned):
        final += f"Port {new}\n"
    staged = final + (f"Port {old}\n" if migrate else "")
    changes = {}
    if owned != staged:
        changes[DROP] = staged
    # Without an allowlist every account can log in. Keep the admin and the
    # accounts sshd_config gives their own Match block. An existing allowlist
    # is the operator's, so only the admin is added to it.
    existing = values(global_config, "allowusers")
    providers, review = list_provider_users(admin)
    keep = [*approved_users(admin), *review] if not existing else [admin]
    missing = [user for user in keep if not admin_covered(existing, user)]
    if missing:
        changes[USERS] = read(USERS) + f"\nAllowUsers {' '.join(missing)}\n"
        print("SSH allowlist adds: " + " ".join(missing))
    if migrate:
        main = read(SSH)
        candidate = migrate_main(main, old)
        if main != candidate:
            changes[SSH] = candidate
        current_jail = read(JAIL)
        port_line = f"port = {old}\n"
        if port_line not in current_jail:
            raise ValueError("Cannot identify the managed SSH jail port.")
        changes[JAIL] = current_jail.replace(port_line, f"port = {old},{new}\n", 1)
    adds, cleanup = [], []
    enabled = firewall = set_incoming_deny = False
    if mode == "direct":
        enabled, incoming, adds, cleanup = direct_firewall_plan(old, new, route)
        set_incoming_deny = incoming == "allow"
        firewall = bool(adds or not enabled or set_incoming_deny)
    else:
        print(f"{mode} mode: keeping the current SSH port, UFW rules, defaults and activation state.")
    if mode == "tailscale" and DROP in changes and not missing:
        try:
            validate([new], admin, new)
        except ValueError as exc:
            print(f"OpenSSH still needs hardening: {exc}")
        else:
            del changes[DROP]
            print("Existing effective OpenSSH settings already satisfy the access policy.")
    if not changes and not firewall:
        validate([new], admin, new)
        check_listeners([new])
        print(f"OpenSSH configuration and listener verified on TCP {new}.")
        provider_result = disable_provider_users(providers, folder)
        access_result(folder, f"Verified OpenSSH on TCP/{new}. No SSH or UFW changes were needed. {provider_result}")
        return
    print(f"Staging SSH on TCP {new}" + (f" alongside the current port {old}." if migrate else "."))
    for path in changes:
        print(f"  Update {path}")
    if firewall:
        for rule in adds:
            print("  Apply: ufw " + shlex.join(rule))
        if set_incoming_deny:
            print("  Set the default incoming UFW policy to deny.")
        if not enabled:
            print("  Enable UFW with its saved outgoing policy.")
    state = dict(old=old, new=new, final=final, migrate=migrate, enabled=enabled, mode=mode, automatic=route != "explicit",
                 socket=active("ssh.socket"), admin=admin, firewall=firewall, cleanup=cleanup,
                 original=os.environ.get("SSH_CONNECTION", ""), backups={}, providers=providers,
                 unit="pcprep-vps-" + folder.name.replace("_", "-"))
    if migrate:
        state["jail_final"] = current_jail.replace(port_line, f"port = {new}\n", 1)
    for index, path in enumerate([*changes, *(UFW if firewall else [])]):
        if path.is_symlink():
            raise ValueError(f"Refusing to replace symlink {path}.")
        backup = f"original-{index}" if path.exists() else None
        if backup:
            shutil.copy2(path, folder / backup)
            print(f"Backed up {path} to {folder / backup}.")
        else:
            print(f"Recorded {path} as absent before this access change.")
        state["backups"][str(path)] = backup
    recovery = ["After confirmation, review these steps from the provider console or a separate working login.",
                "Compare current files first. These steps restore the access settings captured by this run."]
    if firewall and not enabled:
        recovery.append("sudo ufw --force disable")
    for path, original in state["backups"].items():
        cmd = ["sudo", "cp", "-p", "--", str(folder / original), path] if original else ["sudo", "rm", "--", path]
        recovery.append(shlex.join(cmd))
    if firewall and enabled:
        recovery.append("sudo ufw reload")
    recovery.append("sudo sshd -t  # Continue only if validation succeeds.")
    if state["socket"] and migrate:
        recovery.extend(["sudo systemctl daemon-reload", "sudo systemctl restart ssh.socket ssh.service"])
    else:
        recovery.append("If ssh.service is active: sudo systemctl reload ssh.service")
    if migrate:
        recovery.append("sudo fail2ban-client reload --restart sshd")
    write(folder / "access-recovery.txt", "\n".join(recovery) + "\n")
    helper = folder / "vps_access.py"
    shutil.copyfile(__file__, helper)
    if mode == "tailscale":
        shutil.copyfile(Path(__file__).with_name("enable_ssh.sh"), folder / "enable_ssh.sh")
        if state["automatic"]:
            shutil.copyfile(Path(__file__).with_name("vps_audit.py"), folder / "vps_audit.py")
    write(folder / "access.json", json.dumps(state))
    run("systemd-run", "--unit=" + state["unit"], "--on-active=10min",
        "--timer-property=AccuracySec=1s", "/usr/bin/python3", str(helper), "rollback", str(folder))
    write(PENDING, str(folder))
    UNCONFIRMED.parent.mkdir(parents=True, exist_ok=True)
    write(UNCONFIRMED, str(folder))
    print("Ten-minute access rollback armed. Applying and checking the staged configuration.", flush=True)
    try:
        for path, data in changes.items():
            write(path, data, 0o644 if path == JAIL else 0o600)
        validate([old, new], admin, new, missing)
        if migrate:
            run("fail2ban-client", "reload", "--restart", "sshd")
        if firewall:
            for rule in adds:
                run("ufw", *rule)
            if set_incoming_deny:
                run("ufw", "default", "deny", "incoming")
            if not enabled:
                run("ufw", "--force", "enable")
            applied, incoming = ufw_policy()
            if not applied or incoming not in ("deny", "reject"):
                raise ValueError("UFW did not activate a restrictive incoming policy.")
            if migrate:
                for path in (Path("/etc/ufw/user.rules"), Path("/etc/ufw/user6.rules")):
                    rules = read(path)
                    if ssh_acl(rules, old) != ssh_acl(rules, new):
                        raise ValueError(f"SSH source restrictions differ in {path}; restoring access.")
        reload_ssh(state["socket"], migrate)
        check_listeners({old, new})
        state["ready_ticks"] = int(time.clock_gettime(time.CLOCK_BOOTTIME) * os.sysconf("SC_CLK_TCK"))
        write(folder / "access.json", json.dumps(state))
    except BaseException:
        restore(folder, state)
        raise
    details = [f"Staged access on TCP/{new}. A new admin login must confirm."]
    details.extend(f"Updated {path}." for path in changes)
    details.extend("Applied: ufw " + shlex.join(rule) for rule in adds)
    if set_incoming_deny:
        details.append("Set the incoming UFW default to deny.")
    if firewall and not enabled:
        details.append("Enabled UFW.")
    if not firewall:
        details.append("Preserved UFW.")
    if providers:
        details.append("The ubuntu login will be disabled after confirmation if still eligible.")
    access_result(folder, "\n".join(details))
    target = "<Tailscale-IP-or-MagicDNS-name>" if mode == "tailscale" else "<server>"
    print(f"\nWithin 10 minutes open a NEW connection from your computer:\n"
          f"  ssh -S none -o PreferredAuthentications=publickey -p {new} {admin}@{target}\n"
          f"Then run in that session:\n  sudo /usr/bin/python3 {helper} confirm {folder} "
          '"$SSH_CONNECTION"\nOtherwise previous access is restored automatically.')


def main():
    import fcntl
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("login-connection", help="identify the invoking SSH session across sudo")
    cmd = commands.add_parser("select-mode", help="inspect ingress and select an SSH access mode")
    cmd.add_argument("port", type=port_number)
    for name, help_text in (("preflight", "check access mode, route and admin key without making changes"),
                            ("check-key", "verify the admin has a usable authorized public key")):
        cmd = commands.add_parser(name, help=help_text)
        cmd.add_argument("admin")
        cmd.add_argument("port", type=port_number)
        if name == "preflight":
            cmd.add_argument("--selection", type=Path, help="hardener's private selection record")
    cmd = commands.add_parser("list-provider-users", help="show which accounts hardening would disable")
    cmd.add_argument("admin", help="the same non-root administrator selected for hardening")
    for name, help_text in (("stage", "stage access changes (called by vps_harden.sh)"),
                            ("confirm", "keep a staged change from the new admin SSH login"),
                            ("rollback", "restore pending access changes from their backup")):
        cmd = commands.add_parser(name, help=help_text)
        cmd.add_argument("folder", type=Path, help="private backup directory created by the hardener")
        if name == "stage":
            cmd.add_argument("admin")
        elif name == "confirm":
            cmd.add_argument("connection", help='the new login session value of "$SSH_CONNECTION"')
    args = parser.parse_args()
    if os.geteuid() != 0:
        sys.exit("Run via sudo.")
    os.environ["LC_ALL"] = "C"
    if args.action == "login-connection":
        print(login_connection())
        return
    if args.action == "select-mode":
        os.environ["SSH_CONNECTION"] = login_connection()
        print(*selected_access(args.port))
        return
    if args.action == "list-provider-users":
        account = pwd.getpwnam(args.admin)
        if account.pw_uid == 0:
            raise ValueError("Choose the non-root admin who will run the hardener.")
        list_provider_users(args.admin)
        return
    if args.action in ("preflight", "check-key"):
        if args.action == "preflight":
            mode, backend, route = (args.selection.read_text().split() if args.selection
                                    else selected_access(args.port))
            new = port_number(os.environ.get("SSH_PORT") or args.port)
            if backend == "native":
                if os.environ.get("SSH_PORT") and new != args.port:
                    raise ValueError("Native Tailscale SSH uses TCP/22. SSH_PORT applies to OpenSSH.")
                print("Native Tailscale SSH handles login. Host hardening will continue. "
                      "System OpenSSH, UFW and provider accounts will only be inspected.")
                list_provider_users(args.admin, args.selection.parent if args.selection else None)
                return
            print(f"Checking {mode} access mode for OpenSSH on TCP {args.port}.", flush=True)
            check_access_route(mode, args.port, new, route)
            managed_ssh_policy(args.port)
            if mode == "direct":
                enabled, incoming, adds, _ = direct_firewall_plan(args.port, new, route)
                for rule in adds:
                    print("Planned firewall rule: ufw " + shlex.join(rule))
                if not enabled:
                    print("Direct mode will enable UFW.")
                if incoming == "allow":
                    print("Direct mode will set the default incoming UFW policy to deny.")
            elif mode == "preserve":
                status = run("ufw", "status", "verbose", capture=True)
                print(status.rstrip())
                if status.splitlines()[:1] == ["Status: inactive"]:
                    print("WARNING: UFW is inactive and will stay inactive in preserve mode. "
                          "Use direct mode to configure UFW on a fresh direct-SSH VPS.")
            list_provider_users(args.admin, args.selection.parent if args.selection else None)
        check_admin_key(args.admin, args.port)
        return
    folder = args.folder
    with open("/run/pcprep-add-user.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.action == "stage":
            stage(folder, args.admin)
        elif read(PENDING) == str(folder):
            state = json.loads((folder / "access.json").read_text())
            if args.action == "rollback":
                restore(folder, state)
            else:
                confirm(folder, state, args.connection)
        elif args.action != "rollback":
            sys.exit("This change is no longer pending.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
