#!/usr/bin/env python3
"""Report VPS exposure locally or check the operator's own origin from a workstation."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request

# DHCP clients listen on these UDP ports to get the server's address.
DHCP_CLIENT_PORTS = {"68", "546"}


def use_color(stream=sys.stdout):
    # vps_harden.sh sets PCPREP_COLOR because its output passes through tee.
    if os.environ.get("NO_COLOR"):
        return False
    return os.environ.get("PCPREP_COLOR") == "1" or stream.isatty()


def critical(message, stream=sys.stdout):
    text = f"CRITICAL: {message}"
    print(f"\033[1;31m{text}\033[0m" if use_color(stream) else text, file=stream, flush=True)


def warning(message):
    text = f"WARNING: {message}"
    print(f"\033[1;33m{text}\033[0m" if use_color() else text, flush=True)


def public_bind(address, private_ips=()):
    host = address.rsplit(":", 1)[0].strip("[]").split("%")[0]
    if host == "*":
        return True
    try:
        ip = ipaddress.ip_address(host)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        return not ip.is_loopback and str(ip) not in private_ips
    except ValueError:
        return True


def ssh_ports():
    config = subprocess.check_output(["sshd", "-T"], text=True)
    return {line.split()[1] for line in config.splitlines() if line.startswith("port ")}


def classify(row, ssh):
    """Return "ssh", "dhcp", "critical" or "warning" for one public `ss -ltunp` row."""
    fields = row.split()
    netid, port = fields[0], fields[4].rsplit(":", 1)[-1]
    process = " ".join(fields[6:])
    if netid == "tcp" and port in ssh and ('"sshd"' in process or '"systemd"' in process):
        return "ssh"
    if netid == "udp" and port in DHCP_CLIENT_PORTS:
        return "dhcp"
    return "critical" if netid == "tcp" else "warning"


def published_ports(ports, private_ips=()):
    """Docker port mappings that listen on a non-loopback address."""
    return [mapping.strip() for mapping in ports.split(",")
            if "->" in mapping and public_bind(mapping.split("->")[0].strip(), private_ips)]


def local_docker_ports():
    cli = shutil.which("docker")
    if not Path("/var/run/docker.sock").exists():
        if cli:
            print("No local Docker socket. Checking for a running daemon.")
            state = subprocess.run(["systemctl", "is-active", "--quiet", "docker.service"])
            if state.returncode == 0:
                raise ValueError("Docker is active with a nonstandard socket. Its published ports could not be checked.")
            if state.returncode not in (3, 4):  # inactive or absent
                state.check_returncode()
        return ""
    if not cli:
        raise ValueError("Docker socket exists but the Docker CLI is unavailable to check published ports.")
    return subprocess.check_output([cli, "--host", "unix:///var/run/docker.sock", "ps",
                                    "--format", "{{.Names}}\t{{.Ports}}"], text=True)


def inbound_translations(ruleset, tail_ips):
    """Follow inbound nftables jumps to destination NAT, including container DNAT without a socket."""
    rules = {}
    pending = []
    for item in ruleset["nftables"]:
        if "chain" in item and item["chain"].get("hook") == "prerouting":
            chain = item["chain"]
            pending.append((chain["family"], chain["table"], chain["name"]))
        if "rule" in item:
            rule = item["rule"]
            rules.setdefault((rule["family"], rule["table"], rule["chain"]), []).append(rule["expr"])
    visited = set()
    while pending:
        key = pending.pop()
        if key in visited:
            continue
        visited.add(key)
        for expressions in rules.get(key, []):
            private = False
            for expr in expressions:
                match = expr.get("match", {})
                left, right = match.get("left"), match.get("right")
                if match.get("op") != "==" or not isinstance(left, dict) or not isinstance(right, str):
                    continue
                if left.get("meta", {}).get("key") == "iifname" and right in ("lo", "tailscale0"):
                    private = True
                if left.get("payload", {}).get("field") == "daddr" and not public_bind(f"[{right}]:0", tail_ips):
                    private = True
            if private:
                continue
            for expr in expressions:
                if "dnat" in expr or "redirect" in expr:
                    yield "Possible incoming port translation in " + " ".join(key)
                target = expr.get("jump") or expr.get("goto")
                if target:
                    pending.append((*key[:2], target["target"]))


def local_ingress(status, tail_ips):
    """Check local TCP/UDP exposure. A listener alone does not bypass a filtering firewall."""
    sockets = subprocess.check_output(["ss", "-H", "-ltunp"], text=True)
    unfiltered = []
    udp_owners = {}
    for row in sockets.splitlines():
        proto, _, _, _, endpoint, _, *owner = row.split()
        if not public_bind(endpoint, tail_ips):
            continue
        port = endpoint.rsplit(":", 1)[1]
        owners = set(re.findall(r'\("([^"]+)",pid=', " ".join(owner)))
        if proto == "udp":
            udp_owners.setdefault(port, set()).update(owners or {"unknown"})
            if owners == {"tailscaled"} or (port in DHCP_CLIENT_PORTS and
                    owners and owners <= {"systemd-network", "NetworkManager", "dhclient", "dhcpcd"}):
                continue
        unfiltered.append(f"{proto} {endpoint}")
    active = status.splitlines()[:1] == ["Status: active"]
    policy = re.search(r"^Default: (\w+) \(incoming\), \w+ \(outgoing\), (\w+) \(routed\)", status, re.M)
    if active and not policy:
        raise ValueError("Cannot read UFW's incoming and routed defaults.")
    filtered = active and policy[1] in ("deny", "reject")
    reasons = []
    if active:
        print(f"UFW is active: {policy[1]} incoming, {policy[2]} routed.")
        if policy[1] not in ("deny", "reject") or policy[2] not in ("deny", "reject", "disabled"):
            reasons.append("UFW permits unmatched incoming or forwarded traffic.")
        for raw in status.splitlines():
            rule = raw.partition("#")[0].strip()
            match = re.fullmatch(r"(.+?)\s+(ALLOW|LIMIT)(?: (IN|OUT|FWD))?\s+(.+)", rule)
            if not match or match[3] == "OUT":
                continue
            dest, _, direction, source = match.groups()
            ingress = source if direction == "FWD" else dest
            if re.search(r"\bon (tailscale0|lo)(?:\s|$)", ingress):
                continue
            port = re.fullmatch(r"(\d+)/udp(?: \(v6\))?(?: on \S+)?(?: \(v6\))?", dest)
            if direction != "FWD" and port and udp_owners.get(port[1]) == {"tailscaled"} and tail_ips:
                print(f"UFW allows UDP/{port[1]} for tailscaled's encrypted transport.")
                continue
            reasons.append("UFW permits " + rule)
    elif status.splitlines()[:1] == ["Status: inactive"]:
        print("UFW is inactive. Checking which addresses actually listen.")
    else:
        raise ValueError("Unrecognized UFW status.")
    if unfiltered:
        print(("Non-tailnet bindings behind UFW's incoming default: " if filtered else
               "Non-tailnet service bindings: ") + ", ".join(unfiltered))
        if not filtered:
            reasons.append("These listeners have no deny-by-default UFW filter.")
    for line in local_docker_ports().splitlines():
        name, _, ports = line.partition("\t")
        mappings = published_ports(ports, tail_ips)
        if mappings:
            reasons.append(f"Docker publishes {name} outside the tailnet: {', '.join(mappings)}")
    ruleset = json.loads(subprocess.check_output(["nft", "-j", "list", "ruleset"], text=True))
    reasons.extend(sorted(set(inbound_translations(ruleset, tail_ips))))
    for reason in reasons:
        print(reason)
    if not reasons:
        print("No public service port identified in local UFW rules, socket bindings, Docker publications or inbound NAT.")
    return bool(reasons)


def blocked_by_ufw(protocol, port):
    """Whether UFW certainly keeps the internet from this port."""
    if not shutil.which("ufw"):
        return False
    status = subprocess.run(["ufw", "status", "verbose"], capture_output=True, text=True).stdout
    if "Status: active" not in status or not re.search(r"^Default: (deny|reject) \(incoming\)", status, re.M):
        return False
    for line in status.splitlines():
        rule = re.match(r"(.+?)\s+(?:ALLOW|LIMIT) IN\s", line)
        if not rule or re.search(r" on (tailscale0|lo)\b", rule[1]):
            continue
        target = re.fullmatch(r"(?:\S+ )?(\d+)(?:/(tcp|udp))?(?: \(v6\))?", rule[1].strip())
        if not target or (target[1] == port and target[2] in (None, protocol)):
            return False  # it allows this port, or might
    return True


def report(native_ssh=False):
    problems = 0
    ssh = set() if native_ssh else ssh_ports()
    tail_ips, seen = set(), set()
    if Path("/sys/class/net/tailscale0").exists():
        interfaces = json.loads(subprocess.check_output(["ip", "-j", "addr", "show", "dev", "tailscale0"], text=True))
        tail_ips = {a["local"] for interface in interfaces for a in interface["addr_info"]}
    print("Listeners outside loopback and tailscale0 (reachability also depends on firewalls):", flush=True)
    rows = subprocess.check_output(["ss", "-H", "-ltunp"], text=True)
    for row in rows.splitlines():
        if not public_bind(row.split()[4], tail_ips):
            continue
        kind = classify(row, ssh)
        protocol, port = row.split()[0], row.split()[4].rsplit(":", 1)[-1]
        if kind in ("ssh", "dhcp"):
            print(" ", row, flush=True)
        elif protocol == "udp" and '"tailscaled"' in row:
            if "tailscale" not in seen:
                print(f"  udp {port}: Tailscale's own encrypted traffic", flush=True)
            seen.add("tailscale")
        elif blocked_by_ufw(protocol, port):
            print(f"  {protocol} {port}: the firewall blocks it from the internet", flush=True)
        elif kind == "critical":
            problems += 1
            critical(f"TCP listener bound outside loopback and tailscale0; review its binding and firewall rules:\n  {row}")
        else:
            warning(f"public UDP listener; check that it is expected:\n  {row}")
    listing = local_docker_ports()
    if listing:
        warning("Docker published ports can bypass UFW.")
        for line in listing.splitlines():
            name, _, ports = line.partition("\t")
            exposed = published_ports(ports, tail_ips)
            if exposed:
                problems += 1
                critical(f"container {name} publishes {', '.join(exposed)} past the firewall; "
                         "publish on 127.0.0.1 instead.")
    for user in os.environ.get("AGENT_USERS", "").split():
        if not re.fullmatch(r"[a-z_][a-z0-9_-]*", user):
            raise ValueError("Invalid account in AGENT_USERS")
        groups = subprocess.check_output(["id", "-nG", "--", user], text=True).split()
        if "docker" in groups:
            warning(f"{user} can control the host through Docker.")
        # A restricted NOPASSWD rule can grant selected commands only.
        listing = subprocess.run(["sudo", "-l", "-U", user], capture_output=True, text=True)
        if listing.returncode and "is not allowed to run sudo" not in listing.stdout + listing.stderr:
            raise ValueError(f"Cannot inspect sudo rights for {user} (exit {listing.returncode}): "
                             f"{listing.stderr.strip() or listing.stdout.strip()}")
        if "NOPASSWD:" in listing.stdout:
            print(f"Note: {user} has a passwordless sudo rule; review sudo -l -U {user}.")
    host = os.environ.get("TUNNEL_HOSTNAME")
    if host:
        validate_hostname(host)
        check_hostname(host)
        print("From a computer outside the VPS network, test every public origin address:\n"
              f"  python ubuntu/vps_audit.py external {host} --origin <IP> --port <app-port>\n"
              "Repeat --origin for IPv4 and IPv6 and --port for each origin port.")
    if problems:
        critical(f"{problems} critical exposure issue(s) above need attention.")
    else:
        print("No critical exposure issues found.")
    return problems


def validate_hostname(host):
    if not re.fullmatch(r"(?=.{1,253}$)(?:[a-zA-Z0-9-]+\.)+[a-zA-Z0-9-]+", host):
        raise ValueError("Supply a DNS hostname without a scheme, path or port.")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def check_hostname(host):
    validate_hostname(host)
    opener = urllib.request.build_opener(NoRedirect)
    try:
        response = opener.open("https://" + host + "/", timeout=8)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        if not response.headers.get("cf-ray") or not (200 <= response.status < 400):
            raise ValueError(f"{host}: expected HTTPS via Cloudflare, received HTTP {response.status}.")
        print(f"{host}: HTTPS via Cloudflare returned HTTP {response.status}.")


def external(host, origins, ports):
    check_hostname(host)
    exposed = []
    for origin in origins:
        address = str(ipaddress.ip_address(origin))
        for port in ports:
            if not 1 <= port <= 65535:
                raise ValueError("Origin ports must be between 1 and 65535.")
            try:
                with socket.create_connection((address, port), timeout=4):
                    exposed.append(f"[{address}]:{port}")
            except (ConnectionRefusedError, TimeoutError):
                print(f"[{address}]:{port} refused or timed out from this computer.")
    if exposed:
        raise ValueError("Direct TCP access succeeded: " + ", ".join(exposed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("report").add_argument("--native-ssh", action="store_true")
    sub.add_parser("ingress", help="check local port exposure using UFW status on stdin").add_argument(
        "tail_ips", nargs="*", help="verified local tailscale0 addresses")
    cli = sub.add_parser("external")
    cli.add_argument("hostname")
    cli.add_argument("--origin", action="append", required=True)
    cli.add_argument("--port", action="append", required=True, type=int)
    args = parser.parse_args()
    try:
        if args.action == "report":
            sys.exit(2 if report(args.native_ssh) else 0)
        elif args.action == "ingress":
            sys.exit(2 if local_ingress(sys.stdin.read(), args.tail_ips) else 0)
        else:
            external(args.hostname, args.origin, args.port)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        critical(str(exc), sys.stderr)
        sys.exit(1)
