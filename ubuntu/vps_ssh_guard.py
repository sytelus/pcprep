#!/usr/bin/python3
"""Keep a way into a VPS whose ssh is closed to the internet.

When ssh works only over Tailscale, a problem with Tailscale would lock you out. So every two
minutes, this checks that it works, and mends what it can:

  Tailscale fails for 10 minutes   ssh opens to the internet, and takes ssh keys only. It closes
                                   again once Tailscale has worked for 10 minutes.
  sshd has an error in its         it runs with the last settings that worked
  settings and will not start
  an unconfirmed change to ssh     it is undone, also if the server restarted meanwhile
  or the firewall (enable_ssh.sh, vps_access.py)

    sudo python3 vps_ssh_guard.py install    set it up (vps_harden.sh does this)
    sudo python3 vps_ssh_guard.py status     say how things are
    sudo python3 vps_ssh_guard.py remove

What it did: journalctl -u pcprep-ssh-guard. vpsman also emails you about it.

What it cannot see: trouble on your own computer, or access rules in Tailscale's admin console that
keep your devices from the server. Then use your provider's web console (docs/VPS.md).
"""
import filecmp
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import subprocess
import sys
import time

NAME = "pcprep-ssh-guard"
INSTALLED = Path("/usr/local/lib/pcprep/vps_ssh_guard.py")  # a copy, so moving the repository is harmless
UNITS = Path("/etc/systemd/system")
STATE = Path("/run/pcprep-ssh-guard.json")  # vpsman and vps_sec_check.sh read this
KEPT = Path("/var/lib/pcprep")  # what must survive a restart
MEMORY = KEPT / "ssh-guard.json"
GOOD_SSH = KEPT / "ssh-last-good"  # a copy of sshd's settings from when they were right
REOPEN_AT = KEPT / "reopen-ssh-at"  # enable_ssh.sh: open ssh at this time, unless told not to
UNCONFIRMED = KEPT / "access-unconfirmed"  # vps_access.py: the change that awaits confirmation
PENDING = Path("/run/pcprep-vps-pending")  # the same, gone after a restart
SSH = Path("/etc/ssh")
RESCUE = "pcprep-rescue-sshd.service"
KEYS_ONLY = SSH / "sshd_config.d/00--pcprep-guard.conf"  # while ssh is open; before every other file
COMMENT = "pcprep guard: Tailscale is down"
WAIT = 600  # seconds, before opening and before closing again
STEADY = 3  # good checks in a row that end a bad spell
SERVICE = f"""\
# Managed by pcprep vps_ssh_guard.py
[Unit]
Description=Keep a way into this server if Tailscale fails

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I {INSTALLED} check
TimeoutStartSec=110
SyslogLevel=warning
LogLevelMax=notice
"""
TIMER = """\
# Managed by pcprep vps_ssh_guard.py
[Unit]
Description=Keep a way into this server if Tailscale fails

[Timer]
OnBootSec=2min
OnUnitInactiveSec=2min
AccuracySec=15s

[Install]
WantedBy=timers.target
"""


def run(*args):
    """A command's output, or None if it failed or took too long."""
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=15, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def log(text, level=4):
    """To the journal, where level 2 is critical and 4 a warning."""
    print(f"<{level}>{text}" if os.environ.get("INVOCATION_ID") else text, flush=True)


def read_json(path):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, data):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        new = path.with_suffix(".new")
        new.write_text(json.dumps(data))
        new.replace(path)
    except OSError as error:  # a full disk must not stop the guard
        log(f"Could not write {path}: {error}")


def answers(address, port):
    """Whether an ssh server answers there."""
    try:
        with socket.create_connection((address, port), timeout=5) as connection:
            connection.settimeout(5)
            return connection.recv(4) == b"SSH-"
    except OSError:
        return False


# ---------------------------------------------------------------- how things are

def ssh_port():
    """sshd's port, or None if its settings have an error."""
    text = run("sshd", "-T")
    match = re.search(r"(?m)^port (\d+)$", text or "")
    return int(match[1]) if match else None


def password_risk(port):
    """Why ssh must not be open to the internet: an account that a guessed password would open. None if there is none."""
    for line in (run("getent", "shadow") or "").splitlines():
        user, secret = line.split(":")[:2]
        try:
            shell = pwd.getpwnam(user).pw_shell
        except KeyError:
            continue
        if secret[:1] in ("!", "*", "") or shell.endswith(("nologin", "false")):
            continue
        settings = run("sshd", "-T", "-C", f"user={user},host=internet,addr=203.0.113.1,laddr=203.0.113.2,lport={port}") or ""
        if user == "root" and not re.search(r"(?m)^permitrootlogin yes$", settings):
            continue
        if re.search(r"(?m)^(password|kbdinteractive)authentication yes$", settings):
            return f"ssh accepts a password for {user}"
    return None


def raw_rule(action, port):
    """The same opening without UFW, for when UFW does not work. "-C" asks, "-I" makes, "-D" removes."""
    done = [run(tool, "-w", action, "INPUT", "-p", "tcp", "--dport", str(port), "-m", "comment", "--comment", NAME, "-j", "ACCEPT") is not None
            for tool in ("iptables", "ip6tables")]
    return any(done)


def firewall(port):
    """(is it on, can anyone on the internet reach ssh, did this guard allow that). The first is None if UFW does not say."""
    ours = raw_rule("-C", port)
    if not shutil.which("ufw"):
        return False, True, ours
    status = run("ufw", "status")
    if status is None:
        return None, ours, ours
    if "Status: active" not in status:
        return False, True, ours
    names = {str(port), f"{port}/tcp"} | ({"OpenSSH"} if port == 22 else set())
    public = ours
    for line in status.splitlines():
        rule, _, comment = line.partition("#")
        match = re.match(r"(\S+)(?: \(v6\))?\s+(?:ALLOW|LIMIT)(?: IN)?\s+Anywhere(?: \(v6\))?\s*$", rule)
        if match and match[1] in names:
            public = True
            ours = ours or comment.strip() == COMMENT
    return True, public, ours


def tailscale_problem(port):
    """None if ssh works over Tailscale, else what is wrong."""
    if not shutil.which("tailscale"):
        return "Tailscale is not installed"
    if run("systemctl", "is-active", "tailscaled.service") is None:
        if run("systemctl", "is-enabled", "tailscaled.service") is not None:
            log("tailscaled is not running. Starting it.")
            run("systemctl", "start", "tailscaled.service")
        return "tailscaled is not running"
    try:
        status = json.loads(run("tailscale", "status", "--json") or "")
        preferences = json.loads(run("tailscale", "debug", "prefs") or "{}")
    except ValueError:
        return "Tailscale does not say how it is"
    me = status.get("Self") or {}
    if status.get("BackendState") != "Running":
        return f"Tailscale is not connected ({status.get('BackendState')})"
    if not me.get("Online"):
        return "Tailscale is offline"
    if preferences.get("ShieldsUp"):
        return "Tailscale's shields-up setting blocks every connection"
    if not any(not peer.get("Expired") for peer in (status.get("Peer") or {}).values()):
        return "none of your other devices is on Tailscale"
    addresses = [a for a in me.get("TailscaleIPs") or [] if "." in a] or me.get("TailscaleIPs") or []
    if not preferences.get("RunSSH") and not any(answers(a, port) for a in addresses):
        return "no ssh server answers on the Tailscale address"
    return None


# ---------------------------------------------------------------- sshd itself

def remember_good_ssh():
    """Keep a copy of sshd's settings while they are right."""
    copy = GOOD_SSH / "sshd_config.d"
    names = sorted(path.name for path in (SSH / "sshd_config.d").glob("*.conf"))
    if (GOOD_SSH / "original").exists() and filecmp.cmp(SSH / "sshd_config", GOOD_SSH / "original", shallow=False) and \
            sorted(path.name for path in copy.glob("*.conf")) == names and \
            all(filecmp.cmp(SSH / "sshd_config.d" / name, copy / name, shallow=False) for name in names):
        return
    try:
        new = GOOD_SSH.with_name("ssh-last-good.new")
        shutil.rmtree(new, ignore_errors=True)
        (new / "sshd_config.d").mkdir(parents=True, mode=0o700)
        new.chmod(0o700)
        shutil.copyfile(SSH / "sshd_config", new / "original")
        for name in names:
            shutil.copyfile(SSH / "sshd_config.d" / name, new / "sshd_config.d" / name)
        # The copy reads its own parts.
        text = (new / "original").read_text().replace(f"{SSH}/sshd_config.d/", f"{GOOD_SSH}/sshd_config.d/")
        (new / "sshd_config").write_text(text)
        shutil.rmtree(GOOD_SSH, ignore_errors=True)
        new.replace(GOOD_SSH)
    except OSError as error:
        log(f"Could not keep a copy of sshd's settings: {error}")


def mend_sshd(port):
    """Keep sshd running, since no firewall rule helps without it. Returns what is wrong with it, or None."""
    if not shutil.which("sshd"):
        return None
    Path("/run/sshd").mkdir(mode=0o755, exist_ok=True)
    rescued = run("systemctl", "is-active", RESCUE) is not None
    if run("sshd", "-t") is not None:
        remember_good_ssh()
        if rescued:
            log("sshd's settings are right again. Using them.")
            run("systemctl", "stop", RESCUE)
            restart_sshd()
        elif not any(answers(a, port) for a in ("127.0.0.1", "::1", *(run("hostname", "-I") or "").split())):
            log("sshd is not answering. Restarting it.", 2)
            restart_sshd()
        return None
    problem = "sshd has an error in its settings (sudo sshd -t), so it will not start again"
    if not rescued and not any(answers(a, port) for a in ("127.0.0.1", "::1", *(run("hostname", "-I") or "").split())):
        config = GOOD_SSH / "sshd_config"
        if config.exists() and run("sshd", "-t", "-f", str(config)) is not None:
            log(f"{problem}. Starting it with the last settings that worked.", 2)
            run("systemctl", "stop", "ssh.socket", "ssh.service")
            run("systemd-run", "--quiet", "--collect", f"--unit={RESCUE}", "--property=Restart=always", "/usr/sbin/sshd", "-D", "-f", str(config))
        else:
            log(f"{problem}, and no working settings are known.", 2)
    return problem


def keys_only(wanted, port):
    """While ssh is open to the internet, let nobody in with a password. None if that is so, else who could get in."""
    if wanted and not password_risk(port):
        return None
    if not wanted and not KEYS_ONLY.exists():
        return None
    try:
        if wanted:
            # Of several Match blocks that apply, sshd takes the first.
            KEYS_ONLY.write_text("# Managed by pcprep vps_ssh_guard.py, while Tailscale does not work\nMatch all\n    PasswordAuthentication no\n"
                                 "    KbdInteractiveAuthentication no\n    PermitRootLogin no\n")
            if run("sshd", "-t") is None:
                KEYS_ONLY.unlink()
        else:
            KEYS_ONLY.unlink()
    except OSError as error:
        log(f"Could not change {KEYS_ONLY}: {error}")
    run("systemctl", "try-reload-or-restart", "ssh.service")
    return password_risk(port) if wanted else None


def restart_sshd():
    for unit in ("ssh.socket", "ssh.service"):
        if run("systemctl", "is-enabled", unit) is not None:
            run("systemctl", "reset-failed", unit)
            run("systemctl", "restart", unit)
            return
    run("systemctl", "start", "ssh.service")


# ---------------------------------------------------------------- the firewall

def open_ssh(port, comment=COMMENT):
    """Let the internet reach ssh. True if it worked."""
    # Before any other rule, so that none of them can undo it.
    run("ufw", "prepend", "allow", f"{port}/tcp", "comment", comment)
    on, public, _ = firewall(port)
    if on is not None and public:
        return True
    return raw_rule("-I", port)


def close_ssh(port):
    run("ufw", "delete", "allow", f"{port}/tcp")
    for _ in range(5):  # one at a time, should there be several
        if not raw_rule("-D", port):
            break
    return not firewall(port)[2]


def overdue(now):
    """Changes that nobody confirmed in time, or before the server restarted."""
    try:
        if now >= float(REOPEN_AT.read_text()):
            log("Nobody confirmed that ssh works over Tailscale, so it is open to the internet again.", 2)
            open_ssh(ssh_port() or 22, "SSH public (not confirmed over Tailscale)")
            REOPEN_AT.unlink()
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        log(f"Could not look at {REOPEN_AT}: {error}", 2)
    try:
        folder = Path(UNCONFIRMED.read_text().strip())
    except OSError:
        return
    helper = folder / "vps_access.py"
    if PENDING.exists() or not helper.exists():
        return  # its own timer is still running
    log("The server restarted before anybody confirmed the new ssh and firewall settings. Undoing them.", 2)
    PENDING.write_text(str(folder))
    run("/usr/bin/python3", str(helper), "rollback", str(folder))
    UNCONFIRMED.unlink(missing_ok=True)


def ready_to_open(sshd, port):
    """None if ssh can be opened to the internet safely, else why not."""
    if sshd:  # its settings cannot be read, so go by what they were
        return read_json(MEMORY).get("risk")
    return keys_only(True, port)


def decide(state, now, on, public, ours, problem, worked):
    """(what to do: "open", "close" or None; the new state)."""
    if on is False or (public and not ours):
        return None, {}  # ssh is open by choice
    if ours:  # this guard opened it
        if problem:
            return None, {"open": True, "why": problem}
        good = state.get("good_since", now)
        if now - good >= WAIT:
            return "close", {}
        return None, {"open": True, "why": "Tailscale just came back", "good_since": good}
    if not worked:
        return None, {}  # Tailscale is not how you reach this server
    bad = state.get("bad_since")
    if not problem:
        steady = state.get("steady", 0) + 1
        if bad is None or steady >= STEADY:
            return None, {}
        return None, {"bad_since": bad, "why": "Tailscale comes and goes", "steady": steady}
    if bad is None:
        return None, {"bad_since": now, "why": problem}
    if now - bad >= WAIT:
        return "open", {"open": True, "why": problem}
    return None, {"bad_since": bad, "why": problem}


def check():
    # While vps_access.py changes the firewall, and for as long as its own timer could need.
    try:
        if time.time() - PENDING.stat().st_mtime < 900:
            return 0
    except FileNotFoundError:
        pass
    memory = read_json(MEMORY)
    overdue(time.time())
    port = ssh_port() or memory.get("port", 22)
    sshd = mend_sshd(port)
    on, public, ours = firewall(port)
    problem = tailscale_problem(port)
    risk = memory.get("risk") if sshd else password_risk(port)
    worked = memory.get("worked") or not problem
    if {"port": port, "risk": risk, "worked": worked} != memory:
        write_json(MEMORY, {"port": port, "risk": risk, "worked": worked})
    state = read_json(STATE)
    # Time since boot, which no clock change moves.
    action, new = decide(state, time.clock_gettime(time.CLOCK_BOOTTIME), on, public, ours, problem, worked)
    if action == "open":
        refused = ready_to_open(sshd, port)
        if refused:
            log(f"{problem}. ssh stays closed to the internet, because {refused}.", 2)
            new = {**state, "why": problem, "risk": refused}
        elif not open_ssh(port):
            log(f"{problem}. Could not open ssh to the internet.", 2)
            new = {**state, "why": problem}
        else:
            log(f"{problem}. Opened ssh to the internet, for ssh keys only.", 2)
            run("wall", f"{problem}. ssh is open to the internet, for ssh keys only, until Tailscale works again.")
    elif action == "close":
        if close_ssh(port):
            keys_only(False, port)
            log("Tailscale works again. Closed ssh to the internet.")
        else:
            log("Tailscale works again, but ssh could not be closed to the internet.", 2)
    elif new.get("bad_since") and "bad_since" not in state:
        log(f"{problem}. If that lasts {WAIT // 60} minutes, ssh opens to the internet, for ssh keys only.")
    if sshd:
        new["sshd"] = sshd
    write_json(STATE, new)
    return 0


def status():
    """Exit status 1 if the guard is off."""
    port = ssh_port() or 22
    on, public, ours = firewall(port)
    problem = tailscale_problem(port)
    running = run("systemctl", "is-active", f"{NAME}.timer") is not None
    print("Guard: " + ("on" if running else "OFF. Run: sudo python3 vps_ssh_guard.py install"))
    print("ssh over Tailscale: " + (problem or "works"))
    print("ssh from the internet: " + ("open, because the guard opened it" if ours else "open" if public else "closed") +
          (" (the firewall is off)" if on is False else ""))
    if REOPEN_AT.exists():
        print("ssh opens to the internet again soon. Log in over Tailscale and run enable_ssh.sh --disable to keep it closed.")
    return 0 if running else 1


def install():
    INSTALLED.parent.mkdir(parents=True, exist_ok=True)
    INSTALLED.parent.chmod(0o755)
    KEPT.mkdir(parents=True, exist_ok=True)
    if Path(__file__).resolve() != INSTALLED:
        new = INSTALLED.with_suffix(".new")
        shutil.copyfile(__file__, new)
        new.chmod(0o755)
        new.replace(INSTALLED)
    for kind, text in (("service", SERVICE), ("timer", TIMER)):
        unit = UNITS / f"{NAME}.{kind}"
        unit.write_text(text)
        unit.chmod(0o644)
    for command in (["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", "--quiet", f"{NAME}.timer"],
                    ["systemctl", "start", f"{NAME}.service"]):
        subprocess.run(command, check=True)
    print(f"If Tailscale ever fails for {WAIT // 60} minutes, this server opens ssh to the internet, for ssh keys only.")
    status()
    return 0


def remove():
    subprocess.run(["systemctl", "disable", "--now", "--quiet", f"{NAME}.timer"])
    for path in (UNITS / f"{NAME}.timer", UNITS / f"{NAME}.service", INSTALLED, STATE, MEMORY):
        path.unlink(missing_ok=True)
    shutil.rmtree(GOOD_SSH, ignore_errors=True)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    print("Removed. If Tailscale fails, nothing opens ssh again.")
    return 0


if __name__ == "__main__":
    commands = {"check": check, "status": status, "install": install, "remove": remove}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    if os.geteuid():
        sys.exit("Run with sudo.")
    os.umask(0o022)
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    sys.exit(commands[sys.argv[1]]())
