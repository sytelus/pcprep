"""Exercise the vendor APT repository helper and the Node.js, mise and server installers offline.

APT, curl, gpg and sudo are stubs. PCPREP_APT_ROOT redirects keyrings, source
lists and apt.conf.d into a temporary directory, so nothing touches the host.
"""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
FPR = "24853EC9F655CE80B48E6C3A8B81C9D17413A06D"
POLICY_MISE_FROM_ARCHIVE = """mise:
  Installed: (none)
  Candidate: 2026.1.0
  Version table:
     2026.1.0 500
        500 http://archive.ubuntu.com/ubuntu resolute/universe amd64 Packages
     2025.9.0 500
        500 https://mise.jdx.dev/deb stable/main amd64 Packages
"""
POLICY_INSTALLED = """caddy:
  Installed: 2.10.2
  Candidate: 2.10.2
  Version table:
 *** 2.10.2 500
        500 https://dl.cloudsmith.io/public/caddy/stable/deb/debian any-version/main amd64 Packages
        100 /var/lib/dpkg/status
     2.6.2-14 500
        500 http://archive.ubuntu.com/ubuntu resolute/universe amd64 Packages
"""


@unittest.skipUnless(sys.platform == "linux", "requires Ubuntu shell tools")
class VendorRepoTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.apt_root = self.root / "aptroot"
        self.log = self.root / "calls"
        self.log.touch()
        self.env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}", LOG=str(self.log), FIXTURE=str(self.root),
                        PCPREP_APT_ROOT=str(self.apt_root), NO_NET="0")
        (self.root / "targets").write_text("")
        (self.root / "fpr").write_text(FPR)
        (self.root / "policy").write_text("mise:\n  Candidate: 2026.1.0\n  Version table:\n     2026.1.0 500\n"
                                          "        500 https://mise.jdx.dev/deb stable/main amd64 Packages\n")
        self.stub("sudo", 'case "$1" in -n|-v) exit 0;; esac; exec "$@"')
        self.stub("apt-get", 'test "$1" = indextargets && cat "$FIXTURE/targets"; true')
        self.stub("apt-cache", 'cat "$FIXTURE/policy"')
        self.stub("curl", 'if [[ ${!#} == https://nodejs.org/dist/index.json ]]; then cat "$FIXTURE/releases"; exit; fi\n'
                         'while [ "$1" != -o ]; do shift; done; echo "-----BEGIN PGP PUBLIC KEY BLOCK-----" > "$2"')
        self.stub("gpg", 'case "$*" in *--dearmor*) while [ "$1" != -o ]; do shift; done; echo binary > "$2";; '
                         '*--show-keys*) echo "fpr:::::::::$(cat "$FIXTURE/fpr"):";; esac')
        self.stub("dpkg", "echo amd64")
        self.stub("mise", "echo 2026.1.0 linux-x64")

    def stub(self, name, body):
        path = self.root / name
        path.write_text(f'#!/bin/bash\nprintf "%s %s\\n" "{name}" "$*" >> "$LOG"\n{body}\n')
        path.chmod(0o755)

    def run_script(self, *args):
        self.log.write_text("")
        result = subprocess.run(["bash", *args], capture_output=True, text=True, env=self.env, timeout=25, cwd=HERE)
        return result.returncode, result.stdout + result.stderr, self.log.read_text()

    def helper(self, body):
        return self.run_script("-c", f'set -Eeuo pipefail; die() {{ echo "DIE: $*"; exit 1; }}; . ./apt_vendor_repo.sh; {body}')

    def test_adds_a_pinned_repository_once(self):
        call = f"add_vendor_repo mise https://mise.jdx.dev/deb stable https://mise.jdx.dev/gpg-key.pub {FPR}; echo added=$VENDOR_REPO_ADDED"
        code, out, calls = self.helper(call)
        self.assertEqual(code, 0, out)
        self.assertIn("added=1", out)
        self.assertEqual((self.apt_root / "etc/apt/sources.list.d/mise.list").read_text(),
                         "deb [signed-by=/usr/share/keyrings/mise-archive-keyring.gpg] https://mise.jdx.dev/deb stable main\n")
        self.assertEqual((self.apt_root / "usr/share/keyrings/mise-archive-keyring.gpg").read_text(), "binary\n")
        self.assertIn("--dearmor", calls)
        # Already configured, from any file: no download, no second entry.
        (self.root / "targets").write_text("https://mise.jdx.dev/deb/ stable main Packages\n")
        (self.apt_root / "etc/apt/sources.list.d/mise.list").unlink()
        code, out, calls = self.helper(call)
        self.assertEqual(code, 0, out)
        self.assertIn("added=0", out)
        self.assertNotIn("curl", calls)
        self.assertFalse((self.apt_root / "etc/apt/sources.list.d/mise.list").exists())

    def test_a_key_with_another_fingerprint_is_refused(self):
        (self.root / "fpr").write_text("0" * 40)
        code, out, _ = self.helper(f"add_vendor_repo mise https://mise.jdx.dev/deb stable https://x/key {FPR}")
        self.assertNotEqual(code, 0)
        self.assertIn(f"has fingerprint '{'0' * 40}', expected {FPR}", out)
        self.assertFalse((self.apt_root / "etc/apt/sources.list.d/mise.list").exists())

    def test_candidate_source_follows_the_version_apt_would_install(self):
        (self.root / "policy").write_text(POLICY_INSTALLED)
        self.assertIn("2.10.2 https://dl.cloudsmith.io/public/caddy/stable/deb/debian", self.helper("apt_candidate_source caddy")[1])
        (self.root / "policy").write_text(POLICY_MISE_FROM_ARCHIVE)
        self.assertIn("2026.1.0 http://archive.ubuntu.com/ubuntu", self.helper("apt_candidate_source mise")[1])

    def node_fixture(self):
        (self.root / "releases").write_text('[{"version":"v27.0.0","lts":false},'
                                            '{"version":"v24.9.0","lts":"Krypton"},'
                                            '{"version":"v26.9.0","lts":"Lithium"}]')
        (self.root / "fpr").write_text("6F71F525282841EEDAF851B42F59B5F99B1BE0B4")
        (self.root / "policy").write_text("nodejs:\n  Candidate: 26.9.0-1nodesource1\n  Version table:\n"
                                         "     26.9.0-1nodesource1 500\n"
                                         "        500 https://deb.nodesource.com/node_26.x nodistro/main amd64 Packages\n")
        # Shadow system Node just as an active per-user NVM installation would.
        self.stub("node", "exit 91")
        self.stub("npm", "exit 92")
        system_bin = self.apt_root / "usr/bin"
        system_bin.mkdir(parents=True)
        node = system_bin / "node"
        node.write_text('#!/bin/sh\ncase "$1" in --version) echo v26.9.0;; */npm) echo 11.0.0;; *) exit 1;; esac\n')
        node.chmod(0o755)
        npm = system_bin / "npm"
        npm.write_text("#!/usr/bin/env node\n")
        npm.chmod(0o755)
        return system_bin

    def test_system_node_uses_latest_lts_and_verifies_npm_with_system_node(self):
        self.node_fixture()
        code, out, calls = self.run_script("install_node.sh")
        self.assertEqual(code, 0, out)
        self.assertIn("node_26.x nodistro main", (self.apt_root / "etc/apt/sources.list.d/pcprep-nodejs.list").read_text())
        self.assertIn("apt-get install -y --no-remove --no-install-recommends nodejs=26.9.0-1nodesource1", calls)
        self.assertIn("Verified system-wide Node.js v26.9.0", out)
        self.assertIn("npm 11.0.0", out)
        self.assertIn("current PATH selects", out)
        self.assertIn("site=deb.nodesource.com,origin=. nodistro",
                      (self.apt_root / "etc/apt/apt.conf.d/53pcprep-app-updates").read_text())

    def test_node_install_failure_stops_before_reporting_success(self):
        self.node_fixture()
        self.stub("apt-get", 'if [[ $1 == install ]]; then exit 100; fi')
        code, out, calls = self.run_script("install_node.sh")
        self.assertNotEqual(code, 0)
        self.assertIn("--no-remove", calls)
        self.assertIn("apt-get -s install nodejs=26.9.0-1nodesource1", out)
        self.assertNotIn("Verified system-wide", out)
        self.assertFalse((self.apt_root / "etc/apt/apt.conf.d/53pcprep-app-updates").exists())

    def test_system_node_refuses_a_candidate_from_the_wrong_source_or_series(self):
        self.node_fixture()
        policy = self.root / "policy"
        valid = policy.read_text()
        for old, new in (("node_26.x", "node_27.x"), ("26.9.0", "24.9.0")):
            with self.subTest(replacement=new):
                policy.write_text(valid.replace(old, new))
                code, out, calls = self.run_script("install_node.sh")
                self.assertNotEqual(code, 0)
                self.assertIn("Expected Node.js 26.x", out)
                self.assertNotIn("apt-get install", calls)

    def test_offline_node_requires_the_shared_binaries(self):
        system_bin = self.node_fixture()
        self.env["NO_NET"] = "1"
        code, out, calls = self.run_script("install_node.sh")
        self.assertEqual(code, 0, out)
        self.assertEqual(calls, "")
        (system_bin / "node").unlink()
        code, out, calls = self.run_script("install_node.sh")
        self.assertNotEqual(code, 0)
        self.assertIn("Could not run", out)
        self.assertEqual(calls, "")

    def test_install_mise_uses_the_vendor_package_and_update_rule(self):
        code, out, calls = self.run_script("install_mise.sh")
        self.assertEqual(code, 0, out)
        self.assertIn("apt-get install -y --no-install-recommends mise", calls)  # via sudo env
        self.assertTrue((self.apt_root / "etc/apt/apt.conf.d/53pcprep-app-updates").is_file())
        (self.root / "policy").write_text(POLICY_MISE_FROM_ARCHIVE)
        code, out, calls = self.run_script("install_mise.sh")
        self.assertNotEqual(code, 0)
        self.assertIn("not mise.jdx.dev", out)
        self.assertNotIn("apt-get install", calls)

    def test_offline_runs_only_install_the_update_rule(self):
        self.env["NO_NET"] = "1"
        for script in ("install_mise.sh", "install_server_tools.sh"):
            code, out, calls = self.run_script(script)
            self.assertEqual(code, 0, out)
            self.assertNotIn("apt-get", calls)
            self.assertNotIn("curl", calls)
        self.assertTrue((self.apt_root / "etc/apt/apt.conf.d/53pcprep-app-updates").is_file())

    def test_server_tools_refuse_a_package_from_the_wrong_repository(self):
        (self.root / "targets").write_text("https://pkg.cloudflare.com/cloudflared/ any main Packages\n"
                                           "https://dl.cloudsmith.io/public/caddy/stable/deb/debian/ any-version main Packages\n")
        (self.root / "policy").write_text(POLICY_INSTALLED.replace("https://dl.cloudsmith.io/public/caddy/stable/deb/debian",
                                                                   "https://pkg.cloudflare.com/cloudflared"))
        code, out, calls = self.run_script("install_server_tools.sh")
        self.assertNotEqual(code, 0)
        self.assertIn("not https://dl.cloudsmith.io/", out)
        self.assertNotIn("apt-get install", calls)


if __name__ == "__main__":
    unittest.main()
