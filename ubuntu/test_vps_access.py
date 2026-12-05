"""VPS access regressions. These tests never change the host firewall or SSH service."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import vps_access as access
import vps_audit as audit


class AccessTests(unittest.TestCase):
    def test_policy_validates_every_directive_and_detects_admin_and_root_overrides(self):
        expected = access.POLICY.partition("\n")[2].lower()
        global_config = "port 22\nallowusers admin\n" + expected
        with patch.object(access, "run", return_value=global_config), \
             patch.object(access, "approved_users", return_value=["admin"]), \
             patch.object(access, "connection_config") as effective:
            effective.return_value = expected
            access.validate(["22"], "admin", "22")
            for key in ("permitemptypasswords", "permittunnel", "gatewayports", "maxstartups", "loglevel"):
                effective.return_value = expected.replace(key + " ", "different ")
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                    access.validate(["22"], "admin", "22")
            effective.side_effect = [expected, "permitrootlogin yes\n"]
            with self.assertRaisesRegex(ValueError, "root"):
                access.validate(["22"], "admin", "22")
        self.assertNotIn("allowtcpforwarding", expected)
        self.assertNotIn("allowstreamlocalforwarding", expected)
        with self.assertRaisesRegex(ValueError, "negated AllowUsers"):
            access.admin_covered(["!admin", "*"], "admin")

    def test_admin_key_preflight_honors_custom_files_and_rejects_private_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            key = home / "key"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
            account = SimpleNamespace(pw_dir=tmp, pw_name="admin", pw_uid=1234)
            path = home / "1234-admin-%"
            path.write_text('from="127.0.0.1" ' + key.with_suffix(".pub").read_text())
            with patch.object(access.pwd, "getpwnam", return_value=account), \
                 patch.object(access, "connection_config", return_value="authorizedkeysfile %h/%U-%u-%%\n"):
                access.check_admin_key("admin", "22")
                path.write_bytes(key.read_bytes())
                with self.assertRaisesRegex(ValueError, "No verified SSH key"):
                    access.check_admin_key("admin", "22")

    def test_migration_retains_sources_actions_and_operator_rules(self):
        text = """ufw limit from 192.0.2.0/24 to any port 22 proto tcp
ufw allow from 2001:db8::/64 to any port 22 proto tcp
ufw allow 60000:61000/udp"""
        rules, remove = access.firewall_plan(text, "22", "2222", True)
        self.assertEqual(rules, [
            ["limit", "from", "192.0.2.0/24", "to", "any", "port", "2222", "proto", "tcp", "comment", access.TAG],
            ["allow", "from", "2001:db8::/64", "to", "any", "port", "2222", "proto", "tcp", "comment", access.TAG],
        ])
        self.assertEqual(remove, [])

    def test_fresh_install_cleanup_and_rerun(self):
        rules, remove = access.firewall_plan("", "22", "2222", False)
        self.assertEqual([r[1] for r in rules], ["22/tcp", "2222/tcp"])
        self.assertEqual(remove, [["allow", "22/tcp"]])
        saved = "ufw allow 2222/tcp comment 'pcprep SSH'"
        self.assertEqual(access.firewall_plan(saved, "2222", "2222", True), ([], []))
        self.assertEqual(access.firewall_plan(saved, "2222", "22", True)[1], [["allow", "2222/tcp"]])

    def test_conflicting_or_ambiguous_policy_is_rejected_before_migration(self):
        for extra in ["ufw deny 2222/tcp", "ufw allow from 192.0.2.0/24", "ufw allow 22,2222/tcp"]:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                access.firewall_plan("ufw allow OpenSSH\n" + extra, "22", "2222", True)

    def test_restricted_user_and_match_block_are_preserved(self):
        self.assertTrue(access.admin_covered(["dev", "shitals@192.0.2.*"], "shitals"))
        self.assertFalse(access.admin_covered(["dev", "ubuntu"], "shitals"))
        conf = "Port 443\nAllowUsers shitals dev\nMatch User dev\n    PasswordAuthentication yes\n"
        self.assertEqual(access.migrate_main(conf, "443"), conf.split("\n", 1)[1])

    def test_compiled_acl_detects_a_family_specific_widening(self):
        rules = "-A ufw6-user-input -p tcp --dport 22 -s 2001:db8::/64 -j ACCEPT\n"
        cloned = rules.replace("--dport 22 ", "--dport 2222 ")
        self.assertEqual(access.ssh_acl(rules + cloned, "22"), access.ssh_acl(rules + cloned, "2222"))
        widened = cloned.replace(" -s 2001:db8::/64", "")
        self.assertNotEqual(access.ssh_acl(rules, "22"), access.ssh_acl(widened, "2222"))

    def test_identical_rerun_skips_confirmation_and_mutations(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as m:
            folder = Path(tmp)
            drop = folder / "policy.conf"
            drop.write_text(access.POLICY)
            m.enter_context(patch.object(access, "DROP", drop))
            m.enter_context(patch.object(access, "PENDING", folder / "pending"))
            m.enter_context(patch.object(access, "active", return_value=True))
            m.enter_context(patch.dict(os.environ, SSH_PORT="", clear=True))
            responses = {("sshd", "-T"): "port 22\nallowusers dev shitals",
                         ("ufw", "status", "verbose"): "Status: active\nDefault: reject (incoming), deny (outgoing)",
                         ("ufw", "show", "added"): "ufw allow in on tailscale0 to any port 22 proto tcp"}
            command = m.enter_context(patch.object(access, "run", side_effect=lambda *a, **kw: responses[a]))
            m.enter_context(patch.object(access, "validate"))
            m.enter_context(patch.object(access, "check_listeners"))
            m.enter_context(patch.object(access, "provider_users", return_value=["ubuntu"]))
            disable = m.enter_context(patch.object(access, "disable_provider_users"))
            for mode in ("preserve", "direct"):
                with self.subTest(mode=mode), patch.dict(os.environ, SSH_ACCESS_MODE=mode):
                    command.reset_mock()
                    access.stage(folder, "shitals")
                    self.assertEqual(list(folder.iterdir()), [drop])
                    disable.assert_called_with(["ubuntu"])
                    if mode == "preserve":
                        command.assert_called_once_with("sshd", "-T", capture=True)

    def test_access_modes_refuse_inactive_openssh_and_unmanaged_port_changes(self):
        with patch.dict(os.environ, clear=True):
            self.assertEqual(access.access_mode(), "preserve")
            os.environ["SSH_ACCESS_MODE"] = "typo"
            with self.assertRaisesRegex(ValueError, "SSH_ACCESS_MODE"):
                access.access_mode()
        with patch.object(access, "run") as command, patch.object(access, "active", return_value=False):
            for mode in ("preserve", "tailscale", "direct"):
                with self.assertRaisesRegex(ValueError, "OpenSSH is stopped"):
                    access.check_access_route(mode, "22", "22")
            command.assert_not_called()
        with patch.object(access, "active", return_value=True), patch.object(access, "run") as command:
            for mode in ("preserve", "tailscale"):
                with self.assertRaisesRegex(ValueError, "migration requires"):
                    access.check_access_route(mode, "22", "2222")
            command.assert_not_called()

    def test_managed_ssh_file_retains_operator_restrictions_and_accepts_older_releases(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(access, "DROP", Path(tmp) / "ssh.conf"):
            legacy = access.POLICY.split("PermitEmptyPasswords")[0] + "Port 2222\n"
            access.DROP.write_text(legacy)
            self.assertEqual(access.managed_ssh_policy("2222"), legacy)
            for line in ("ListenAddress 100.64.0.10", "MaxAuthTries 1", "AllowUsers admin@100.64.*"):
                access.DROP.write_text(legacy + line + "\n")
                with self.assertRaisesRegex(ValueError, line.split()[0]):
                    access.managed_ssh_policy("2222")
                self.assertEqual(access.DROP.read_text(), legacy + line + "\n")

    def test_only_explicit_direct_mode_can_open_or_enable_an_empty_firewall(self):
        for mode in ("preserve", "direct"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp, ExitStack() as mocks:
                folder = Path(tmp)
                drop, defaults = folder / "ssh-policy", folder / "ufw-defaults"
                drop.write_text(access.POLICY)
                defaults.write_text('DEFAULT_INPUT_POLICY="REJECT"\nDEFAULT_OUTPUT_POLICY="DROP"\n')
                mocks.enter_context(patch.multiple(access, DROP=drop, PENDING=folder / "pending", UFW=[defaults]))
                mocks.enter_context(patch.dict(os.environ, SSH_ACCESS_MODE=mode, clear=True))
                for attr in ("validate", "reload_ssh", "check_listeners", "active"):
                    mocks.enter_context(patch.object(access, attr, return_value=True))
                mocks.enter_context(patch.object(access, "approved_users", return_value=["admin"]))
                mocks.enter_context(patch.object(access, "provider_users", return_value=[]))
                statuses = iter(["Status: inactive", "Status: active\nDefault: reject (incoming), deny (outgoing)"])
                calls = []

                def command(*args, capture=False):
                    calls.append(args)
                    if args == ("sshd", "-T"):
                        return "port 22\nallowusers admin"
                    if args == ("ufw", "status", "verbose"):
                        return next(statuses)
                    return ""

                mocks.enter_context(patch.object(access, "run", side_effect=command))
                access.stage(folder, "admin")
                rules = [c[1:] for c in calls if c[0] == "ufw"]
                if mode == "direct":
                    self.assertEqual(rules, [("status", "verbose"), ("show", "added"),
                                             ("allow", "22/tcp", "comment", access.TAG),
                                             ("--force", "enable"), ("status", "verbose")])
                    self.assertTrue(access.PENDING.is_file())
                else:
                    self.assertEqual(rules, [])
                    self.assertFalse(access.PENDING.exists())

    def test_tailnet_confirmation_rechecks_destination_before_disarming_rollback(self):
        folder = Path("/root/example")
        state = dict(admin="admin", new="22", original="", ready_ticks=1, mode="tailscale", migrate=False)
        with patch.dict(os.environ, SUDO_USER="admin"), patch.object(access, "fresh_ssh_session", return_value=True), \
             patch.object(access, "run", side_effect=ValueError("wrong route")) as command, \
             patch.object(access, "finish") as finish:
            with self.assertRaisesRegex(ValueError, "wrong route"):
                access.confirm(folder, state, "192.0.2.1 43210 192.0.2.2 22")
            command.assert_called_once_with("bash", str(folder / "enable_ssh.sh"), "--check-tailscale", "22",
                                            "192.0.2.2")
            finish.assert_not_called()

    def test_tailnet_stage_and_confirm_use_the_recovery_copy_without_touching_ufw(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as mocks:
            root = Path(tmp)
            backup = root / "backup"
            backup.mkdir()
            mocks.enter_context(patch.multiple(access, DROP=root / "policy", PENDING=root / "pending"))
            mocks.enter_context(patch.dict(os.environ, SSH_ACCESS_MODE="tailscale", SUDO_USER="admin", clear=True))
            for attr in ("active", "validate", "reload_ssh", "check_listeners", "fresh_ssh_session"):
                mocks.enter_context(patch.object(access, attr, return_value=True))
            mocks.enter_context(patch.object(access, "approved_users", return_value=["admin"]))
            mocks.enter_context(patch.object(access, "provider_users", return_value=[]))
            command = mocks.enter_context(patch.object(access, "run", return_value="port 22\nallowusers admin"))
            access.stage(backup, "admin")
            state = json.loads((backup / "access.json").read_text())
            self.assertEqual(state["mode"], "tailscale")
            self.assertFalse(state["firewall"])
            self.assertEqual(state["backups"], {str(access.DROP): None})
            verifier = backup / "enable_ssh.sh"
            self.assertEqual(verifier.read_bytes(), Path(access.__file__).with_name(verifier.name).read_bytes())
            self.assertTrue(access.PENDING.is_file())
            access.confirm(backup, state, "100.64.0.2 44444 100.64.0.8 22")
            command.assert_any_call("bash", str(verifier), "--check-tailscale", "22", "100.64.0.8")
            self.assertFalse(any(call.args[0] == "ufw" for call in command.call_args_list))
            self.assertFalse(access.PENDING.exists())

    def test_match_blocks_name_single_accounts_only(self):
        text = """Port 22
Match User sy_dev
    AuthenticationMethods publickey
  match user sy_agent # added by add_user.sh
Match User a,b
Match User sy_*
Match User sy_deploy Address 192.0.2.0/24
Match Group admins"""
        self.assertEqual(access.match_users([text, "Match User sy_dev\n"]), ["sy_dev", "sy_agent"])

    def test_first_allowlist_keeps_match_block_accounts(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as m:
            folder = Path(tmp)
            main = folder / "sshd_config"
            (folder / "sshd_config.d").mkdir()
            main.write_text("Match User sy_dev\n    PasswordAuthentication no\nMatch User gone\n")
            (folder / "sshd_config.d/50-cloud-init.conf").write_text("Match User sy_agent\n")
            m.enter_context(patch.object(access, "SSH", main))
            accounts = {"shitals": 1000, "sy_dev": 1001, "sy_agent": 1002}
            m.enter_context(patch.object(access, "local_user", side_effect=lambda name: (
                type("Entry", (), {"pw_uid": accounts[name]}) if name in accounts else None)))
            self.assertEqual(access.approved_users("shitals"), ["shitals", "sy_dev", "sy_agent"])

    def test_provider_accounts_exclude_kept_and_system_accounts(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as m:
            sudoers = Path(tmp) / "90-cloud-init-users"
            sudoers.write_text("# Created by cloud-init\nubuntu ALL=(ALL) NOPASSWD:ALL\n"
                               "admin ALL=(ALL) NOPASSWD:ALL\nsyslog ALL=(ALL) ALL\n")
            m.enter_context(patch.object(access, "CLOUD_SUDOERS", sudoers))
            accounts = {"ubuntu": 1000, "admin": 1001, "syslog": 104}
            m.enter_context(patch.object(access, "local_user", side_effect=lambda name: (
                type("Entry", (), {"pw_uid": accounts[name]}) if name in accounts else None)))
            self.assertEqual(access.provider_users(["admin"]), ["ubuntu"])
            self.assertEqual(access.provider_users(["ubuntu"]), ["admin"])

    def test_disabling_locks_and_expires_without_deleting(self):
        with patch.object(access, "run") as command:
            access.disable_provider_users(["ubuntu"])
        command.assert_called_once_with("usermod", "--lock", "--expiredate", "1",
                                        "--shell", "/usr/sbin/nologin", "ubuntu")

    def test_audit_flags_public_tcp_but_not_ssh_or_dhcp(self):
        ssh = 'tcp LISTEN 0 4096 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=1,fd=3))'
        socket_ssh = 'tcp LISTEN 0 4096 [::]:22 [::]:* users:(("systemd",pid=1,fd=50))'
        web = 'tcp LISTEN 0 511 0.0.0.0:3000 0.0.0.0:* users:(("node",pid=9,fd=20))'
        dhcp = 'udp UNCONN 0 0 0.0.0.0:68 0.0.0.0:* users:(("systemd-network",pid=5,fd=20))'
        other_udp = 'udp UNCONN 0 0 0.0.0.0:41641 0.0.0.0:* users:(("tailscaled",pid=7,fd=9))'
        fake_ssh = 'tcp LISTEN 0 5 0.0.0.0:22 0.0.0.0:* users:(("nc",pid=8,fd=3))'
        kinds = [audit.classify(row, {"22"}) for row in (ssh, socket_ssh, web, dhcp, other_udp, fake_ssh)]
        self.assertEqual(kinds, ["ssh", "ssh", "critical", "dhcp", "warning", "critical"])
        self.assertEqual(audit.published_ports("127.0.0.1:8080->80/tcp, 0.0.0.0:8443->443/tcp, 80/tcp"),
                         ["0.0.0.0:8443->443/tcp"])

    def test_critical_output_is_red_and_bold_on_request(self):
        import io
        stream = io.StringIO()
        with patch.dict(os.environ, PCPREP_COLOR="1", NO_COLOR=""):
            audit.critical("exposed", stream)
        self.assertEqual(stream.getvalue(), "\033[1;31mCRITICAL: exposed\033[0m\n")
        stream = io.StringIO()
        with patch.dict(os.environ, PCPREP_COLOR="", NO_COLOR=""):
            audit.critical("exposed", stream)
        self.assertEqual(stream.getvalue(), "CRITICAL: exposed\n")

    def test_network_report_separates_loopback_from_other_bindings(self):
        for address in ["[::1]:3000", "127.0.0.2:80", "[::ffff:127.0.0.1]:8000"]:
            self.assertFalse(audit.public_bind(address))
        for address in ["[::]:443", "*:8080", "0.0.0.0:80", "192.0.2.10:3000"]:
            self.assertTrue(audit.public_bind(address))

    def test_expiry_restores_files_and_previous_listener_mode(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as mocks:
            folder = Path(tmp)
            managed = folder / "managed.conf"
            managed.write_text("new")
            created = folder / "new.conf"
            created.write_text("new")
            (folder / "original").write_text("old")
            pending = folder / "pending"
            pending.write_text(str(folder))
            mocks.enter_context(patch.object(access, "PENDING", pending))
            command = mocks.enter_context(patch.object(access, "run"))
            reload_ssh = mocks.enter_context(patch.object(access, "reload_ssh"))
            mocks.enter_context(patch.object(access.subprocess, "run"))
            state = dict(backups={str(managed): "original", str(created): None},
                         firewall=True, enabled=True, socket=True, migrate=True, unit="test")
            access.restore(folder, state)
            self.assertEqual(managed.read_text(), "old")
            self.assertFalse(created.exists())
            self.assertFalse(pending.exists())
            reload_ssh.assert_called_once_with(True, True)
            command.assert_any_call("ufw", "reload")

    def test_original_connection_cannot_disarm_timer(self):
        connection = "192.0.2.1 43210 192.0.2.2 22"
        state = dict(admin="shitals", new="22", original=connection)
        with patch.dict(os.environ, SUDO_USER="shitals"), self.assertRaisesRegex(ValueError, "new SSH"):
            access.confirm(None, state, connection)

    def test_fresh_confirm_removes_only_owned_old_rule_after_listener_check(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as m:
            folder = Path(tmp)
            for attr in ("DROP", "JAIL", "PENDING"):
                m.enter_context(patch.object(access, attr, folder / attr))
            access.PENDING.write_text(str(folder))
            m.enter_context(patch.dict(os.environ, SUDO_USER="shitals"))
            m.enter_context(patch.object(access, "fresh_ssh_session", return_value=True))
            m.enter_context(patch.object(access, "validate"))
            m.enter_context(patch.object(access, "reload_ssh"))
            listeners = m.enter_context(patch.object(access, "check_listeners"))
            command = m.enter_context(patch.object(access, "run"))
            m.enter_context(patch.object(access.subprocess, "run"))
            state = dict(admin="shitals", new="2222", original="", ready_ticks=1,
                         migrate=True, final=access.POLICY + "Port 2222\n", socket=True,
                         jail_final="port = 2222\n", cleanup=[["allow", "22/tcp"]], unit="test")
            state["providers"] = ["ubuntu"]
            access.confirm(folder, state, "192.0.2.1 45000 192.0.2.2 2222")
            command.assert_any_call("usermod", "--lock", "--expiredate", "1",
                                    "--shell", "/usr/sbin/nologin", "ubuntu")
            self.assertFalse(access.PENDING.exists())
            self.assertEqual(access.DROP.read_text(), state["final"])
            self.assertEqual(access.JAIL.read_text(), state["jail_final"])
            listeners.assert_called_once_with(["2222"])
            command.assert_any_call("ufw", "--force", "delete", "allow", "22/tcp")


if __name__ == "__main__":
    unittest.main()
