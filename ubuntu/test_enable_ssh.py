"""Exercise the SSH firewall CLI without touching host firewall rules or networking."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("enable_ssh.sh")
PUBLIC4 = "22/tcp                     ALLOW IN    Anywhere  # public"
PUBLIC6 = "22/tcp (v6)                ALLOW IN    Anywhere (v6)"
TAIL4 = "22/tcp on tailscale0       ALLOW IN    Anywhere"
TAIL6 = "22/tcp (v6) on tailscale0  ALLOW IN    Anywhere (v6)"
TAIL_IP = "100.64.0.10"
TAIL_V6 = "fd7a:115c:a1e0::10"


def active(*rows, policy="deny"):
    return "\n".join(("Status: active", f"Default: {policy} (incoming), allow (outgoing), deny (routed)",
                      "To                         Action      From", *rows)) + "\n"


class FirewallCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {"PATH": tmp.name, "HOME": tmp.name, "FIXTURE": tmp.name}
        for name in ("bash", "cat", "awk", "python3", "dirname"):
            (self.root / name).symlink_to(shutil.which(name))
        # The guard itself has its own tests. Here it only works, or does not.
        self.stub("sudo", 'case "$1 $2" in "python3 "*vps_ssh_guard.py) exit "${GUARD:-0}" ;; "ufw "*|"iptables "*|"ip6tables "*|"tee "*|"rm "*|"test "*) '
                          'exec "$@" ;; *) exit 92 ;; esac')
        self.stub("systemctl", 'exit 0')
        for name in ("tee", "rm", "test"):
            (self.root / name).symlink_to(shutil.which(name))
        self.env["PCPREP_REOPEN_FILE"] = str(self.root / "reopen")
        self.stub("iptables", 'test "$*" = "-S INPUT" || exit 91\ncat "$FIXTURE/filter4"')
        self.stub("nft", """test "$*" = "-j list ruleset" || exit 91
echo '{"nftables":[]}'""")
        (self.root / "filter4").write_text("-P INPUT DROP\n-A INPUT -j ufw-before-input\n")
        self.stub("ip6tables", 'test "$*" = "-S INPUT" || exit 91\ncat "$FIXTURE/filter6"')
        (self.root / "filter6").write_text("-P INPUT DROP\n-A INPUT -j ufw6-before-input\n")
        self.stub("ufw", """
printf '%s\\n' "$*" >> "$FIXTURE/calls"
if [ "$*" = "${FAIL_ON:-}" ]; then exit 37; fi
if [ "$*" = "show added" ] && [ -f "$FIXTURE/added" ]; then cat "$FIXTURE/added"; fi
if [ "$*" = "status verbose" ]; then
    index=$(cat "$FIXTURE/index")
    if [ -f "$FIXTURE/status.$((index+1))" ]; then echo $((index+1)) > "$FIXTURE/index"; fi
    cat "$FIXTURE/status.$index"
fi""")
        self.stub("ss", """case "$*" in
    "-H -ltn sport = :${TEST_PORT:-22}") cat "$FIXTURE/listeners" ;;
    "-H -ltunp") cat "$FIXTURE/sockets" ;;
    *) exit 91 ;;
esac""")
        (self.root / "sockets").write_text('tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=1,fd=3))\n')
        self.stub("ip", """case "$*" in
    "-o addr show dev tailscale0 up") cat "$FIXTURE/addresses" ;;
    "-o route get 100."*) echo "$4 dev tailscale0 src $6" ;;
    "-o route get "*) echo "$4 dev eth0 src $6" ;;
    *) exit 91 ;;
esac""")
        self.stub("tailscale", """case "$*" in
    "status --json") cat "$FIXTURE/tailscale.json" ;;
    "debug prefs") cat "$FIXTURE/prefs.json" ;;
    *) exit 91 ;;
esac""")
        (self.root / "prefs.json").write_text('{"RunSSH": false}')
        self.set_tailnet()
        (self.root / "addresses").write_text(f"2: tailscale0 inet {TAIL_IP}/32 scope global\n"
                                              f"2: tailscale0 inet6 {TAIL_V6}/128 scope global\n")
        (self.root / "listeners").write_text("LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n")
        self.reports(active())

    def stub(self, name, body):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)

    def set_tailnet(self, state="Running", online=True, ips=(TAIL_IP, TAIL_V6)):
        (self.root / "tailscale.json").write_text(json.dumps(
            {"BackendState": state, "Self": {"Online": online}, "TailscaleIPs": ips}))

    def reports(self, *snapshots):
        for path in self.root.glob("status.*"):
            path.unlink()
        for i, text in enumerate(snapshots):
            (self.root / f"status.{i}").write_text(text)
        (self.root / "index").write_text("0")

    def invoke(self, *args, code=0):
        calls = self.root / "calls"
        calls.write_text("")
        proc = subprocess.run([SCRIPT, *args], env=self.env, text=True, capture_output=True, timeout=5)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, code, output)
        self.calls = calls.read_text().splitlines()
        self.writes = [c for c in self.calls if c not in ("status verbose", "show added")]
        return output

    def test_inactive_and_failed_ufw_keep_independent_observations(self):
        self.reports("Status: inactive")
        out = self.invoke("--status")
        self.assertIn("Public SSH: UNKNOWN (UFW is inactive)", out)
        self.assertIn("0.0.0.0:22", out)
        self.assertEqual(self.calls, ["status verbose"])
        for args in ([], ["--disable"]):
            self.invoke(*args, code=1)
            self.assertFalse(self.writes)
        self.env["FAIL_ON"] = "status verbose"
        out = self.invoke("--status", code=37)
        self.assertIn("UFW status unavailable", out)
        self.assertIn("exit 37", out)
        self.assertIn("Local tailscale0 addresses:", out)

    def test_missing_tools_and_unrecognized_status(self):
        self.reports("unexpected status")
        self.assertIn("UFW status unavailable", self.invoke("--status", code=1))
        (self.root / "ufw").unlink()
        (self.root / "tailscale").unlink()
        (self.root / "listeners").write_text("")
        out = self.invoke("--status", code=1)
        for evidence in ("ufw is unavailable", "listeners: none", "Tailscale: not installed"):
            self.assertIn(evidence, out)
        self.assertFalse(self.calls)

    def test_rule_scopes_and_session_destination(self):
        profile = "22/tcp (OpenSSH)           ALLOW IN    Anywhere"
        limited = "22/tcp                     LIMIT IN    192.0.2.0/24"
        port_range = "20:24,443/tcp on eth0      ALLOW IN    Anywhere"
        ignored = ("22/udp", "443/tcp", "8000:8010/tcp")
        self.reports(active(PUBLIC6, TAIL4, profile, limited, port_range,
                            *(f"{to}                         ALLOW IN    Anywhere" for to in ignored),
                            "22/tcp                     ALLOW OUT   Anywhere",
                            "22/tcp                     ALLOW FWD   Anywhere"))
        self.env["SSH_CONNECTION"] = "100.64.5.1 3333 192.0.2.19 22"
        out = self.invoke("--status")
        self.assertIn("(ufw allow 22/tcp): IPv6\n", out)
        self.assertIn("on tailscale0: IPv4\n", out)
        self.assertIn("route unverified", out)
        other = out.split("Other inbound rules", 1)[1].split("Local TCP/22", 1)[0]
        self.assertEqual(other.splitlines()[1:], [profile, limited, port_range])
        self.env["SSH_CONNECTION"] = f"192.0.2.1 3333 {TAIL_V6} 22"
        self.assertIn("local Tailscale destination", self.invoke("--status"))
        self.assertFalse(self.writes)

    def test_stale_malformed_and_ipv6_only_tailscale(self):
        for state, online in (("Stopped", True), ("NeedsLogin", False), ("Running", False)):
            with self.subTest(state=state, online=online):
                self.set_tailnet(state, online)
                self.assertIn(state, self.invoke("--disable", code=1))
                self.assertFalse(self.writes)
        (self.root / "tailscale.json").write_text("{")
        self.assertIn("UNKNOWN", self.invoke("--disable", code=1))
        self.assertFalse(self.writes)
        self.set_tailnet(ips=[TAIL_V6])
        (self.root / "addresses").write_text("")
        self.assertIn("no assigned tailnet IP", self.invoke("--disable", code=1))
        self.assertFalse(self.writes)
        (self.root / "addresses").write_text(f"2: tailscale0 inet6 ::1 peer {TAIL_V6}/128 scope global\n")
        self.assertIn("no assigned tailnet IP", self.invoke("--disable", code=1))
        self.assertFalse(self.writes)
        (self.root / "addresses").write_text(f"2: tailscale0 inet6 {TAIL_V6}/128 scope global\n")
        self.assertIn(f"addresses: {TAIL_V6}", self.invoke("--status"))

    def test_read_only_tailnet_check_verifies_the_route_and_confirmation_address(self):
        for port, rule in (("22", "22/tcp"), ("2222", "Anywhere")):
            with self.subTest(port=port):
                self.env["TEST_PORT"] = port
                (self.root / "listeners").write_text(f"LISTEN 0 128 [::]:{port} [::]:*\n")
                self.reports(active(TAIL4.replace("22/tcp", rule), TAIL6.replace("22/tcp", rule),
                                    "443/tcp                    ALLOW IN    Anywhere"))
                self.assertIn(TAIL_V6, self.invoke("--check-tailscale", port, TAIL_V6))
                self.assertFalse(self.writes)
                for addr in (TAIL_IP, "192.0.2.8"):
                    self.assertIn("no matching", self.invoke("--check-tailscale", port, addr, code=1))
                    self.assertFalse(self.writes)

    def test_read_only_tailnet_check_rejects_public_or_unverified_routes(self):
        for status in ("Status: inactive", active(TAIL4, TAIL6, policy="allow"),
                       active(TAIL4, TAIL6, PUBLIC6),
                       active(TAIL4, TAIL6, "20:24/tcp on eth0  LIMIT IN    192.0.2.0/24"),
                       active(TAIL4, TAIL6, "Anywhere  ALLOW IN    Anywhere"),
                       active("22/tcp  DENY IN    Anywhere", TAIL4, TAIL6)):
            with self.subTest(status=status):
                self.reports(status)
                self.invoke("--check-tailscale", "22", code=1)
                self.assertFalse(self.writes)
        self.reports(active(TAIL4.replace("Anywhere", "100.64.0.7")))
        self.assertIn("Verified UFW", self.invoke("--check-tailscale", "22"))
        if Path("/proc/net/if_inet6").is_file() and Path("/proc/net/if_inet6").read_text().strip():
            (self.root / "filter6").write_text("-P INPUT ACCEPT\n")
            self.assertIn("IPv6", self.invoke("--check-tailscale", "22", code=1))
            self.assertFalse(self.writes)
            (self.root / "filter6").write_text("-P INPUT DROP\n-A INPUT -j ufw6-before-input\n")
        self.reports(active(TAIL4, TAIL6))
        (self.root / "prefs.json").write_text('{"RunSSH": true}')
        self.assertIn("Tailscale SSH handles", self.invoke("--check-tailscale", "22", code=1))
        self.assertFalse(self.writes)
        self.set_tailnet(state="Stopped", online=False)
        self.assertIn("no working tailscale0", self.invoke("--check-tailscale", "22", code=1))
        self.assertFalse(self.writes)

    def test_enable_default_explicit_and_invalid_arguments(self):
        for args in ([], ["--enable"]):
            self.reports(active(), active(PUBLIC4, PUBLIC6))
            self.assertIn("IPv4 IPv6", self.invoke(*args))
            self.assertEqual(self.writes, ["allow 22/tcp comment SSH public (enable_ssh.sh)"])
        for args in (["--bogus"], ["--status", "--enable"], [""]):
            self.invoke(*args, code=2)
            self.assertFalse(self.calls)
        self.reports(active())
        self.assertIn("did not list", self.invoke("--enable", code=1))

    def test_auto_distinguishes_tailscale_transport_from_other_public_allowances(self):
        transport = "41641/udp                  ALLOW IN    Anywhere"
        self.reports(active(TAIL4, TAIL6, transport))
        self.env["SSH_CONNECTION"] = f"100.64.0.5 45000 {TAIL_IP} 22"
        sockets = self.root / "sockets"
        sockets.write_text(sockets.read_text() + 'udp UNCONN 0 0 *:41641 *:* users:(("tailscaled",pid=2,fd=4))\n')
        out = self.invoke("--detect-access", "22")
        self.assertIn("tailscale openssh tailnet", out)
        self.assertIn("encrypted transport", out)
        self.assertFalse(self.writes)
        for rule in ("443/tcp (v6)       LIMIT IN    Anywhere (v6)", "53/udp   ALLOW IN    192.0.2.7",
                     "80/tcp on eth1       ALLOW FWD   Anywhere on eth0"):
            self.reports(active(TAIL4, TAIL6, transport, rule))
            out = self.invoke("--detect-access", "22")
            self.assertIn("direct openssh tailnet", out)
            self.assertIn(rule, out)
            self.assertFalse(self.writes)
        self.reports(active(TAIL4, TAIL6, transport))
        sockets.write_text(sockets.read_text().replace("tailscaled", "other"))
        self.assertIn("direct openssh tailnet", self.invoke("--detect-access", "22"))
        self.assertFalse(self.writes)

    def test_auto_distinguishes_native_private_bindings_direct_login_and_failure(self):
        self.reports(active(TAIL4, TAIL6))
        self.assertIn("tailscale openssh unknown", self.invoke("--detect-access", "22"))
        filter4 = self.root / "filter4"
        original = filter4.read_text()
        filter4.write_text(original + "-A INPUT -p tcp --dport 22 -j ACCEPT\n")
        self.assertIn("direct openssh unknown", self.invoke("--detect-access", "22"))
        filter4.write_text(original)
        self.env["SSH_CONNECTION"] = "192.0.2.5 40000 192.0.2.8 22"
        self.assertIn("direct openssh direct", self.invoke("--detect-access", "22"))
        self.env["SSH_CONNECTION"] = f"100.64.0.5 45000 {TAIL_IP} 22"
        self.reports("Status: inactive")
        self.assertIn("direct openssh tailnet", self.invoke("--detect-access", "22"))
        (self.root / "sockets").write_text(f"tcp LISTEN 0 128 {TAIL_IP}:22 0.0.0.0:*\n")
        (self.root / "listeners").write_text(f"LISTEN 0 128 {TAIL_IP}:22 0.0.0.0:*\n")
        self.assertIn("tailscale openssh tailnet", self.invoke("--detect-access", "22"))
        (self.root / "prefs.json").write_text('{"RunSSH": true}')
        (self.root / "sockets").write_text("")
        (self.root / "listeners").write_text("")
        self.assertIn("tailscale native tailnet", self.invoke("--detect-access", "22"))
        self.env["FAIL_ON"] = "status verbose"
        self.assertIn("failed", self.invoke("--detect-access", "22", code=37))
        self.assertFalse(self.writes)

    def test_auto_knows_a_direct_login_before_tailscale_has_ever_joined(self):
        (self.root / "net/tailscale0").mkdir(parents=True)
        self.env.update(PCPREP_SYS_NET=str(self.root / "net"), SSH_CONNECTION="192.0.2.5 5000 192.0.2.1 22")
        for state, route in (("NeedsLogin", "direct"), ("Starting", "unknown")):
            self.set_tailnet(state, False, ())
            self.reports("Status: inactive\n")
            self.assertIn(f"direct openssh {route}\n", self.invoke("--detect-access", "22"))

    def test_disable_verifies_replacement_before_removal_and_is_repeatable(self):
        both = (PUBLIC4, PUBLIC6)
        self.reports(active(*both), active(*both, TAIL4, TAIL6), active(TAIL4, TAIL6))
        self.invoke("--disable")
        self.assertEqual(self.writes, ["allow in on tailscale0 to any port 22 proto tcp comment SSH via Tailscale",
                                      "allow 41641/udp comment Tailscale direct connections", "delete allow 22/tcp"])
        self.assertGreaterEqual(self.calls[:self.calls.index("delete allow 22/tcp")].count("status verbose"), 2)
        self.assertIn("No unrestricted", self.invoke("--disable"))
        self.assertNotIn("delete allow 22/tcp", self.writes)
        self.reports(active(*both), active(*both, TAIL4))
        self.assertIn("missing IPv6", self.invoke("--disable", code=1))
        self.assertNotIn("delete allow 22/tcp", self.writes)
        self.reports(active(*both))
        self.env["FAIL_ON"] = "allow 41641/udp comment Tailscale direct connections"
        self.assertIn("exit 37", self.invoke("--disable", code=37))
        self.assertNotIn("delete allow 22/tcp", self.writes)

    def test_disable_opens_again_unless_the_login_came_over_tailscale(self):
        deadline = self.root / "reopen"
        for connection, armed in (("", True), ("203.0.113.5 5000 192.0.2.1 22", True), (f"100.64.0.2 5000 {TAIL_IP} 22", False)):
            with self.subTest(connection=connection):
                self.env["SSH_CONNECTION"] = connection
                self.reports(active(PUBLIC4), active(PUBLIC4, TAIL4), active(TAIL4))
                out = self.invoke("--disable")
                self.assertEqual(deadline.exists(), armed)  # the last one also cancels what the first ones armed
                self.assertEqual("opens to the internet again" in out, armed)
                self.assertIn("delete allow 22/tcp", self.writes)
        self.assertFalse(deadline.exists())
        # Nothing to close, so nothing to prove. And a login over Tailscale is always proof.
        self.env["SSH_CONNECTION"] = ""
        self.reports(active(TAIL4))
        self.invoke("--disable")
        self.assertFalse(deadline.exists())
        deadline.write_text("1")
        self.env["SSH_CONNECTION"] = f"100.64.0.2 5000 {TAIL_IP} 22"
        self.reports(active(TAIL4))
        self.invoke("--disable")
        self.assertFalse(deadline.exists())

    def test_disable_never_closes_without_a_working_guard(self):
        self.env["GUARD"] = "1"
        self.reports(active(PUBLIC4), active(PUBLIC4, TAIL4), active(TAIL4))
        self.assertIn("Keeping SSH open", self.invoke("--disable", code=1))
        self.assertEqual(self.writes, [])

    def test_disable_removes_other_ways_to_open_ssh_to_anyone(self):
        (self.root / "added").write_text("Added user rules:\nufw limit OpenSSH comment 'image default'\nufw allow 22\n"
                                         "ufw allow from 203.0.113.7 to any port 22 proto tcp\nufw allow 443/tcp\n")
        app = "OpenSSH                    LIMIT IN    Anywhere"
        self.reports(active(app), active(app, TAIL4), active(TAIL4))
        self.invoke("--disable")
        self.assertEqual(self.writes[2:], ["delete limit OpenSSH", "delete allow 22"])

    def test_other_policies_and_failed_deletion(self):
        for remaining in (active(TAIL4 + " # Default: deny (incoming)", policy="allow"), active(TAIL4, PUBLIC4),
                          active(TAIL4, "Anywhere on eth0           ALLOW IN    Anywhere")):
            self.reports(active(PUBLIC4), active(PUBLIC4, TAIL4), remaining)
            self.assertIn("could still allow", self.invoke("--disable", code=1))
            self.assertEqual([w for w in self.writes if w.startswith("delete")], ["delete allow 22/tcp"])

    def test_listener_bindings_before_removing_public_rule(self):
        self.set_tailnet(ips=[TAIL_V6])
        for endpoint in ("", "127.0.0.1:22", "0.0.0.0:22", "[::]%eth0:22"):
            with self.subTest(endpoint=endpoint):
                self.reports(active(PUBLIC6))
                (self.root / "listeners").write_text(f"LISTEN 0 128 {endpoint} *:*\n" if endpoint else "")
                self.assertIn("no TCP/22 listener confirmed", self.invoke("--disable", code=1))
                self.assertFalse(self.writes)
        for endpoint in ("*:22", "[::]:22", f"[{TAIL_V6}]:22", "[::]%tailscale0:22"):
            with self.subTest(endpoint=endpoint):
                self.reports(active(PUBLIC6), active(PUBLIC6, TAIL6), active(TAIL6))
                (self.root / "listeners").write_text(f"LISTEN 0 128 {endpoint} *:*\n")
                self.invoke("--disable")
                self.assertIn("delete allow 22/tcp", self.writes)
        self.set_tailnet()
        self.reports(active(PUBLIC4), active(PUBLIC4, TAIL4))
        self.assertIn("does not cover a usable tailnet address", self.invoke("--disable", code=1))
        self.assertNotIn("delete allow 22/tcp", self.writes)

    def test_unavailable_listener_and_disappearing_replacement(self):
        self.reports(active(), active(PUBLIC4, TAIL4))
        self.assertIn("changed during setup", self.invoke("--disable", code=1))
        self.assertNotIn("delete allow 22/tcp", self.writes)
        self.reports(active(PUBLIC4), active(PUBLIC4, TAIL4), active())
        self.assertIn("did not list the replacement", self.invoke("--disable", code=1))
        (self.root / "ss").unlink()
        out = self.invoke("--status", code=1)
        self.assertIn("listeners: UNKNOWN", out)
        self.assertIn("Local tailscale0 addresses:", out)

    def test_order_of_blanket_deny_and_scope(self):
        deny = "Anywhere                   REJECT IN   Anywhere"
        self.reports(active(deny, PUBLIC4))
        self.assertIn("block", self.invoke("--disable", code=1))
        self.assertFalse(self.writes)
        self.assertIn("prior inbound UFW rule", self.invoke("--enable", code=1))
        self.reports(active(TAIL4, deny))
        self.assertIn("No unrestricted", self.invoke("--disable"))
        scoped = "22/tcp                     DENY IN     192.0.2.9"
        self.reports(active(scoped, PUBLIC4), active(scoped, PUBLIC4, TAIL4), active(scoped, TAIL4))
        self.invoke("--disable")


if __name__ == "__main__":
    unittest.main()
