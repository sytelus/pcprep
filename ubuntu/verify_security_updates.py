#!/usr/bin/python3
"""Check Ubuntu's systemd/APT automatic updates and simulate an upgrade."""

import argparse
import os
import platform
import re
import runpy
import subprocess
import sys
from pathlib import Path


def verify_apt_policy(apt_pkg, path):
    """Compare effective scalars and list entries with a policy installed by pcprep."""
    expected = apt_pkg.Configuration()
    apt_pkg.read_config_file(expected, path)
    for key in dict.fromkeys(expected.keys()):
        if key.endswith("::"):
            parent = key[:-2]
            missing = set(expected.value_list(parent)) - set(apt_pkg.config.value_list(parent))
            if missing:
                sys.exit(f"APT overrides {parent}. Missing entries: {', '.join(sorted(missing))}")
        elif value := expected.find(key):
            actual = apt_pkg.config.find(key)
            if actual.lower() != value.lower():
                sys.exit(f"APT overrides {key}: expected {value!r}, got {actual!r}.")
    print(f"Verified APT is applying the settings in {Path(path).name}.")


# Packages from vendor repositories pcprep adds, as (package, site, Release origin).
TAILSCALE = ("tailscale", "pkgs.tailscale.com", "Tailscale")
APP_PACKAGES = (
    ("nodejs", "deb.nodesource.com", ". nodistro"),
    ("mise", "mise.jdx.dev", "mise repository"),
    ("cloudflared", "pkg.cloudflare.com", "cloudflared"),
    ("caddy", "dl.cloudsmith.io", "cloudsmith/caddy/stable"),
)


def verify_vendor_package(apt_pkg, cache, policy, allowed, name, site, origin):
    """An installed package must be upgradable by unattended-upgrades from its vendor's repository."""
    blacklist = apt_pkg.config.value_list("Unattended-Upgrade::Package-Blacklist")
    whitelist = apt_pkg.config.value_list("Unattended-Upgrade::Package-Whitelist")
    if policy["is_pkgname_in_blacklist"](name, blacklist):
        sys.exit(f"Unattended-Upgrade::Package-Blacklist excludes {name}.")
    if not policy["is_pkgname_in_whitelist"](name, whitelist):
        sys.exit(f"Unattended-Upgrade::Package-Whitelist excludes {name}.")
    if name not in cache or cache[name].current_ver is None:
        print(f"The {name} update rule is ready for a future APT installation.")
        return
    package = cache[name]
    if package.selected_state == apt_pkg.SELSTATE_HOLD:
        sys.exit(f"The {name} package is on hold. Automatic updates cannot install newer versions.")
    candidate = apt_pkg.DepCache(cache).get_candidate_ver(package)
    if not candidate or not any(
        index.site == site and index.origin == origin
        and policy["is_allowed_origin"](index, allowed) for index, _ in candidate.file_list
    ):
        sys.exit(f"No eligible {name} APT candidate from {site}. Check its repository and APT pins.")
    print(f"{name} {candidate.ver_str} is eligible for unattended upgrades from {site}.")


def verify_tailscale(apt_pkg, cache, policy, allowed):
    verify_vendor_package(apt_pkg, cache, policy, allowed, *TAILSCALE)


def main(vps_policy=None, tailscale_policy=None, app_policy=None):
    release = platform.freedesktop_os_release()
    if release.get("ID") != "ubuntu":
        sys.exit("This check requires Ubuntu.")
    updater = "/usr/bin/unattended-upgrade"
    if not Path(updater).is_file():
        sys.exit("Missing unattended-upgrades. Install the Ubuntu package and retry.")

    try:
        import apt_pkg  # Provided by python3-apt for Ubuntu's system Python.
    except ImportError:
        sys.exit("Install python3-apt and run this check with /usr/bin/python3.")
    apt_pkg.init()
    for path in (vps_policy, tailscale_policy, app_policy):
        if path:
            verify_apt_policy(apt_pkg, path)
    if not apt_pkg.config.find_b("APT::Periodic::Enable", True):
        sys.exit("APT::Periodic::Enable disables automatic updates.")
    for setting in ("Update-Package-Lists", "Unattended-Upgrade"):
        interval = apt_pkg.config.find(f"APT::Periodic::{setting}", "0")
        if interval != "always" and not re.fullmatch(r"0*[1-9][0-9]*[smhd]?", interval):
            sys.exit(f"APT::Periodic::{setting} has a disabled or invalid interval: {interval!r}")
        print(f"APT::Periodic::{setting} = {interval}")

    # systemctl's multi-unit queries succeed if *any* listed unit passes.
    for job in ("apt-daily", "apt-daily-upgrade"):
        timer = job + ".timer"
        for action in ("is-enabled", "is-active"):
            subprocess.run(["/usr/bin/systemctl", action, "--quiet", timer], check=True)
        service = job + ".service"
        state = subprocess.run(
            ["/usr/bin/systemctl", "show", "--property=LoadState,Result", service],
            capture_output=True, text=True, check=True,
        ).stdout.splitlines()
        if "LoadState=loaded" not in state or "Result=success" not in state:
            sys.exit(f"{service} is unavailable or recorded a failure: {', '.join(state)}")
        print(f"{timer} is enabled and active. {service} is loaded with no recorded failure.", flush=True)

    # An old cache or an empty allowed-origins list can produce a successful
    # dry run with zero updates. Refresh indexes, then use the installed
    # updater's own matching rules, including custom Origins-Pattern entries.
    sudo = [] if os.geteuid() == 0 else ["/usr/bin/sudo"]
    subprocess.run([*sudo, "/usr/bin/apt-get", "--error-on=any", "update"], check=True)
    policy = runpy.run_path(updater)
    allowed = policy["get_allowed_origins"]()
    security_archive = release["VERSION_CODENAME"] + "-security"
    cache = apt_pkg.Cache(None)
    if not any(
        index.origin == "Ubuntu"
        and index.archive == security_archive
        and policy["is_allowed_origin"](index, allowed)
        for index in cache.file_list
    ):
        sys.exit(f"APT has no eligible Ubuntu {security_archive} index for unattended upgrades.")
    if tailscale_policy:
        verify_tailscale(apt_pkg, cache, policy, allowed)
    if app_policy:
        for name, site, origin in APP_PACKAGES:
            verify_vendor_package(apt_pkg, cache, policy, allowed, name, site, origin)

    subprocess.run([*sudo, updater, "--dry-run", "--verbose"], check=True)
    print(f"Ubuntu automatic security updates verified for {security_archive} (dry run).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vps-policy", metavar="APT_FILE",
                        help="also check effective APT settings against the given VPS policy file")
    parser.add_argument("--tailscale-policy", metavar="APT_FILE",
                        help="check the Tailscale origin policy and the installed package's upgrade eligibility")
    parser.add_argument("--app-policy", metavar="APT_FILE",
                        help="check the vendor origin policy and each installed package's eligibility")
    try:
        args = parser.parse_args()
        main(args.vps_policy, args.tailscale_policy, args.app_policy)
    except (OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"Security update verification failed: {error}")
