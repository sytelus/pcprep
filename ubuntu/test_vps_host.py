"""Exercise host hardening against temporary files and simulated system services."""
from contextlib import ExitStack, redirect_stdout
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import vps_host as host


class HostTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.backup = self.root / "backup"
        self.backup.mkdir()
        self.output = self.stack.enter_context(redirect_stdout(io.StringIO()))

    def mock(self, obj, name, **kwargs):
        return self.stack.enter_context(patch.object(obj, name, **kwargs))

    def test_owned_config_rerun_rollback_and_operator_files(self):
        path = self.root / "policy"
        first = host.MARKER + "\nold\n"
        host.install_config(self.backup, path, first)
        stamp = path.stat().st_mtime_ns
        host.install_config(self.backup, path, first)
        self.assertEqual(path.stat().st_mtime_ns, stamp)
        host.install_config(self.backup, path, host.MARKER + "\nnew\n")
        host.restore_config(self.backup, path)
        self.assertEqual(path.read_text(), first)
        path.write_text("# operator policy\n")
        with self.assertRaisesRegex(ValueError, "Operator-owned"):
            host.install_config(self.backup, path, first)
        link = self.root / "link"
        link.symlink_to(path)
        with self.assertRaisesRegex(ValueError, "symlink"):
            host.install_config(self.backup, link, first)

    def test_ssh_modes_and_symlinks_in_a_temporary_home(self):
        directory = self.root / ".ssh"
        directory.mkdir(mode=0o755)
        private = "-----BEGIN OPENSSH PRIVATE KEY-----\nexample\n"
        for name, text in (("authorized_keys", "example"), ("config", "Host test"), ("id", private),
                           ("misnamed.pub", private), ("id.pub", "ssh-ed25519 example")):
            (directory / name).write_text(text)
        target = self.root / "outside"
        target.write_text("example")
        target.chmod(0o640)
        (directory / "link.pub").symlink_to(target)
        script = Path(host.__file__).with_name("ssh_perms.sh")
        for _ in range(2):
            subprocess.run(["bash", script], env={"HOME": str(self.root), "PATH": "/usr/bin:/bin"},
                           check=True, stdout=subprocess.PIPE)
        expected = {directory: 0o700, target: 0o640, directory / "id.pub": 0o644}
        expected.update({directory / name: 0o600 for name in ("authorized_keys", "config", "id", "misnamed.pub")})
        self.assertEqual({p: p.stat().st_mode & 0o777 for p in expected}, expected)

    def prepare_sysctls(self):
        proc = self.root / "proc"
        self.mock(host, "PROC_SYS", new=proc)
        self.mock(host, "SYSCTL", new=self.root / "sysctl.conf")
        self.mock(host, "ufw_controls", return_value={})
        docker = self.mock(host.shutil, "which", return_value=None)
        forward = proc / "net/ipv4/ip_forward"
        forward.parent.mkdir(parents=True)
        forward.write_text("0\n")
        (proc / "kernel").mkdir()
        (proc / "kernel/core_pattern").write_text("core\n")
        (proc / "net/ipv6/conf/all").mkdir(parents=True)
        for pattern in host.sysctl_policy(proc):
            for interface in ("all", "default", "eth0.12"):
                path = proc / pattern.replace("*", interface)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("3\n")
        return proc, docker

    def test_kernel_policy_verifies_interfaces_and_preserves_routing(self):
        proc, docker = self.prepare_sysctls()
        host.sysctls(self.backup)
        redirect = proc / "net/ipv4/conf/eth0.12/accept_redirects"
        self.assertEqual(redirect.read_text(), "0\n")
        self.assertIn("net/ipv6/conf/*/accept_redirects = 0", host.SYSCTL.read_text())
        forwarding = proc / "net/ipv6/conf/eth0.12/forwarding"
        forwarding.write_text("1\n")
        redirect.write_text("1\n")
        host.sysctls(self.backup)
        self.assertEqual(redirect.read_text(), "1\n")
        self.assertNotIn("redirects", host.SYSCTL.read_text())
        forwarding.write_text("0\n")
        docker.return_value = "/usr/bin/docker"
        self.assertFalse(any("redirects" in name for name in host.sysctl_policy(proc)))
        self.assertNotIn("ip_forward", host.SYSCTL.read_text())
        (proc / "kernel/core_pattern").write_text("|/usr/share/apport/apport -p%p\n")
        self.assertNotIn("fs/suid_dumpable", host.sysctl_policy(proc))

    def test_kernel_write_failure_restores_previous_values_and_file(self):
        proc, _ = self.prepare_sysctls()
        real_write = Path.write_text
        def reject(path, text, *args, **kwargs):
            if path == proc / "fs/protected_regular" and text == "2\n":
                raise PermissionError("write rejected")
            return real_write(path, text, *args, **kwargs)
        with patch.object(Path, "write_text", reject), self.assertRaisesRegex(PermissionError, "rejected"):
            host.sysctls(self.backup)
        self.assertEqual((proc / "kernel/kptr_restrict").read_text(), "3\n")
        self.assertFalse(host.SYSCTL.exists())

    def test_ufw_owns_shared_controls_and_final_verification_catches_drift(self):
        proc, _ = self.prepare_sysctls()
        redirect = "net/ipv4/conf/all/accept_redirects"
        martians = "net/ipv4/conf/all/log_martians"
        host.ufw_controls.return_value = {redirect: "0", martians: "0", "net/ipv4/icmp_echo_ignore_broadcasts": "1"}
        host.sysctls(self.backup)
        config = host.SYSCTL.read_text()
        self.assertIn("-" + redirect, config)
        self.assertNotIn("log_martians", config)
        self.assertNotIn("icmp_echo_ignore_broadcasts", config)
        self.assertEqual((proc / martians).read_text(), "3\n")
        with self.assertRaisesRegex(ValueError, "after UFW activation"):
            host.sysctls(self.backup, verify_only=True)
        for key, value in host.ufw_controls.return_value.items():
            (proc / key).write_text(value + "\n")
        host.sysctls(self.backup, verify_only=True)

    def test_vm_services_mask_only_present_unused_units_and_verify(self):
        masked = set()
        def state(unit):
            if unit in masked:
                return dict(LoadState="masked", ActiveState="inactive", UnitFileState="masked")
            if unit.startswith(("multipathd", "ModemManager")):
                return dict(LoadState="loaded", ActiveState="active", UnitFileState="enabled")
            return dict(LoadState="not-found", ActiveState="inactive", UnitFileState="")
        def run(*args):
            if args[:3] == ("systemctl", "mask", "--now"):
                masked.update(args[3:])
        self.mock(host.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "kvm\n"))
        self.mock(host, "unit_state", side_effect=state)
        self.mock(host, "multipath_reason", return_value="multipath disks are attached")
        runner = self.mock(host, "run", side_effect=run)
        host.services(self.backup)
        self.assertEqual(masked, {"ModemManager.service"})
        runner.reset_mock()
        host.services(self.backup)
        runner.assert_not_called()
        self.assertIn("SKIP multipathd", self.output.getvalue())
        with patch.dict(host.os.environ, VPS_KEEP_UNITS="multipathd.socket"):
            host.services(self.backup)
        self.assertIn("retained by VPS_KEEP_UNITS", self.output.getvalue())

    def prepare_audit(self, locked=False):
        rules = self.root / "audit/rules.d/50-pcprep.rules"
        rules.parent.mkdir(parents=True)
        self.mock(host, "AUDIT", new=rules)
        existing = "-w /etc/sudoers.d/ -p aw -k operator"
        (rules.parent / "10-site.rules").write_text(existing + "\n")
        wanted = ["-w /etc/sudoers.d -p wa -k sudoers", "-w /etc/passwd -p wa -k identity",
                  "-a always,exit -F arch=b64 -S init_module,finit_module,delete_module -k kernel_modules"]
        self.mock(host, "audit_rules", return_value=wanted)
        self.mock(host, "ready_audit_daemon")
        active = [existing]
        def run(*args, capture=False):
            if args == ("auditctl", "-s"):
                return f"enabled {2 if locked else 1}\npid 123\n"
            if args == ("auditctl", "-l"):
                return "\n".join(active)
            if args == ("augenrules",):
                (rules.parent.parent / "audit.rules").write_text(existing + "\n" + rules.read_text())
            if args[0] == "auditctl":
                active.append(" ".join(args[1:]).replace("init_module,finit_module,delete_module",
                                                          "delete_module,init_module,finit_module"))
        runner = self.mock(host, "run", side_effect=run)
        return rules, active, runner

    def test_audit_rerun_waits_for_oneshot_without_restarting_the_loader(self):
        running = dict(UnitFileState="enabled", ActiveState="active")
        queued = dict(LoadState="loaded", ActiveState="activating", Job="123")
        finished = dict(LoadState="loaded", ActiveState="inactive", Job="")
        state = self.mock(host, "unit_state", side_effect=[running, queued, finished])
        self.mock(host.time, "sleep")
        runner = self.mock(host, "run")
        host.ready_audit_daemon()
        self.assertEqual(state.call_count, 3)
        self.assertFalse(any("start" in call.args or "enable" in call.args for call in runner.call_args_list))

    def test_audit_adopts_site_rules_and_rerun_adds_no_live_rules(self):
        rules, active, runner = self.prepare_audit()
        host.audit(self.backup, "admin", "22")
        self.assertNotIn("sudoers", rules.read_text())
        self.assertEqual(len(active), 3)
        runner.reset_mock()
        host.audit(self.backup, "admin", "22")
        self.assertEqual(len(active), 3)
        self.assertFalse(any("--load" in call.args or "-D" in call.args for call in runner.call_args_list))

    def test_immutable_audit_stages_missing_rules_and_reports_required_reboot(self):
        rules, active, _ = self.prepare_audit(locked=True)
        with self.assertRaisesRegex(ValueError, "immutable.*Reboot"):
            host.audit(self.backup, "admin", "22")
        self.assertIn("kernel_modules", rules.read_text())
        self.assertEqual(len(active), 1)

    def test_checksum_job_reuses_package_schedule_and_propagates_mismatch(self):
        config = self.root / "debsums"
        self.mock(host, "DEBSUMS", new=config)
        self.mock(host, "unit_state", return_value=dict(LoadState="not-found"))
        def run(*args, capture=False):
            if args[0] == "run-parts":
                return f"{args[-1]}/debsums\n"
            if args[0] == "debsums":
                raise subprocess.CalledProcessError(2, args)
        runner = self.mock(host, "run", side_effect=run)
        for old, expected in (("never", "weekly"), ("daily", "daily")):
            config.write_text(f"# site settings\nCRON_CHECK='{old}' # keep\n")
            with self.assertRaises(subprocess.CalledProcessError):
                host.integrity(self.backup)
            self.assertEqual(config.read_text(), f"# site settings\nCRON_CHECK='{expected}' # keep\n")
            runner.assert_any_call("systemctl", "is-active", "--quiet", "cron.service")
        self.assertNotIn("scan passed", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
