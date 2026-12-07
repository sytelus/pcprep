"""Test new_vps.py's decisions without a server. Runs on Windows, macOS and Linux."""

import argparse
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

import new_vps


class FakeServer(new_vps.Login):
    """Answers each command with the next prepared (status, output)."""

    def __init__(self, *answers):
        super().__init__(Path("."), "ada", "server", 22, key=Path("key"))
        self.answers, self.calls = list(answers), []

    def run(self, script, *args, stdin=b"", check=True, show=None, timeout=None, errors_too=True):
        self.calls.append((script, args))
        status, text = self.answers.pop(0)
        if show:
            show(text.encode())
        return status, text


class NewVps(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.addCleanup(new_vps.left_to_do.clear)
        for target, value in (("HOME", self.home), ("screen", mock.MagicMock())):
            patch = mock.patch.object(new_vps, target, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(new_vps.time, "sleep")
        patch.start()
        self.addCleanup(patch.stop)

    def options(self, **values):
        defaults = dict(host="203.0.113.10", port=22, login="ubuntu", admin="ada", key=str(self.home / "key"), name="vps",
                        accounts="sy_agent", git_name="Ada", git_email="ada@example.com", yes=True, no_tailscale=False)
        return argparse.Namespace(**{**defaults, **values})

    def test_secrets_are_escaped_for_systemd_and_one_line(self):
        self.assertEqual(new_vps.environment_file({"A": 'x"$y`' + "\\"}), 'A="x' + r'\"\$y\`\\' + '"\n')
        with self.assertRaises(new_vps.Stop):
            new_vps.environment_file({"A": "x\nB=1"})

    def test_password_never_appears_in_the_command(self):
        login = new_vps.Login(self.home, "ubuntu", "203.0.113.10", 22, password="p@ss word")
        self.assertNotIn("p@ss word", " ".join(login.command("-T")))
        self.assertEqual(login.environment()["PCPREP_ASKPASS"], "p@ss word")
        self.assertTrue(all("p@ss" not in f.read_text() for f in self.home.glob("askpass*")))
        self.assertIsNone(new_vps.Login(self.home, "ada", "203.0.113.10", 22, key=Path("key")).environment())

    def test_a_lost_connection_resumes_where_it_stopped(self):
        server = FakeServer((0, "started"), (255, "12345"), (255, ""), (0, "678"), (0, "0"))
        new_vps.set_up(server, self.options(), {"github": ""})
        self.assertEqual([args for _, args in server.calls[1:4]], [("0",), ("5",), ("5",)])
        self.assertEqual(new_vps.left_to_do, [])

    def test_a_connection_that_stays_lost_gives_up(self):
        server = FakeServer((0, "started"), *[(255, "")] * 60)
        self.assertRaises(new_vps.Stop, new_vps.set_up, server, self.options(), {"github": ""})

    def test_settings_the_server_undid_are_made_again(self):
        server = FakeServer((0, ""), (1, ""), (2, "hardened"), (0, "confirmed"), (0, ""))
        new_vps.keep_settings(server)
        self.assertIn("vps_harden.sh", server.calls[2][0])
        self.assertIn("pcprep-vps-pending", server.calls[3][0])
        server = FakeServer((0, ""), (0, ""))
        new_vps.keep_settings(server)

    def test_setup_result_decides_whether_to_go_on(self):
        for code, fails in (("0", False), ("2", False), ("1", True), ("none", True)):
            with self.subTest(code=code):
                server = FakeServer((0, "started"), (0, ""), (0, code))
                if fails:
                    self.assertRaises(new_vps.Stop, new_vps.set_up, server, self.options(), {"github": ""})
                else:
                    new_vps.set_up(server, self.options(), {"github": ""})

    def test_a_changed_server_identity_needs_a_yes(self):
        (self.home / "known_hosts").touch()
        changed = (False, "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!")
        with mock.patch.object(new_vps, "ssh_banner", return_value="open"), \
                mock.patch.object(new_vps.Login, "works", return_value=changed), \
                mock.patch.object(new_vps, "yes", return_value=False):
            with self.assertRaises(new_vps.Stop):
                new_vps.get_in(self.options(), self.home, {})
        self.assertTrue((self.home / "known_hosts").exists())

    def test_login_prefers_your_account_then_the_password_from_an_earlier_run(self):
        with mock.patch.object(new_vps, "ssh_banner", return_value="open"), \
                mock.patch.object(new_vps.Login, "run", return_value=(0, "")), \
                mock.patch.object(new_vps.Login, "works", lambda self: (self.user == "ada" and self.host == "100.64.0.9", "")):
            admin, provider = new_vps.get_in(self.options(), self.home, {"tailscale_ip": "100.64.0.9"})
            self.assertEqual((admin.host, provider), ("100.64.0.9", None))
        (self.home / "login-password.txt").write_text("ubuntu: changed\n")
        with mock.patch.object(new_vps, "ssh_banner", return_value="open"), \
                mock.patch.dict(os.environ, {"VPS_LOGIN_PASSWORD": "original"}), \
                mock.patch.object(new_vps.Login, "works", lambda self: (self.password == "changed", "denied")):
            admin, provider = new_vps.get_in(self.options(), self.home, {})
            self.assertEqual((admin, provider.password), (None, "changed"))

    def test_ssh_names_are_added_once_and_yours_are_kept(self):
        config = self.home / ".ssh/config"
        config.parent.mkdir()
        config.write_text("Host vps-agent\n  User someone\n")
        status = {"Self": {"DNSName": "vps.tail1.ts.net.", "TailscaleIPs": ["100.64.0.9"]}}
        for _ in range(2):
            with mock.patch.object(new_vps.subprocess, "run") as run:
                run.return_value.stdout = "hostname vps.tail1.ts.net\n"
                self.assertEqual(new_vps.add_ssh_names(self.options(), status), "vps")
        text = config.read_text()
        self.assertEqual(re.findall(r"(?m)^Host (\S+)", text), ["vps-agent", "vps", "vps-rescue"])
        self.assertIn("Host vps-rescue\n  HostName 203.0.113.10\n  User ada\n", text)
        self.assertIn("HostName vps.tail1.ts.net\n  User ada\n  IdentityFile ~/key", text)
        with mock.patch.object(new_vps.subprocess, "run") as run:
            run.return_value.stdout = "hostname old.example.com\n"
            self.assertIn("ada@vps.tail1.ts.net", new_vps.add_ssh_names(self.options(), status))

    def test_your_own_address_becomes_trusted(self):
        self.assertEqual(new_vps.own_network("203.0.113.7"), "203.0.113.7/32")
        self.assertEqual(new_vps.own_network("2600:1700:1:2:3::4"), "2600:1700:1:2::/64")
        self.assertEqual([new_vps.own_network(a) for a in ("127.0.0.1", "100.101.102.103", "fd7a:115c:a1e0::2", "")], [""] * 4)


if __name__ == "__main__":
    unittest.main()
