"""Read local Tailscale status and finish the admin settings for vps_tailscale_join.sh."""

import json
import os
import re
import subprocess
import sys
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    """Never forward the admin bearer token to a redirect destination."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_request(path, body=None):
    request = Request(
        "https://api.tailscale.com/api/v2/" + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + os.environ["TS_API_TOKEN"],
                 "Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            raw = response.read()
            if body is not None and not raw.strip():  # A POST may return an empty body.
                return {}
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("unexpected response format")
            return data
    except HTTPError as error:
        raise ValueError(f"Tailscale API returned HTTP {error.code}") from error
    except (URLError, HTTPException, OSError, ValueError) as error:
        raise ValueError("could not read a valid response from the Tailscale API") from error


def ensure_setting(path, field, action, desired_state, write_path=None):
    def read_setting():
        value = api_request(path).get(field)
        if not isinstance(value, bool):
            raise ValueError(f"Tailscale did not report {field}")
        return value

    if not read_setting():
        print(action, flush=True)
        api_request(write_path or path, {field: True})
        if not read_setting():
            raise ValueError(f"the API did not confirm that {desired_state}")
    print(f"Verified {desired_state}.")


def local_status(wait_for_connection):
    for attempt in range(11):
        raw = subprocess.check_output(["tailscale", "status", "--json", "--peers=false"], text=True)
        status = json.loads(raw)
        state = status["BackendState"]
        starting = state in ("Starting", "NoState")
        connecting = wait_for_connection and state == "Running" and not (status.get("Self") or {}).get("Online")
        if not (starting or connecting) or attempt == 10:
            return status
        time.sleep(1)


def admin_settings(status, hostname):
    node = status.get("Self") or {}
    tailnet = status.get("CurrentTailnet") or {}
    addresses = node.get("TailscaleIPs") or status.get("TailscaleIPs")
    if status["BackendState"] != "Running" or not node.get("Online") or not addresses:
        raise ValueError(f"Could not verify an online connection. Local state is {status['BackendState']}.")
    dns_name = (node.get("DNSName") or "").rstrip(".")
    print(f"Connected to {tailnet.get('Name') or 'the tailnet'} as {dns_name or hostname}.")
    print("Tailscale addresses: " + ", ".join(addresses))

    # Use identifiers from this node's status. The token's default tailnet can be different.
    token_available = bool(os.environ.get("TS_API_TOKEN"))
    manual = False
    if tailnet.get("MagicDNSEnabled") is True:
        print("Verified tailnet-wide MagicDNS is on.")
    else:
        tailnet_id = tailnet.get("StableID") or ""
        try:
            if not token_available:
                raise ValueError("no TS_API_TOKEN supplied")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", tailnet_id):
                raise ValueError("the local client did not report a stable tailnet ID")
            ensure_setting(f"tailnet/{tailnet_id}/dns/preferences", "magicDNS",
                           "Enabling MagicDNS for this tailnet.", "tailnet-wide MagicDNS is on")
        except ValueError as error:
            manual = True
            print(f"Manual step ({error}): open https://login.tailscale.com/admin/dns for this tailnet "
                  "and select Enable MagicDNS.", file=sys.stderr)

    node_id = node.get("ID") or ""
    try:
        if not token_available:
            raise ValueError("no TS_API_TOKEN supplied")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", node_id):
            raise ValueError("the local client did not report a stable device ID")
        path = f"device/{node_id}"
        ensure_setting(path, "keyExpiryDisabled", "Disabling key expiry for this device.",
                       "key expiry is disabled for this device", path + "/key")
    except ValueError as error:
        manual = True
        if node.get("KeyExpiry"):
            print(f"Local status reports key expiry at {node['KeyExpiry']}.", file=sys.stderr)
        print(f"Manual step ({error}): open https://login.tailscale.com/admin/machines, find "
              f"{dns_name or hostname} ({addresses[0]}), open its menu and select Disable key expiry "
              "if expiry is enabled.", file=sys.stderr)
    return 2 if manual else 0


if __name__ == "__main__":
    try:
        state_only = sys.argv[1] == "--state"
        status = local_status(wait_for_connection=not state_only)
        if state_only:
            print(status["BackendState"])
        else:
            sys.exit(admin_settings(status, sys.argv[1]))
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError) as error:
        sys.exit(f"Tailscale status check failed: {error}")
