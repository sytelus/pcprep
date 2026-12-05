"""Test the VPS setup order, status propagation and interactive Git setup without a server."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent


@unittest.skipUnless(sys.platform == "linux", "requires Ubuntu shell tools")
class PrepareVpsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.log = self.root / "calls"
        self.env = {"HOME": str(self.root), "PATH": f"{self.root}:/usr/bin:/bin",
                    "CALLS": str(self.log), "NO_NET": "0", "SSH_ACCESS_MODE": "direct", "SSH_PORT": "2222"}
        for name in ("prepare_new_vps.sh", "bootstrap_options.sh"):
            shutil.copyfile(HERE / name, self.root / name)
        self.stub("id", 'case $1 in -u) echo 1000;; -un) echo tester;; esac')
        self.stub("sudo", """
if [[ $1 == --preserve-env=* ]]; then
    [[ ,${1#*=}, == *,SSH_PORT,* ]] || exit 60
    [[ ,${1#*=}, == *,SSH_ACCESS_MODE,* ]] || exit 60
    shift
fi
export FIXTURE_USER=root
exec "$@"
""")
        self.stub("apt-get", 'echo "apt ${!#}" >> "$CALLS"')
        (self.root / "vps_storage.py").write_text(
            'import os, sys\n'
            'with open(os.environ["CALLS"], "a") as calls:\n'
            '    print("vps_storage", os.environ["FIXTURE_USER"], file=calls)\n'
            'sys.exit(int(os.environ.get("STORAGE", 0)))\n')
        for name, status in (("add_vps_users", "USERS"), ("prepare_new_box", "BASE"),
                             ("vps_tailscale_join", "JOIN"), ("vps_harden", "HARDEN"), ("vps_sec_check", "REPORT"),
                             ("vps_setup_git", "GIT")):
            (self.root / (name + ".sh")).write_text(
                'echo "' + name + ' ${FIXTURE_USER:-tester}" >> "$CALLS"\n'
                'echo "boot=$START_TAILSCALE_AT_BOOT offline=$NO_NET"\n'
                'exit "${' + status + ':-0}"\n')
        self.order = ["add_vps_users root", "vps_storage root", "prepare_new_box tester", "apt update", "apt full-upgrade",
                      "vps_tailscale_join tester", "vps_harden root", "vps_sec_check tester", "vps_setup_git tester"]

    def stub(self, name, body):
        file = self.root / name
        file.write_text("#!/bin/bash\n" + body + "\n")
        file.chmod(0o755)

    def prepare(self, stdin="\n", **env):
        self.log.write_text("")
        proc = subprocess.run(["bash", self.root / "prepare_new_vps.sh"], input=stdin, text=True,
                              capture_output=True, env=self.env | env, timeout=10)
        return proc.returncode, proc.stdout + proc.stderr, self.log.read_text().splitlines()

    def test_guide_stops_on_eof_before_network_detection_or_setup(self):
        code, output, calls = self.prepare("", NO_NET="")
        self.assertEqual((code, calls), (1, []), output)
        self.assertIn("learnings/vps_setup.md", output)
        self.assertIn("No key received", output)
        self.assertNotIn("Checking Internet connection", output)

    def test_guide_accepts_a_single_terminal_key_without_enter(self):
        import pty

        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        os.write(master, b"x")
        proc = subprocess.run(["bash", self.root / "prepare_new_vps.sh"], stdin=slave,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              env=self.env, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertLess(proc.stdout.index("learnings/vps_setup.md"), proc.stdout.index("Press any key"))
        self.assertLess(proc.stdout.index("Press any key"), proc.stdout.index("After package setup"))
        self.assertEqual(self.log.read_text().splitlines(), self.order)

    def test_online_order_accounts_and_findings(self):
        for harden, report, expected in ((0, 0, 0), (0, 1, 1), (0, 2, 2), (0, 3, 3),
                                         (2, 0, 2), (2, 3, 2)):
            with self.subTest(harden=harden, report=report):
                code, output, calls = self.prepare(HARDEN=str(harden), REPORT=str(report))
                self.assertEqual(calls, self.order)
                self.assertEqual(code, expected, output)
                self.assertIn("GitHub setup successful", output)

    def test_fatal_failures_stop_at_the_failed_step(self):
        for option, status, expected in (("STORAGE", 5, self.order[:2]), ("HARDEN", 1, self.order[:-2]),
                                          ("REPORT", 64, self.order[:-1]),
                                          ("GIT", 5, self.order)):
            with self.subTest(option=option):
                code, output, calls = self.prepare(**{option: str(status)})
                self.assertEqual((code, calls), (status, expected), output)
                self.assertNotIn("GitHub setup successful", output)

    def test_tailscale_join_runs_before_hardening_and_its_failure_is_not_fatal(self):
        code, output, calls = self.prepare(JOIN="1")
        self.assertEqual((code, calls), (0, self.order), output)
        self.assertIn("Hardening continues with direct SSH", output)
        without_join = [c for c in self.order if not c.startswith("vps_tailscale_join")]
        for option in ({"TAILSCALE_JOIN": "0"}, {"START_TAILSCALE_AT_BOOT": "0"}):
            code, output, calls = self.prepare(**option)
            self.assertEqual((code, calls), (0, without_join), output)
            self.assertIn("Skipping the Tailscale join", output)

    def test_after_a_join_a_public_ssh_rule_prompts_the_tailnet_only_switch(self):
        self.stub("ufw", 'echo "Status: active"; echo "22/tcp                     ALLOW IN    Anywhere"')
        code, output, _ = self.prepare()
        self.assertEqual(code, 0, output)
        self.assertIn("enable_ssh.sh --disable", output)
        self.stub("ufw", 'echo "Status: active"; echo "22/tcp on tailscale0       ALLOW IN    Anywhere"')
        code, output, _ = self.prepare()
        self.assertNotIn("enable_ssh.sh --disable", output)
        self.stub("ufw", 'echo "Status: active"; echo "22/tcp                     ALLOW IN    Anywhere"')
        code, output, _ = self.prepare(JOIN="1")
        self.assertNotIn("enable_ssh.sh --disable", output)

    def test_missing_shareable_key_leaves_admin_key_validation_to_hardening(self):
        code, output, calls = self.prepare(USERS="2", HARDEN="1")
        self.assertEqual((code, calls), (1, self.order[:-2]), output)
        self.assertIn("shareable", output)

    def test_offline_run_respects_vps_boot_default_and_override(self):
        for options, expected in (({}, "1"), ({"START_TAILSCALE_AT_BOOT": "0"}, "0")):
            code, output, calls = self.prepare(NO_NET="1", **options)
            self.assertEqual((code, calls), (0, self.order[:3]), output)
            self.assertIn(f"boot={expected} offline=1", output)
            self.assertIn("Rerun online", output)

    def test_detected_offline_decision_is_shared_with_the_base_setup(self):
        for name in ("curl", "nc", "git"):
            self.stub(name, "exit 1")
        code, output, calls = self.prepare("\ny\n", NO_NET="")
        self.assertEqual((code, calls), (0, self.order[:3]), output)
        self.assertIn("boot=1 offline=1", output)
        code, _, calls = self.prepare("\nn\n", NO_NET="")
        self.assertEqual((code, calls), (1, []))

    @unittest.skipIf(getattr(os, "geteuid", lambda: 0)() == 0, "Git setup requires a regular user")
    def test_git_token_guide_pauses_before_setup_then_uses_the_separate_paste_prompt(self):
        import pty

        self.stub("curl", 'cat >/dev/null; echo \'{"login":"fixture","name":"Fixture User"}\'')
        self.env["GIT_CONFIG_NOSYSTEM"] = "1"
        for answer in (b"\x04", b"\ngithub_pat_fixture\n\nfixture@example.invalid\n"):
            with self.subTest(cancelled=answer == b"\x04"):
                master, slave = pty.openpty()
                try:
                    os.write(master, answer)
                    proc = subprocess.run(["bash", HERE / "vps_setup_git.sh"], stdin=slave, env=self.env,
                                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=10)
                finally:
                    os.close(master)
                    os.close(slave)
                output = proc.stdout
                pause = output.index("Press Enter when your token is ready")
                for detail in ("https://github.com/settings/personal-access-tokens/new",
                               "Only select repositories", "Contents", "Read-only", "Read and write"):
                    self.assertIn(detail, output[:pause])
                credentials = self.root / ".config/git-vps/github-credentials"
                if answer == b"\x04":
                    self.assertEqual(proc.returncode, 1, output)
                    self.assertNotIn("Checking Ubuntu prerequisites", output)
                    self.assertFalse(credentials.exists())
                else:
                    self.assertEqual(proc.returncode, 0, output)
                    self.assertIn("Paste GitHub token", output[pause:])
                    self.assertIn("Git setup complete", output)
                    self.assertEqual(credentials.stat().st_mode & 0o777, 0o600)
