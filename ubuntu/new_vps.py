#!/usr/bin/env python3
"""Set up a brand-new Ubuntu server, start to finish. Run it on your own computer:

    python ubuntu/new_vps.py 203.0.113.10

Give it the address your provider sent you. It asks for the rest at the start, then works
for 30 to 45 minutes without questions:

  1. Make your account     with the login and password the provider gave you
  2. Download pcprep       into ~/GitHubSrc on the server
  3. Join Tailscale        your private network, so that only your devices can log in
  4. Set up the server     prepare_new_vps.sh: tools, updates and hardening
  5. Keep the new settings by logging in again, or the server undoes them in 10 minutes
  6. Close the old doors   the provider's login, and ssh from the internet
  7. Restart               and check that you can still get in
  8. Check security        vps_sec_check.sh, a full report

If anything fails, fix what it says and run the same command again. Finished steps are
quick and safe to repeat, and your answers are remembered, except secrets. If Tailscale ever
fails on the server, it opens ssh to the internet by itself, for your ssh key only, so that
you are not locked out (vps_ssh_guard.py).

Next, to host websites on it: https://github.com/sytelus/vpsman

To give secrets without being asked, set these environment variables:
  VPS_LOGIN_PASSWORD   the provider's password
  VPS_TAILSCALE_KEY    a Tailscale API token or auth key
  VPS_GITHUB_TOKEN     a GitHub token, to work on private repositories on the server
  VPS_CONSOLE_PASSWORD a password for your account, for the provider's console and Cockpit

Needs Python 3.9 or newer and ssh. It runs on Windows, macOS and Linux.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime
import getpass
import io
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

import tailscale_join_settings as tailscale_api
from vps_screen import Screen, clock

HERE = Path(__file__).resolve().parent
HOME = Path.home()
REPOSITORY = "https://github.com/sytelus/pcprep.git"
UBUNTU = "$HOME/GitHubSrc/pcprep/ubuntu"  # where pcprep's scripts are on the server
JOB = "pcprep-setup"  # the long step runs as this service, so a lost connection cannot stop it
ACCOUNTS = "sy_agent sy_dev sy_deploy"
USERNAME = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
TAILNET_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


class Stop(Exception):
    """An expected failure, with a message that says what to do."""


# ---------------------------------------------------------------- talking to you

screen = Screen()
#: What the user still has to do, listed at the end.
left_to_do = []


def ask(question, default="", check=None, secret=False, why=""):
    """One question. Enter takes the default, shown in brackets."""
    if not sys.stdin.isatty():
        if default or secret:
            return default
        raise Stop(f"{question}: no answer given, and there is no terminal to ask in. See --help.")
    if why:
        screen.write("")
        for text in why.split("\n"):
            screen.write(screen.paint("2", f"  {text}"))
    while True:
        prompt = f"  {question}{f' [{default}]' if default and not secret else ''}: "
        answer = (getpass.getpass(prompt) if secret else input(prompt)).strip() or default
        problem = check(answer) if check else None
        if not problem:
            return answer
        screen.warn(problem)


def yes(question, default=True):
    answer = ask(f"{question} (yes or no)", "yes" if default else "no",
                 lambda a: None if a.lower() in ("y", "yes", "n", "no") else "Answer yes or no.")
    return answer.lower().startswith("y")


# ---------------------------------------------------------------- talking to the server

def find_ssh(name="ssh"):
    """Windows has its own ssh programs, which handle Windows paths and file permissions better than Git's."""
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / f"System32/OpenSSH/{name}.exe"
    found = str(system) if os.name == "nt" and system.exists() else shutil.which(name)
    if not found:
        raise Stop("ssh is not installed on this computer. On Windows: Settings > System > Optional features > OpenSSH Client.")
    return found


class Login:
    """One way into the server: an account at an address, with a key or a password."""

    def __init__(self, folder, user, host, port, key=None, password=None):
        self.folder, self.user, self.host, self.port = folder, user, host, port
        self.key, self.password = key, password

    def __str__(self):
        return f"{self.user}@{self.host}" + (f" port {self.port}" if self.port != 22 else "")

    def command(self, *extra):
        # Ignore this computer's own ssh settings, and recognize the server by the key it
        # showed at first, whichever address it is reached at.
        line = [find_ssh(), "-F", "none", "-p", str(self.port),
                "-o", f'UserKnownHostsFile="{(self.folder / "known_hosts").as_posix()}"', "-o", "HostKeyAlias=server",
                "-o", "StrictHostKeyChecking=accept-new", "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=15",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
        if self.password is None:
            line += ["-i", str(self.key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                     "-o", "PreferredAuthentications=publickey"]
        else:
            line += ["-o", "PreferredAuthentications=password,keyboard-interactive", "-o", "PubkeyAuthentication=no",
                     "-o", "NumberOfPasswordPrompts=1"]
        return [*line, *extra, f"{self.user}@{self.host}"]

    def environment(self):
        """ssh takes a password only from a person or from a program, so give it a program."""
        if self.password is None:
            return None
        if os.name == "nt":
            helper = self.folder / "askpass.cmd"
            helper.write_text('@"%PCPREP_PYTHON%" -I -c "import os, sys; sys.stdout.buffer.write(os.environ[\'PCPREP_ASKPASS\'].encode())"\n')
        else:
            helper = self.folder / "askpass.sh"
            helper.write_text('#!/bin/sh\nprintf "%s\\n" "$PCPREP_ASKPASS"\n')
            helper.chmod(0o700)
        return {**os.environ, "SSH_ASKPASS": str(helper), "SSH_ASKPASS_REQUIRE": "force",
                "DISPLAY": os.environ.get("DISPLAY", ":0"), "PCPREP_ASKPASS": self.password, "PCPREP_PYTHON": sys.executable}

    def run(self, script, *args, stdin=b"", check=True, show=None, timeout=None, errors_too=True):
        """Run a Bash script on the server and return (exit status, output).

        show: called with each piece of output as it arrives, for long steps. That includes
        error messages, ssh's own too, unless errors_too is False.
        """
        if isinstance(stdin, str):
            stdin = stdin.encode()
        # Encoded, so that no shell on the way can change it.
        code = base64.b64encode(script.encode()).decode()
        remote = f'bash -c "$(echo {code} | base64 -d)" pcprep ' + " ".join(shlex.quote(a) for a in args)
        # An answer that gets used must not have error messages mixed in.
        mixed = show and errors_too
        errors = subprocess.STDOUT if mixed else tempfile.TemporaryFile()
        process = subprocess.Popen([*self.command("-T"), remote], env=self.environment(),
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
        timer = threading.Timer(timeout, process.kill) if timeout else None
        if timer:
            timer.start()
        output = b""
        try:
            try:
                process.stdin.write(stdin)
                process.stdin.close()
            except OSError:
                pass  # ssh ended early; its message follows
            while piece := process.stdout.read1(65536):
                output += piece
                if show:
                    show(piece)
            status = process.wait()
        finally:
            process.kill()
            if timer:
                timer.cancel()
            if show:
                screen.rest()
        if not mixed:
            with errors:
                errors.seek(0)
                output += b"\n" + errors.read() if status else b""
        text = output.decode("utf-8", "replace").replace("\r\n", "\n").strip()
        if check and status:
            # Anything the script printed was already on the screen when it was shown.
            detail = "" if show else f"\n{text}"
            reason = "the connection failed or was lost" if status == 255 else f"exit {status}"
            raise Stop(f"A command on the server failed ({reason}).{detail}")
        return status, text

    def works(self):
        """(True, "") if this login works, else (False, why not)."""
        status, text = self.run("echo pcprep-ready", check=False, timeout=45)
        if status == 0 and text.endswith("pcprep-ready"):
            return True, ""
        return False, text or "no answer"

    def change_expired_password(self):
        """Many providers make you change the password at the first login. Do that."""
        new = "Vps-" + secrets.token_urlsafe(15)
        # Keep it: if the next minutes fail, it is the only way back in.
        note = self.folder / "login-password.txt"
        write_private(note, f"{self.user}: {new}\n")
        process = subprocess.Popen(self.command("-tt"), env=self.environment(), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        timer = threading.Timer(60, process.kill)
        timer.start()
        answers = [("current", self.password), ("new", new), ("new", new)]
        shown = b""
        try:
            while piece := process.stdout.read1(4096):
                shown += piece
                prompt = shown.decode("utf-8", "replace").lower().rstrip().rsplit("\n", 1)[-1]
                if answers and prompt.endswith("password:") and answers[0][0] in prompt:
                    process.stdin.write(answers.pop(0)[1].encode() + b"\n")
                    process.stdin.flush()
                    shown = b""
            process.wait()
        except OSError:
            pass
        finally:
            process.kill()
            timer.cancel()
        old, self.password = self.password, new
        worked, why = self.works()
        if not worked:
            self.password = old
            raise Stop(f"The provider's password has expired and could not be changed automatically ({why}).\n"
                       f"Log in once by hand, change it, and run this again: ssh {'-p %d ' % self.port if self.port != 22 else ''}"
                       f"{self.user}@{self.host}")
        screen.ok(f"The provider's password had expired. The new one is in {note} until that login is disabled.")


def write_private(path, text):
    path.touch(mode=0o600)
    path.write_text(text, encoding="utf-8")


def ssh_banner(host, port):
    """Whether an ssh server answers there: "open", "closed", or "unknown" for an unknown name."""
    try:
        with socket.create_connection((host, port), timeout=8) as connection:
            connection.settimeout(8)
            return "open" if connection.recv(4) == b"SSH-" else "closed"
    except socket.gaierror:
        return "unknown"
    except OSError:
        return "closed"


# ---------------------------------------------------------------- the questions

def local_tailscale():
    """This computer's Tailscale status, or None."""
    program = shutil.which("tailscale")
    for place in (r"C:\Program Files\Tailscale\tailscale.exe", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        program = program or (place if Path(place).exists() else None)
    if not program:
        return None
    try:
        status = json.loads(subprocess.run([program, "status", "--json"], capture_output=True, timeout=20, check=True).stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return status if status.get("BackendState") == "Running" else None


def tailnet_names(status):
    """The names of your devices, this computer included."""
    nodes = [(status or {}).get("Self") or {}, *((status or {}).get("Peer") or {}).values()]
    return {(node.get("DNSName") or "").split(".")[0] for node in nodes}


def git_setting(name):
    try:
        return subprocess.run(["git", "config", "--global", "--get", name], capture_output=True, text=True).stdout.strip()
    except OSError:
        return ""


def check_username(name):
    return None if USERNAME.fullmatch(name) and name != "root" else "Use small letters, digits, - and _, starting with a letter, and not root."


def check_accounts(text):
    if text == "none":
        return None
    bad = [name for name in text.split() if check_username(name)]
    return f"Not a valid account name: {', '.join(bad)}" if bad else None


def check_github(token):
    if not token:
        return None
    if not token.startswith("github_pat_"):
        return "A fine-grained token starts with github_pat_."
    request = urllib.request.Request("https://api.github.com/user", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "pcprep"})
    try:
        urllib.request.urlopen(request, timeout=20).close()
    except urllib.error.HTTPError as error:
        return f"GitHub rejected that token (HTTP {error.code})."
    except OSError as error:
        return f"Could not reach GitHub: {error}"
    return None


def check_console(password):
    return "Use at least 10 characters." if password and len(password) < 10 else None


def tailscale_key(text):
    """Turn what the user gave into a key that lets one machine join, or say what is wrong."""
    if text.startswith("tskey-auth-") or os.environ.get("TS_LOGIN_SERVER"):
        return text, None
    if not text.startswith("tskey-"):
        return None, "A Tailscale token or key starts with tskey-."
    os.environ["TS_API_TOKEN"] = text
    try:
        body = {"capabilities": {"devices": {"create": {"reusable": False, "ephemeral": False, "preauthorized": True}}},
                "expirySeconds": 7200, "description": "pcprep new_vps"}
        return tailscale_api.api_request("tailnet/-/keys", body)["key"], None
    except (ValueError, KeyError) as error:
        os.environ.pop("TS_API_TOKEN", None)
        return None, f"Tailscale did not accept that token: {error}"


def prepare_key(path):
    """Make the ssh key if needed, and return its public half."""
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        subprocess.run([find_ssh("ssh-keygen"), "-q", "-t", "ed25519", "-a", "100", "-N", "", "-C", f"{getpass.getuser()}@{socket.gethostname()}",
                        "-f", str(path)], check=True)
        screen.ok(f"Made an ssh key, {path}. It is your way into the server, so back it up.")
    unlocked = subprocess.run([find_ssh("ssh-keygen"), "-y", "-P", "", "-f", str(path)], capture_output=True, text=True)
    public = path.with_name(path.name + ".pub")
    text = public.read_text(encoding="utf-8").strip() if public.exists() else unlocked.stdout.strip()
    if not text:
        raise Stop(f"{public} is missing, and {path} has a passphrase. Make the public half: ssh-keygen -y -f {path} > {public}")
    if unlocked.returncode:
        agent = subprocess.run([find_ssh("ssh-add"), "-L"], capture_output=True, text=True).stdout
        if text.split()[1] not in agent:
            raise Stop(f"{path} has a passphrase. Unlock it for this session first: ssh-add {path}")
    return text.splitlines()[0]


def get_in(options, folder, saved):
    """Find a login that works. Return (admin login or None, provider login or None)."""
    key = Path(options.key).expanduser()
    addresses = [(saved["tailscale_ip"], 22)] if saved.get("tailscale_ip") else []
    addresses.append((options.host, options.port))
    if ssh_banner(*addresses[0]) == "closed":
        addresses.reverse()
    why = ""
    for host, port in addresses:
        admin = Login(folder, options.admin, host, port, key=key)
        worked, why = admin.works()
        if worked and admin.run("sudo -k -n true", check=False)[0] == 0:
            screen.ok(f"You can already log in as {admin}.")
            return admin, None
        if worked:
            screen.ok(f"You can already log in as {admin}, but not yet use sudo without a password.")
            return None, admin
        if "IDENTIFICATION HAS CHANGED" in why.upper():
            screen.warn("This is not the server that was at this address before. That is expected if you reinstalled it.\n"
                        "Otherwise, someone may be intercepting the connection.")
            if not yes("Did you reinstall it, or is it a new server?", default=False):
                raise Stop("Stopped, because the server's identity changed.")
            (folder / "known_hosts").unlink()
            saved.clear()
            return get_in(options, folder, saved)
    state = ssh_banner(options.host, options.port)
    if state == "unknown":
        raise Stop(f"There is no server named {options.host}. Check the address your provider sent you.")
    if state == "closed":
        raise Stop(f"Nothing answers ssh at {options.host} port {options.port}. Check the address, and that the server is on.\n"
                   "If this server is already set up, turn on Tailscale on this computer.")

    provider = Login(folder, options.login, options.host, options.port, key=key)
    worked, why = provider.works()
    if worked:
        screen.ok(f"Your ssh key works for the provider's login, {provider}.")
        return None, provider
    # An earlier run may have had to change the password.
    note = folder / "login-password.txt"
    changed = note.read_text(encoding="utf-8").strip() if note.exists() else ""
    known = [changed.split(": ", 1)[1]] if changed.startswith(options.login + ": ") else []
    known += [os.environ["VPS_LOGIN_PASSWORD"]] if os.environ.get("VPS_LOGIN_PASSWORD") else []
    for _ in range(len(known) + 3):
        provider.password = known.pop(0) if known else ""
        if not provider.password:
            provider.password = ask(f"Password for {provider}, from your provider (not shown)", secret=True)
        if not provider.password:
            raise Stop(f"A password is needed to log in as {provider}. Set VPS_LOGIN_PASSWORD, or run this in a terminal.")
        worked, why = provider.works()
        if worked:
            screen.ok(f"Logged in as {provider}.")
            return None, provider
        if "password" in why.lower() and ("expired" in why.lower() or "change" in why.lower()):
            provider.change_expired_password()
            return None, provider
        screen.warn(f"Could not log in as {provider}: {why.splitlines()[-1]}")
        if not known and not sys.stdin.isatty():
            break
    raise Stop(f"Could not log in to the server as {provider}. Check the login name (--login) and password.\n"
               "If your provider uses an ssh key instead of a password, name that key with --key.")


def choose(options, saved, name, question, default, check=None, why=""):
    """Take an answer from the command line, else the last run, else ask."""
    value = getattr(options, name) or saved.get(name)
    if not value:
        value = default if options.yes else ask(question, default, check, why=why)
    problem = check(value) if check else None
    if problem or not value:
        raise Stop(f"{question}: {problem or 'no answer given'}")
    setattr(options, name, value)
    saved[name] = value


def questions_before_login(options, saved):
    choose(options, saved, "login", "Provider's login name", "ubuntu", why="The account your provider made, often ubuntu or root.")
    choose(options, saved, "admin", "Your account name on the server", re.sub(r"[^a-z0-9_-]", "", getpass.getuser().lower()),
           check_username, "The account you will use from now on.")
    choose(options, saved, "key", "Your ssh key", str(HOME / ".ssh/id_ed25519_vps"),
           why="The file that lets you log in. It is made if missing. If you gave your provider an ssh key, use that one.")


def questions_after_login(options, saved, joined):
    def secret(variable, question, check, why):
        value = os.environ.get(variable, "")
        if value:
            problem = check(value)
            if problem:
                raise Stop(f"{variable}: {problem}")
            return value
        return "" if options.yes else ask(question, "", check, secret=True, why=why)

    choose(options, saved, "accounts", "Extra accounts, or none", ACCOUNTS, check_accounts,
           "More accounts on the server, for agents and deployments. They use your ssh key and can use sudo.")
    choose(options, saved, "git_name", "Your name, for Git commits", git_setting("user.name"))
    choose(options, saved, "git_email", "Your email, for Git commits", git_setting("user.email"))
    answers = {"github": secret("VPS_GITHUB_TOKEN", "GitHub token (not shown; Enter to skip)", check_github,
                                "Only to work on private repositories on the server. Make one that can read or write\n"
                                '"Contents": https://github.com/settings/personal-access-tokens/new'),
               "console": secret("VPS_CONSOLE_PASSWORD", "Password for your account (not shown; Enter to skip)", check_console,
                                 "For the provider's web console, your way in if ssh ever fails, and for Cockpit.\n"
                                 "It never works over ssh.")}

    answers["tailscale_key"] = ""
    if not options.no_tailscale:
        status = local_tailscale()
        while status is None:
            screen.warn("Tailscale is not connected on this computer. It lets you log in privately, so that ssh can be\n"
                        "closed to the internet. Install it from https://tailscale.com/download and sign in.")
            if options.yes or not sys.stdin.isatty():
                raise Stop("Connect Tailscale on this computer, or choose --no-tailscale to leave ssh open to the internet.")
            if not yes("Is Tailscale connected now? (no leaves ssh open to the internet)"):
                options.no_tailscale = True
                break
            status = local_tailscale()
    if not options.no_tailscale:
        taken = tailnet_names(status)
        free = next(name for name in ("vps", *(f"vps{n}" for n in range(2, 100))) if name not in taken)

        def check_name(name):
            if not TAILNET_NAME.fullmatch(name):
                return "Use small letters, digits and hyphens."
            return f"Another of your devices is already named {name}." if name in taken and not joined else None
        choose(options, saved, "name", "Name for this server", free, check_name, "What you will type to reach it: ssh that-name")
        given = os.environ.get("VPS_TAILSCALE_KEY", "")
        if joined and given.startswith("tskey-api-"):
            os.environ["TS_API_TOKEN"] = given
        if not joined:
            while True:
                given = given or ("" if options.yes else ask(
                    "Tailscale API token (not shown; Enter to approve in the browser instead)", secret=True,
                    why="Lets the server join your private network by itself, and stay. Generate an access token at\n"
                        "https://login.tailscale.com/admin/settings/keys and revoke it there when this is done."))
                if not given:
                    break
                answers["tailscale_key"], problem = tailscale_key(given)
                if not problem:
                    break
                if options.yes or not sys.stdin.isatty():
                    raise Stop(f"VPS_TAILSCALE_KEY: {problem}")
                screen.warn(problem)
                given = ""
    return answers


# ---------------------------------------------------------------- the steps

def apps_on(login):
    """Programs of yours that the server already runs."""
    script = r"""
systemctl list-units --type=service --state=running --plain --no-legend 2>/dev/null | while read -r unit _; do
    case $unit in cloudflared.service|pcprep-*|ssh*|user@*) continue ;; esac
    case $(systemctl show --property=FragmentPath --value "$unit") in /etc/systemd/system/*) echo "${unit%.service}" ;; esac
done
"""
    return login.run(script, check=False)[1].split()


def make_account(provider, options, public_key):
    """Step 1, with the provider's login."""
    folder = provider.run("mktemp -d")[1]
    for name in ("add_user.sh", "vps_first_login.sh"):
        data = (HERE / name).read_bytes().replace(b"\r\n", b"\n")
        provider.run('cat > "$1/$2"', folder, name, stdin=data)
    run = 'bash "$1/vps_first_login.sh" "$2" "$3"; status=$?; rm -rf -- "$1"; exit $status'
    if provider.run("id -u")[1] != "0":
        passwordless = provider.run("sudo -k -n true", check=False)[0] == 0
        password = "" if passwordless else provider.password or os.environ.get("VPS_LOGIN_PASSWORD") or ask(
            f"Password of {provider.user}, for sudo (not shown)", secret=True)
        sudo = "sudo -n" if passwordless else "sudo -S -p ''"
        run = run.replace("bash ", f"{sudo} bash ", 1)
        provider.run(run, folder, options.admin, public_key, show=screen.server, stdin=password + "\n")
    else:
        provider.run(run, folder, options.admin, public_key, show=screen.server)
    admin = Login(provider.folder, options.admin, provider.host, provider.port, key=Path(options.key).expanduser())
    worked, why = admin.works()
    if not worked:
        raise Stop(f"The account was made, but logging in as {admin} with your key failed: {why}\n"
                   "Nothing is locked: the provider's login still works.")
    return admin


def download(admin, options):
    if admin.run(f"systemctl is-active {JOB} || :")[1] == "active":
        # Bash reads a script as it runs it, so do not change one that is running.
        screen.ok("Setup is already running on the server, with the copy it has.", "server")
        return
    script = r"""
set -eu
if ! command -v git >/dev/null; then
    command -v cloud-init >/dev/null && cloud-init status --wait >/dev/null || :
    sudo apt-get -qq update && sudo apt-get -qq -y -o DPkg::Lock::Timeout=600 install git
fi
mkdir -p ~/GitHubSrc
cd ~/GitHubSrc
if [ -d pcprep/.git ]; then
    cd pcprep
    git fetch --quiet origin "$2"
    git merge --ff-only --quiet FETCH_HEAD || {
        echo "The copy of pcprep on the server has changes of its own. Look at ~/GitHubSrc/pcprep there."; exit 1; }
else
    GIT_TERMINAL_PROMPT=0 git clone --quiet --branch "$2" "$1" pcprep
    cd pcprep
fi
git log -1 --format='%h %s'
"""
    screen.ok("pcprep is at " + admin.run(script, options.repository, options.branch)[1], "server")


def join_tailscale(admin, options, key):
    """Step 3. Returns the login over Tailscale, which every later step uses."""
    script = fr"""
set -eu
name=$1
cd {UBUNTU}
export TS_LOGIN_SERVER=${{2:-}}
if ! command -v tailscale >/dev/null; then
    . ./bootstrap_options.sh
    trap resume_automatic_updates EXIT
    pause_automatic_updates
    bash install_tailscale.sh --boot 1
fi
key=$(cat)
if [ -n "$key" ]; then
    file=/run/pcprep-tailscale-key
    printf '%s' "$key" | sudo sh -c "umask 077; cat > $file"
    export TS_AUTHKEY_FILE=$file
fi
status=0
bash vps_tailscale_join.sh "$name" || status=$?
sudo rm -f /run/pcprep-tailscale-key
# 2 means that settings in Tailscale's admin console are left, which come next.
[ $status = 2 ] || exit $status
"""
    opened = []
    seen = b""

    def watch(piece):
        nonlocal seen
        screen.server(piece)
        seen += piece
        link = re.search(rb"(https?://\S*(?:tailscale\.com/a|/register)/\S+)\s", seen)
        if link and not opened and not key:
            opened.append(True)
            webbrowser.open(link[1].decode())
            screen.line("ask", f"Approve this server in the browser window that just opened. Waiting for that. If none did, open\n{link[1].decode()}")

    status = server_tailscale(admin)
    if not status or status.get("BackendState") != "Running":
        admin.run(script, options.name, os.environ.get("TS_LOGIN_SERVER", ""), stdin=key, show=watch, timeout=1200)
        status = server_tailscale(admin)
    if not status or status.get("BackendState") != "Running":
        raise Stop("The server did not join Tailscale.")
    if admin.run('echo "${SSH_CONNECTION##* }"')[1] != "22":
        raise Stop("ssh on this server uses a port other than 22, which this script cannot close. Use --no-tailscale.")
    address = status["Self"]["TailscaleIPs"][0]
    private = Login(admin.folder, options.admin, address, 22, key=admin.key)
    for _ in range(6):
        worked, why = private.works()
        if worked:
            break
        time.sleep(5)
    else:
        raise Stop(f"The server joined Tailscale as {address}, but this computer cannot reach it there ({why}).\n"
                   "Check that both are on the same Tailscale account: https://login.tailscale.com/admin/machines\n"
                   "Then run this again, or add --no-tailscale to leave ssh open to the internet.")
    screen.ok(f"The server is on your private network as {status['Self']['DNSName'].rstrip('.') or address}.", "server")
    if finish_tailscale(status, options.name) and status["Self"].get("KeyExpiry"):
        left_to_do.append(f"Turn off key expiry for {options.name}, or it locks you out on {status['Self']['KeyExpiry'][:10]}:\n"
                          "https://login.tailscale.com/admin/machines")
    return private, status


def finish_tailscale(status, name):
    """Settings in Tailscale's admin console. True if some are left for the user."""
    said = io.StringIO()
    try:
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            left = tailscale_api.admin_settings(status, name) != 0
        for text in said.getvalue().splitlines():
            screen.note(text)
        return left
    except ValueError as error:
        screen.warn(str(error))
        return True


def server_tailscale(admin):
    status, text = admin.run("command -v tailscale >/dev/null && tailscale status --json --peers=false", check=False)
    try:
        return json.loads(text) if status == 0 else None
    except ValueError:
        return None


def environment_file(values):
    """The format systemd reads. Passed this way, no secret appears in a command line or stays on the disk."""
    lines = []
    for name, value in values.items():
        if "\n" in value:
            raise Stop(f"{name} must be one line.")
        lines.append(f'{name}="' + re.sub(r'([\\"$`])', r"\\\1", value) + '"\n')
    return "".join(lines)


def set_up(admin, options, answers):
    """Step 4. It runs on the server by itself, and this computer only watches."""
    values = {"VPS_ACCOUNTS": options.accounts, "user_name": options.git_name, "user_email": options.git_email,
              "VPS_GITHUB_TOKEN": answers["github"], "NO_NET": "0", "VPS_GUIDED": "1"}
    start = fr"""
set -eu
umask 077
mkdir -p ~/.pcprep
values=$(cat)
if systemctl is-active --quiet {JOB}; then echo running; exit 0; fi
sudo systemctl reset-failed {JOB} 2>/dev/null || :
# After an upgrade, needrestart restarts services that use old libraries. Not this one.
sudo mkdir -p /etc/needrestart/conf.d
echo '$nrconf{{override_rc}}{{qr(^{JOB})}} = 0;' | sudo tee /etc/needrestart/conf.d/{JOB}.conf >/dev/null
rm -f ~/.pcprep/setup.exit
# One log for each run, the newest also as setup.log.
log=setup-$(date +%Y%m%d-%H%M%S).log
: > ~/.pcprep/$log
ln -sfn $log ~/.pcprep/setup.log
cat > ~/.pcprep/setup.sh <<'EOF'
bash "$HOME/GitHubSrc/pcprep/ubuntu/prepare_new_vps.sh" >> "$HOME/.pcprep/setup.log" 2>&1 </dev/null
echo $? > "$HOME/.pcprep/setup.exit"
sudo rm -f /etc/needrestart/conf.d/{JOB}.conf
EOF
file=/run/{JOB}.env
printf '%s\n' "$values" | sudo sh -c "umask 077; cat > $file"
sudo systemd-run --quiet --collect --unit={JOB} --service-type=exec --property=User="$(id -un)" \
    --property=WorkingDirectory="$HOME" --property=EnvironmentFile=$file --property=UMask=0022 \
    --setenv=SSH_CONNECTION="$SSH_CONNECTION" bash "$HOME/.pcprep/setup.sh"
sudo rm -f $file
echo started
"""
    follow = fr"""
tail -c "+$(($1 + 1))" -f ~/.pcprep/setup.log 2>/dev/null &
trap "kill $!" EXIT
# An upgrade can restart systemd itself, so one unanswered question does not mean it ended.
missing=0
while [ ! -e ~/.pcprep/setup.exit ] && [ $missing -lt 10 ]; do
    if systemctl is-active --quiet {JOB}; then missing=0; else missing=$((missing + 1)); fi
    sleep 2
done
sleep 2
"""
    if admin.run(start, stdin=environment_file(values))[1].endswith("running"):
        screen.note("Setup is already running on the server. Following it.", "server")
    received = 0

    def watch(piece):
        nonlocal received
        received += len(piece)
        screen.server(piece)

    failures = 0
    while True:
        before = received
        status, _ = admin.run(follow, str(received), check=False, show=watch, errors_too=False)
        if status != 255:
            break
        failures = 1 if received > before else failures + 1
        if failures > 40:
            raise Stop("The connection was lost for too long. Setup continues on the server. Run this again to follow it.")
        screen.warn("The connection was lost. Setup continues on the server. Reconnecting.")
        time.sleep(10)
    code = admin.run("cat ~/.pcprep/setup.exit 2>/dev/null || echo none")[1]
    if code not in ("0", "2"):
        why = "It was interrupted, perhaps by a restart." if code == "none" else f"prepare_new_vps.sh ended with status {code}."
        raise Stop(f"Setup did not finish. {why} The reason is in the last lines above, and in ~/.pcprep/setup.log on the server.\n"
                   "You can still log in as before. Fix the problem and run this again.")
    if code == "2":
        left_to_do.append(f"GitHub access failed. On the server, try again: bash {UBUNTU}/vps_setup_git.sh")


def confirm(admin):
    """If hardened settings wait to be confirmed, confirm them from this new login."""
    script = """
set -eu
[ -e /run/pcprep-vps-pending ] || exit 0
folder=$(sudo cat /run/pcprep-vps-pending)
sudo /usr/bin/python3 "$folder/vps_access.py" confirm "$folder" "$SSH_CONNECTION"
"""
    admin.run(script, show=screen.server)


def keep_settings(admin):
    """Step 5. A new login proves that the hardened settings let you in."""
    in_force = "sudo sshd -T | grep -qx 'passwordauthentication no' && sudo ufw status | grep -qx 'Status: active'"
    confirm(admin)
    if admin.run(in_force, check=False)[0]:
        # This computer was away for more than 10 minutes, so the server undid them.
        screen.note("The server had already restored its old settings. Hardening it again.", "server")
        status, _ = admin.run(f'sudo --preserve-env=SSH_CONNECTION bash "{UBUNTU}/vps_harden.sh"', check=False, show=screen.server)
        if status not in (0, 2):
            raise Stop("Hardening failed. The reason is above. You can still log in as before.")
        confirm(admin)
        admin.run(in_force)
    screen.ok("The server accepts ssh keys only, and its firewall is on.", "server")


def disable_provider_login(admin, options):
    note = admin.folder / "login-password.txt"
    if options.login == options.admin:
        if note.exists():
            left_to_do.append(f"The password of {options.admin} was changed. Keep it somewhere safe. It is in {note}")
        return
    script = r"""
set -eu
entry=$(getent passwd -- "$1") || exit 0
if [ "$(id -u -- "$1")" = 0 ]; then
    sudo passwd --quiet --lock root
    exit 0
fi
# On a server that is already in use, the account may have a job.
if sudo grep -qsiE "^[[:space:]]*Match[[:space:]]+User[[:space:]]+$1([[:space:]]|$)" /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*; then
    echo "it has its own rules in /etc/ssh"; exit 0
fi
if sudo grep -qsxE "User=$1" /etc/systemd/system/*.service || sudo test -s "/var/spool/cron/crontabs/$1" ||
    ps -o comm= -u "$1" | grep -qvE '^(sshd.*|systemd|\(sd-pam\)|dbus-daemon)$'; then
    echo "it runs programs"; exit 0
fi
if [ "$(printf %s "$entry" | cut -d: -f7)" != /usr/sbin/nologin ]; then
    sudo usermod --lock --expiredate 1 --shell /usr/sbin/nologin "$1"
fi
# Take its rights away too.
for group in sudo admin lxd; do
    if id -nG -- "$1" | tr ' ' '\n' | grep -qx $group; then sudo gpasswd --delete "$1" $group >/dev/null; fi
done
rules=/etc/sudoers.d/90-cloud-init-users
if sudo test -f $rules && ! sudo grep -vE '^[[:space:]]*(#|$)' $rules | grep -qv "^$1[[:space:]]"; then
    sudo rm -- $rules
fi
"""
    kept = admin.run(script, options.login)[1]
    if kept:
        screen.warn(f"The provider's login, {options.login}, was left alone, because {kept}.", "server")
        left_to_do.append(f"If {options.login} is no longer needed on the server: sudo usermod --lock --expiredate 1 {options.login}")
    else:
        screen.ok(f"The provider's login, {options.login}, is disabled.", "server")
        note.unlink(missing_ok=True)


def close_public_ssh(admin, options):
    """Over Tailscale. The server opens ssh again by itself unless a new login cancels that."""
    close = fr"""
set -eu
if sudo ufw status | grep -qE '^(22|22/tcp|OpenSSH)( \(v6\))? +(ALLOW|LIMIT)( IN)? +Anywhere'; then
    sudo systemctl stop pcprep-reopen-ssh.timer 2>/dev/null || :
    sudo systemd-run --quiet --collect --unit=pcprep-reopen-ssh --on-active=5min bash "{UBUNTU}/enable_ssh.sh" --enable
fi
sudo --preserve-env=SSH_CONNECTION bash {UBUNTU}/enable_ssh.sh --disable
"""
    admin.run(close, show=screen.server)
    admin.run("sudo systemctl stop pcprep-reopen-ssh.timer 2>/dev/null || :")
    if ssh_banner(options.host, options.port) == "open" and options.host != admin.host:
        status = local_tailscale() or {}
        names = tailnet_names(status) | {(n.get("DNSName") or "").rstrip(".") for n in (status.get("Peer") or {}).values()}
        if options.host not in names:
            raise Stop(f"ssh still answers at {options.host}, although the server's firewall blocks it. Check your provider's firewall.")
    screen.ok("ssh is closed to the internet. Only your Tailscale devices can log in.", "server")


def restart(admin, private):
    """Step 7. If Tailscale does not come back, vps_ssh_guard.py opens ssh again, for keys only."""
    before = admin.run("cat /proc/sys/kernel/random/boot_id")[1]
    admin.run("sudo systemctl reboot", check=False, timeout=30)
    screen.note("Restarting. This takes a minute or two.", "server")
    deadline = time.monotonic() + 480
    while time.monotonic() < deadline:
        time.sleep(5)
        status, text = admin.run("cat /proc/sys/kernel/random/boot_id", check=False, timeout=30)
        if status == 0 and text != before:
            screen.ok("The server restarted, and you can log in.", "server")
            return
    way_back = ("If Tailscale is the problem, ssh opens to the internet about 12 minutes after the server starts. "
                "Run this again then.\n" if private else "")
    raise Stop(f"The server has not come back after restarting. {way_back}Otherwise, look at it in your provider's web console.")


def report(admin, trusted, login):
    trust = r"""
# The address you came from at first is yours, so the report need not warn about it.
address=${1:-}
file=~/.config/vps_sec_check/trusted_networks
if [ -n "$address" ] && ! grep -qsF -- "$address" "$file"; then
    mkdir -p "${file%/*}"
    echo "$address  # the computer that ran new_vps.py" >> "$file"
fi
"""
    admin.run(trust, trusted)
    color = "PCPREP_COLOR=1 " if screen.color else ""
    status, _ = admin.run(f"{color}VPS_SEC_UTF8=1 bash {UBUNTU}/vps_sec_check.sh", check=False, show=screen.raw)
    if status in (1, 2, 3):
        left_to_do.append({1: "Read the warnings in the security report above.",
                           2: "Look into the CRITICAL items in the security report above." +
                              (" Logins as root today were this script's own." if login == "root" else ""),
                           3: "Some checks in the security report above could not run. Read why."}[status])
    elif status:
        raise Stop(f"The security report failed (exit {status}).")


def own_network(address):
    """The network to trust for your address: itself, or for IPv6 the home's /64.
    "" for Tailscale and this machine, which the report trusts anyway."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return ""
    if ip.is_loopback or any(ip in ipaddress.ip_network(net) for net in ("100.64.0.0/10", "fd7a:115c:a1e0::/48")):
        return ""
    return str(ipaddress.ip_network(f"{ip}/{64 if ip.version == 6 else 32}", strict=False))


def add_ssh_names(options, status):
    """Let `ssh vps` work on this computer."""
    path = HOME / ".ssh/config"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    known = {name for line in re.findall(r"(?im)^\s*Host\s+(.+)$", text) for name in line.split()}
    if status:
        node = status["Self"]
        names_work = (status.get("CurrentTailnet") or {}).get("MagicDNSEnabled", True)
        target = names_work and (node.get("DNSName") or "").rstrip(".") or node["TailscaleIPs"][0]
        port, base = 22, options.name
    else:
        target, port = options.host, options.port
        base = options.name or "vps"
    logins = {base: options.admin}
    if options.accounts != "none":
        logins.update({f"{base}-{name.split('_')[-1]}": name for name in options.accounts.split()})
    key = Path(options.key).expanduser().as_posix().replace(HOME.as_posix(), "~", 1)
    places = {alias: (user, target, port, "") for alias, user in logins.items()}
    if status and options.host not in (target, base):
        places[f"{base}-rescue"] = (options.admin, options.host, options.port, "# Answers only while Tailscale does not work on the server.\n")
    rescue = re.compile(rf"(?m)^(Host {re.escape(base)}-rescue\n  HostName )(\S+)$")
    old = rescue.search(text)
    if status and old and old[2] != options.host:  # this name was another server's before
        text = rescue.sub(lambda match: match[1] + options.host, text)
        path.write_bytes(text.encode())
        screen.ok(f"{base}-rescue in {path} now leads to {options.host}.")
    added = ""
    for alias, (user, host, number, comment) in places.items():
        if alias not in known:
            added += (f"\n{comment}Host {alias}\n  HostName {host}\n  User {user}\n" + (f"  Port {number}\n" if number != 22 else "") +
                      f"  IdentityFile {key}\n  IdentitiesOnly yes\n")
    if added:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if path.exists():
            shutil.copy2(path, path.with_name("config.before-new_vps"))
        with path.open("a", encoding="utf-8", newline="\n") as file:
            file.write(f"\n# Added by pcprep new_vps.py\n{added.lstrip()}")
        path.chmod(0o600)
        screen.ok(f"Added to {path}: {', '.join(a for a in places if a not in known)}")
    if base in known:
        # An entry of your own. It may be for another server.
        shown = subprocess.run([find_ssh(), "-F", str(path), "-G", base], capture_output=True, text=True).stdout.splitlines()
        if not {f"hostname {target}", f"hostname {options.name}"} & set(shown):
            screen.warn(f"{path} already has an entry for {base} that leads elsewhere, so it was left alone.")
            return f"-i {key} " + (f"-p {port} " if port != 22 else "") + f"{options.admin}@{target}"
    return base


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("host", help="the server's address, from your provider")
    parser.add_argument("--port", type=int, default=22, help="ssh port at that address (default 22)")
    parser.add_argument("--login", help="the provider's login name, such as ubuntu or root")
    parser.add_argument("--admin", help="your account name on the server")
    parser.add_argument("--key", help="your ssh key (default ~/.ssh/id_ed25519_vps)")
    parser.add_argument("--name", help="the server's name on Tailscale (default vps)")
    parser.add_argument("--accounts", help=f'extra accounts, or "none" (default "{ACCOUNTS}")')
    parser.add_argument("--git-name", help="your name, for Git commits on the server")
    parser.add_argument("--git-email", help="your email, for Git commits on the server")
    parser.add_argument("--no-tailscale", action="store_true", help="skip Tailscale and leave ssh open to the internet, with keys only")
    parser.add_argument("--no-restart", action="store_true", help="do not restart the server")
    parser.add_argument("--verbose", action="store_true", help="show everything that the server prints")
    parser.add_argument("--yes", action="store_true", help="ask nothing: use the options given, saved answers and defaults")
    parser.add_argument("--repository", default=REPOSITORY, help=argparse.SUPPRESS)
    parser.add_argument("--branch", default="master", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.host.startswith("-") or not re.fullmatch(r"[A-Za-z0-9_.:-]+", options.host):
        parser.error("the address should be a name or an IP address, without user@ or a path")

    folder = HOME / ".pcprep/vps" / re.sub(r"[^A-Za-z0-9.-]", "_", f"{options.host}" + (f"_{options.port}" if options.port != 22 else ""))
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    log = folder / f"{datetime.datetime.now():%Y%m%d-%H%M%S}.log"
    screen.log = log.open("w", encoding="utf-8")
    memory = folder / "answers.json"
    saved = json.loads(memory.read_text(encoding="utf-8")) if memory.exists() else {}

    def remember():
        write_private(memory, json.dumps(saved, indent=2) + "\n")

    try:
        screen.verbose = options.verbose
        screen.write(screen.paint("1", f"Setting up {options.host}"))
        screen.write(f"Log: {log}")
        for text in re.findall(r"(?m)^  \d\. .*$", __doc__):
            screen.write(screen.paint("2", text))
        screen.title("Questions")
        questions_before_login(options, saved)
        public_key = prepare_key(Path(options.key).expanduser())
        admin, provider = get_in(options, folder, saved)
        # A later run may come over Tailscale, so remember the address of the first one.
        saved["trusted"] = saved.get("trusted") or own_network((admin or provider).run('echo "${SSH_CONNECTION%% *}"')[1])
        joined = bool(admin and (server_tailscale(admin) or {}).get("BackendState") == "Running")
        answers = questions_after_login(options, saved, joined)
        remember()
        used = apps_on(admin or provider)
        if used:
            # Setting up a live server again is fine, but restarting it is for its owner to time.
            screen.warn(f"This server already runs {', '.join(used)}. Packages will be upgraded, but it will not be restarted.", "server")
            options.no_restart = True
        if not options.yes:
            screen.write()
            screen.write(f"  On this computer: add {options.name or 'vps'} to ~/.ssh/config." if not used else "  On this computer: nothing new.")
            screen.write(f"  On the server: the eight steps above" + (", with one restart near the end." if not options.no_restart else "."))
            if not yes("That is all. Start?", default=not used):
                raise Stop("Nothing was set up.")

        screen.title("1/8  Make your account")
        if admin:
            screen.ok(f"{options.admin} already works.")
        else:
            admin = make_account(provider, options, public_key)
            screen.ok(f"You can log in as {admin} with your key.")
        if answers["console"]:
            admin.run("sudo chpasswd", stdin=f"{options.admin}:{answers['console']}\n")
            screen.ok(f"Set the password of {options.admin}, for the provider's console and Cockpit.", "server")

        screen.title("2/8  Download pcprep")
        download(admin, options)

        screen.title("3/8  Join Tailscale")
        status = None
        if options.no_tailscale:
            screen.note("Skipped (--no-tailscale).")
        else:
            admin, status = join_tailscale(admin, options, answers["tailscale_key"])
            saved["tailscale_ip"] = admin.host
            remember()

        screen.title("4/8  Set up the server (about 30 minutes)")
        if admin.run(f"systemctl is-active {JOB} || :")[1] != "active":
            confirm(admin)  # what an interrupted run left
        set_up(admin, options, answers)

        screen.title("5/8  Keep the new settings")
        keep_settings(admin)

        screen.title("6/8  Close the old doors")
        disable_provider_login(admin, options)
        if options.no_tailscale:
            screen.note("ssh stays open to the internet, with keys only (--no-tailscale).")
        else:
            close_public_ssh(admin, options)

        screen.title("7/8  Restart")
        first = admin.run("test -e ~/.pcprep/restarted || echo yes")[1] == "yes"
        needed = admin.run("test ! -e /run/reboot-required || echo yes")[1] == "yes"
        if first and not options.no_restart:
            restart(admin, private=not options.no_tailscale)
            admin.run("mkdir -p ~/.pcprep && touch ~/.pcprep/restarted")
        elif needed or first:
            screen.note("Left for you.")
            left_to_do.append("Restart the server when it suits you: sudo reboot")
        else:
            screen.ok("Not needed.")

        screen.title("8/8  Check security")
        report(admin, saved["trusted"], options.login)
        if admin.run('sudo passwd --status "$USER"')[1].split()[1:2] != ["P"]:
            left_to_do.append(f"Set a password for the provider's web console, your last way in if ssh ever fails: sudo passwd {options.admin}")
        name = add_ssh_names(options, status)
    except Stop as stop:
        return failed(str(stop), log)
    except KeyboardInterrupt:
        return failed("You stopped it. Anything already running on the server carries on.", log, 130)
    except Exception as error:  # noqa: BLE001 - whatever it is, say how to go on
        screen.record(traceback.format_exc())
        return failed(f"A mistake in this script, or something unforeseen: {type(error).__name__}: {error}\nThe log has the details.", log)
    finally:
        for name_ in ("askpass.cmd", "askpass.sh"):
            (folder / name_).unlink(missing_ok=True)

    screen.title(f"Done in {clock(time.monotonic() - screen.started)} minutes")
    screen.summary()
    screen.write(f"\nLog in:          {screen.paint('1', f'ssh {name}')}")
    if not options.no_tailscale:
        screen.write(f"If it fails:     turn on Tailscale on this computer. If Tailscale fails on the server, ssh {name.split()[-1]}-rescue works 10 minutes later."
                     if " " not in name else "If it fails:     turn on Tailscale on this computer.")
    deploy = next((a for a in options.accounts.split() if a.endswith("deploy")), None)
    screen.write(f"Host websites:   vpsman setup --server {name}-deploy" if deploy and " " not in name else "Host websites:   vpsman setup")
    screen.write("                 (https://github.com/sytelus/vpsman)")
    if os.environ.get("TS_API_TOKEN"):
        left_to_do.append("Revoke the Tailscale API token you made: https://login.tailscale.com/admin/settings/keys")
    for item in left_to_do:
        screen.line("todo", item, "you")
    where_logs(log)
    return 0


def failed(why, log, code=1):
    screen.rest()
    if screen.steps:
        screen.summary(failed=True)
    screen.write()
    screen.line("fail", why)
    screen.write("\nTo continue, run the same command again:")
    screen.write("  " + (subprocess.list2cmdline if os.name == "nt" else shlex.join)(["python" if os.name == "nt" else "python3", *sys.argv]))
    where_logs(log)
    return code


def where_logs(log):
    screen.write(screen.paint("2", f"\nLogs, here:          {log}"))
    screen.write(screen.paint("2", "Logs, on the server: ~/.pcprep/ (setup), /var/log/vps_setup_backup_*.log (hardening), journalctl -u pcprep-ssh-guard"))


if __name__ == "__main__":
    sys.exit(main())
