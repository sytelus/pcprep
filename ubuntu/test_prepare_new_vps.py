"""Test the VPS setup order, questions, status propagation and Git setup without a server."""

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
        self.env = {"HOME": str(self.root), "PATH": f"{self.root}:/usr/bin:/bin", "CALLS": str(self.log), "NO_NET": "0",
                    "PCPREP_RUN_DIR": str(self.root / "run"),
                    "SSH_ACCESS_MODE": "direct", "SSH_PORT": "2222", "GIT_CONFIG_NOSYSTEM": "1",
                    "user_name": "Tester", "user_email": "tester@example.invalid"}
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
        self.stub("cloud-init", "exit 0")
        self.stub("systemctl", '[[ $1 != show ]] || echo inactive')
        (self.root / "run").mkdir()
        (self.root / "vps_storage.py").write_text(
            'import os, sys\n'
            'with open(os.environ["CALLS"], "a") as calls:\n'
            '    print("vps_storage", os.environ["FIXTURE_USER"], file=calls)\n'
            'sys.exit(int(os.environ.get("STORAGE", 0)))\n')
        for name, status in (("add_vps_users", "USERS"), ("prepare_new_box", "BASE"),
                             ("vps_harden", "HARDEN"), ("vps_sec_check", "REPORT"), ("vps_setup_git", "GIT")):
            (self.root / (name + ".sh")).write_text(
                'echo "' + name + ' ${FIXTURE_USER:-tester}" >> "$CALLS"\n'
                'echo "' + name + ' args=$* token=${VPS_GITHUB_TOKEN:-none}"\n'
                'echo "boot=$START_TAILSCALE_AT_BOOT offline=$NO_NET git=$user_name/$user_email"\n'
                '[[ ! -e $PCPREP_RUN_DIR/pcprep-updates-paused ]] || echo updates-paused=yes\n'
                'exit "${' + status + ':-0}"\n')
        self.order = ["add_vps_users root", "vps_storage root", "prepare_new_box tester", "apt update", "apt full-upgrade",
                      "vps_harden root", "vps_sec_check tester"]
        self.with_git = [*self.order[:-1], "vps_setup_git tester", self.order[-1]]

    def stub(self, name, body):
        file = self.root / name
        file.write_text("#!/bin/bash\n" + body + "\n")
        file.chmod(0o755)

    def prepare(self, stdin="", **env):
        self.log.write_text("")
        proc = subprocess.run(["bash", self.root / "prepare_new_vps.sh"], input=stdin, text=True,
                              capture_output=True, env=self.env | env, timeout=10)
        return proc.returncode, proc.stdout + proc.stderr, self.log.read_text().splitlines()

    def test_unattended_run_order_and_findings(self):
        for harden, report, expected in ((0, 0, 0), (0, 1, 1), (0, 2, 2), (0, 3, 3), (2, 0, 2), (2, 3, 2)):
            with self.subTest(harden=harden, report=report):
                code, output, calls = self.prepare(HARDEN=str(harden), REPORT=str(report))
                self.assertEqual((code, calls), (expected, self.order), output)
                self.assertIn("add_vps_users args=sy_agent sy_dev sy_deploy", output)
                # Automatic updates wait while packages are installed, and resume whatever happens.
                if Path("/run/systemd/system").is_dir():
                    self.assertIn("updates-paused=yes", output)
                self.assertEqual([f for f in (self.root / "run").rglob("*") if f.is_file()], [])

    def test_guided_run_leaves_the_last_steps_to_new_vps(self):
        for options, expected in (({"HARDEN": "2"}, 0), ({"HARDEN": "1"}, 1), ({"GIT": "5"}, 2)):
            code, output, calls = self.prepare(VPS_GUIDED="1", VPS_GITHUB_TOKEN="github_pat_x", **options)
            self.assertEqual(code, expected, output)
            self.assertNotIn("vps_sec_check tester", calls)
            self.assertNotIn("Manual steps", output)

    def test_accounts_are_a_choice(self):
        _, output, calls = self.prepare(VPS_ACCOUNTS="acme_agent acme_web")
        self.assertIn("add_vps_users args=acme_agent acme_web token=none", output)
        _, output, calls = self.prepare(VPS_ACCOUNTS="none")
        self.assertEqual(calls, self.order[1:], output)

    def test_github_token_is_optional_and_reaches_only_git_setup(self):
        code, output, calls = self.prepare(VPS_GITHUB_TOKEN="github_pat_x")
        self.assertEqual((code, calls), (0, self.with_git), output)
        self.assertIn("vps_setup_git args= token=github_pat_x", output)
        self.assertEqual(output.count("github_pat_x"), 1, output)
        # A bad token must not cost a finished setup its report.
        code, output, calls = self.prepare(VPS_GITHUB_TOKEN="github_pat_x", GIT="5")
        self.assertEqual((code, calls), (2, self.with_git), output)
        code, output, calls = self.prepare(VPS_GITHUB_TOKEN="ghp_classic")
        self.assertEqual((code, calls), (1, []), output)

    def test_missing_git_identity_stops_before_any_change(self):
        code, output, calls = self.prepare(user_name="", user_email="")
        self.assertEqual((code, calls), (1, []), output)
        self.assertIn("user_name", output)

    def test_questions_come_first(self):
        import pty

        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        os.write(master, b"acme_agent\nAda\nada@example.invalid\ngithub_pat_typed\n")
        proc = subprocess.run(["bash", self.root / "prepare_new_vps.sh"], stdin=slave, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=10,
                              env=self.env | {"user_name": "", "user_email": ""})
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("add_vps_users args=acme_agent", proc.stdout)
        self.assertIn("git=Ada/ada@example.invalid", proc.stdout)
        self.assertIn("vps_setup_git args= token=github_pat_typed", proc.stdout)
        self.assertLess(proc.stdout.rindex("Token (not shown"), proc.stdout.index("add_vps_users args="))

    def test_fatal_failures_stop_at_the_failed_step(self):
        for option, status, expected in (("STORAGE", 5, self.order[:2]), ("BASE", 4, self.order[:3]),
                                         ("HARDEN", 1, self.order[:-1]), ("REPORT", 64, self.order)):
            with self.subTest(option=option):
                code, output, calls = self.prepare(**{option: str(status)})
                self.assertEqual((code, calls), (status, expected), output)
                self.assertNotIn("stages finished", output)
                self.assertEqual([f for f in (self.root / "run").rglob("*") if f.is_file()], [])

    def test_manual_tailscale_steps_are_printed_last_for_what_remains(self):
        public = 'echo "Status: active"; echo "22/tcp                     ALLOW IN    Anywhere"'
        tailnet = 'echo "Status: active"; echo "22/tcp on tailscale0       ALLOW IN    Anywhere"'
        for joined, ufw, wants in ((False, public, ("vps_tailscale_join.sh", "enable_ssh.sh --disable")),
                                   (True, public, ("enable_ssh.sh --disable",)),
                                   (True, tailnet, ())):
            with self.subTest(joined=joined, ufw=ufw):
                self.stub("tailscale", "exit 0" if joined else "exit 1")
                self.stub("ufw", ufw)
                code, output, calls = self.prepare()
                self.assertEqual((code, calls), (0, self.order), output)
                for step in ("vps_tailscale_join.sh", "enable_ssh.sh --disable"):
                    if step in wants:
                        self.assertGreater(output.index(step), output.index("stages finished"), output)
                    else:
                        self.assertNotIn(step, output)
        code, output, _ = self.prepare(START_TAILSCALE_AT_BOOT="0")
        self.assertNotIn("Manual steps to finish", output)

    def test_missing_shareable_key_leaves_admin_key_validation_to_hardening(self):
        code, output, calls = self.prepare(USERS="2", HARDEN="1")
        self.assertEqual((code, calls), (1, self.order[:-1]), output)
        self.assertIn("shareable", output)

    def test_offline_run_respects_vps_boot_default_and_override(self):
        for options, expected in (({}, "1"), ({"START_TAILSCALE_AT_BOOT": "0"}, "0")):
            code, output, calls = self.prepare(NO_NET="1", **options)
            self.assertEqual((code, calls), (0, self.order[:3]), output)
            self.assertIn(f"boot={expected} offline=1", output)
            self.assertIn("Rerun online", output)

    def test_detected_offline_decision_is_shared_with_the_base_setup(self):
        for name in ("curl", "nc"):
            self.stub(name, "exit 1")
        self.stub("git", '[[ $1 == config ]]')
        code, output, calls = self.prepare("y\n", NO_NET="")
        self.assertEqual((code, calls), (0, self.order[:3]), output)
        self.assertIn("boot=1 offline=1", output)
        code, _, calls = self.prepare("n\n", NO_NET="")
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
        # With the token in the environment it asks nothing, and reuses the identity.
        proc = subprocess.run(["bash", HERE / "vps_setup_git.sh"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              env=self.env | {"VPS_GITHUB_TOKEN": "github_pat_second"}, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("github_pat_second", proc.stdout + proc.stderr)
        self.assertIn("github_pat_second", credentials.read_text())
