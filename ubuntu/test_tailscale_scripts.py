"""Exercise the Ubuntu Tailscale entry points with local package, service and login fixtures."""

import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent


@unittest.skipUnless(sys.platform == "linux", "requires Ubuntu shell tools")
class TailscaleScriptsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.log = self.root / "calls"
        self.log.touch()
        self.env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}", LOG=str(self.log),
                        TS_API_TOKEN="", NO_NET="0", FIXTURE=str(self.root))
        self.env.pop("START_TAILSCALE_AT_BOOT", None)
        self.stub("hostname", "echo Machine.example")
        self.stub("sudo", 'case "$1" in -n|install) exit 0;; *) exec "$@";; esac')
        self.stub("dpkg-query", 'echo "tailscale ${PACKAGE_STATE:-installed}"')
        self.stub("apt-get", """
if [[ $1 == indextargets ]]; then
    . /etc/os-release
    echo "https://pkgs.tailscale.com/stable/$ID/ $VERSION_CODENAME main Packages"
fi""")
        self.stub("systemctl", """
case $1 in
    enable) echo enabled > "$FIXTURE/boot";;
    disable) echo disabled > "$FIXTURE/boot";;
    is-enabled) cat "$FIXTURE/boot"; grep -Fxq enabled "$FIXTURE/boot";;
    is-active) exit "${SERVICE_STATUS:-0}";;
esac""")
        (self.root / "boot").write_text("enabled\n")
        self.stub("tailscale", """
case "$*" in
    "status --json --peers=false")
        state=$(cat "$FIXTURE/state")
        printf '{"BackendState":"%s","Self":{"Online":true,"ID":"node1","TailscaleIPs":["100.64.0.1"]},"CurrentTailnet":{"MagicDNSEnabled":true}}\\n' "$state";;
    up*) echo Running > "$FIXTURE/state"; exit "${UP_STATUS:-0}";;
esac""")

    def stub(self, name, body):
        executable = self.root / name
        executable.write_text(f'#!/bin/bash\nprintf "%s %s\\n" "{name}" "$*" >> "$LOG"\n{body}\n')
        executable.chmod(0o755)

    def script(self, path, *args, stdin="", **options):
        self.log.write_text("")
        result = subprocess.run(["bash", HERE / path, *args], input=stdin, capture_output=True, text=True,
                                env=self.env | options, timeout=25)
        return result.returncode, result.stdout + result.stderr, self.log.read_text()

    def test_boot_off_keeps_the_update_rule_without_installing_or_stopping(self):
        code, output, calls = self.script("install_tailscale.sh", "--boot", "0", PACKAGE_STATE="absent")
        self.assertEqual(code, 0, output)
        self.assertIn("/etc/apt/apt.conf.d/52pcprep-tailscale-updates", calls)
        self.assertNotIn("apt-get ", calls)
        self.assertNotIn("systemctl ", calls)
        code, output, calls = self.script("install_tailscale.sh", "--boot", "0")
        self.assertEqual(code, 0, output)
        self.assertIn("systemctl disable tailscaled.service", calls)
        self.assertNotIn("--now", calls)
        self.assertNotIn("apt-get install", calls)

    def test_boot_on_installs_once_and_checks_the_service_even_offline(self):
        code, output, calls = self.script("install_tailscale.sh", "--boot", "1", PACKAGE_STATE="absent")
        self.assertEqual(code, 0, output)
        self.assertIn("apt-get install -y tailscale", calls)
        self.assertIn("systemctl enable --now tailscaled.service", calls)
        code, output, calls = self.script("install_tailscale.sh", "--boot", "1", NO_NET="1")
        self.assertEqual(code, 0, output)
        self.assertNotIn("apt-get ", calls)
        code, output, _ = self.script("install_tailscale.sh", "--boot", "1", SERVICE_STATUS="1")
        self.assertNotEqual(code, 0, output)
        self.assertIn("not active", output)
        code, output, _ = self.script("install_tailscale.sh", "--boot", "1", NO_NET="1", PACKAGE_STATE="absent")
        self.assertNotEqual(code, 0, output)
        self.assertIn("Rerun online", output)

    def test_recommends_a_fail2ban_tailnet_exemption_once_fail2ban_is_installed(self):
        jails = self.root / "f2b" / "jail.d"
        jails.mkdir(parents=True)
        (jails / "90-pcprep.local").write_text("[sshd]\nignoreip = 127.0.0.1/8 ::1\n")
        f2b = {"PCPREP_FAIL2BAN_DIR": str(self.root / "f2b"), "NO_NET": "1"}
        code, output, _ = self.script("install_tailscale.sh", "--boot", "1", **f2b)
        self.assertEqual(code, 0, output)
        if not shutil.which("fail2ban-client"):
            self.assertNotIn("RECOMMENDED", output)  # fail2ban is not installed
        self.stub("fail2ban-client", ":")
        code, output, _ = self.script("install_tailscale.sh", "--boot", "1", **f2b)
        self.assertEqual(code, 0, output)
        self.assertIn("100.64.0.0/10 fd7a:115c:a1e0::/48\\n' | sudo tee /etc/fail2ban/jail.d/91-tailscale.local", output)
        self.assertLess(output.index("RECOMMENDED"), output.index("Verified tailscaled is running"))
        (jails / "91-tailscale.local").write_text("[sshd]\nignoreip = 100.64.0.0/10\n")
        code, output, _ = self.script("install_tailscale.sh", "--boot", "1", **f2b)
        self.assertNotIn("RECOMMENDED", output)

    def test_fresh_repository_checks_signing_configuration_before_installing(self):
        self.stub("apt-get", ":")  # No stable source configured yet.
        self.stub("gpg", ":")
        self.stub("curl", """
. /etc/os-release
case "$*" in
    *.noarmor.gpg*) echo fixture-key > "${@: -1}";;
    *)
        echo "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/$ID $VERSION_CODENAME main" > "${@: -1}"
        [[ ${BAD_SOURCE:-0} == 0 ]] || echo "deb https://other.invalid example main" >> "${@: -1}";;
esac""")
        code, output, calls = self.script("install_tailscale.sh", "--boot", "1", PACKAGE_STATE="absent")
        self.assertEqual(code, 0, output)
        self.assertIn("gpg --batch --show-keys", calls)
        self.assertIn("/etc/apt/sources.list.d/tailscale.list", calls)
        self.assertIn("apt-get --error-on=any update", calls)
        code, output, calls = self.script("install_tailscale.sh", "--boot", "1", BAD_SOURCE="1")
        self.assertNotEqual(code, 0, output)
        self.assertIn("Unexpected repository definition", output)
        self.assertNotIn("apt-get install", calls)

    def test_first_login_and_reruns_use_the_chosen_name_and_preserve_preferences(self):
        for state, stdin, command in (("NeedsLogin", "\n", "up --hostname=machine"),
                                      ("Running", "bad.name\nMy-VPS\n", "set --hostname=my-vps"),
                                      ("Stopped", "Saved\n", "set --hostname=saved")):
            with self.subTest(state=state):
                (self.root / "state").write_text(state)
                code, output, calls = self.script("vps_tailscale_join.sh", stdin=stdin)
                self.assertEqual(code, 2, output)
                self.assertIn("hostname [Machine]", output)
                self.assertIn(f"tailscale {command}\n", calls)
                self.assertEqual("tailscale up\n" in calls, state == "Stopped")
                self.assertNotIn("--reset", calls)
                self.assertIn("Disable key expiry", output)

    def test_no_input_failed_join_and_missing_approval_are_reported(self):
        code, output, calls = self.script("vps_tailscale_join.sh")
        self.assertEqual(code, 1, output)
        self.assertNotIn("sudo ", calls)
        for state, error in (("NeedsMachineAuth", "Approve this machine"), ("NeedsLogin", "join failed")):
            (self.root / "state").write_text(state)
            code, output, _ = self.script("vps_tailscale_join.sh", stdin="\n", UP_STATUS="1")
            self.assertEqual(code, 1, output)
            self.assertIn(error, output)
