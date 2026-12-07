"""Test when the ssh guard opens and closes ssh, without touching a firewall. Runs on Linux."""

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

if sys.platform == "linux":
    import vps_ssh_guard as guard
    COMMENT = guard.COMMENT
else:
    COMMENT = ""

PUBLIC = "22/tcp                     ALLOW       Anywhere                   # mine\n"
OURS = f"22/tcp                     ALLOW       Anywhere                   # {COMMENT}\n"
TAILNET = "22/tcp on tailscale0       ALLOW       Anywhere                   # SSH via Tailscale\n"
ONE = "22/tcp                     ALLOW       203.0.113.7\n"
APP = "OpenSSH (v6)               LIMIT       Anywhere (v6)\n"


@unittest.skipUnless(sys.platform == "linux", "runs on a server")
class Guard(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.commands, self.output = [], {}
        self.problem, self.risk, self.sshd, self.now = None, None, None, 1000.0
        self.ufw_works, self.raw, self.forcible = True, False, True
        self.output["sshd -T"] = "port 22\n"
        self.rules(TAILNET)

        def run(*args):
            line = " ".join(args)
            if args[0] == "iptables":
                if args[2] != "-C":
                    self.commands.append(f"raw {args[2]}")
                done = args[2] == "-I" or self.raw
                self.raw = args[2] != "-D" and (args[2] == "-I" or self.raw)
                return "" if done else None
            if args[0] == "ip6tables":
                return None
            if args[0] == "ufw" and args[1] != "status":
                self.commands.append(line)
                if self.ufw_works:
                    self.rules(*((TAILNET, OURS) if "allow" == args[2] and args[1] == "prepend" else (TAILNET,)))
                return "" if self.ufw_works else None
            return self.output.get(line)
        for name, value in (("run", run), ("STATE", self.root / "state.json"), ("MEMORY", self.root / "memory.json"),
                            ("PENDING", self.root / "pending"), ("REOPEN_AT", self.root / "reopen"), ("UNCONFIRMED", self.root / "unconfirmed"),
                            ("KEYS_ONLY", self.root / "keys-only.conf"),
                            ("mend_sshd", lambda port: self.sshd), ("password_risk", lambda port: None if guard.KEYS_ONLY.exists() and self.forcible else self.risk),
                            ("tailscale_problem", lambda port: self.problem)):
            self.patch(guard, name, value)
        self.patch(guard.shutil, "which", lambda name: name)
        self.patch(guard.time, "clock_gettime", lambda _: self.now)

    def patch(self, target, name, value):
        patch = mock.patch.object(target, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def rules(self, *lines):
        self.output["ufw status"] = "Status: active\n\nTo  Action  From\n--  ------  ----\n" + "".join(lines)

    def check(self, minutes=0):
        self.now += minutes * 60
        with contextlib.redirect_stdout(io.StringIO()) as out:
            guard.check()
        return out.getvalue()

    def state(self):
        return json.loads(guard.STATE.read_text())

    def fail(self, why="Tailscale is offline"):
        """Tailscale worked, and no longer does."""
        self.check()
        self.problem = why
        return self.check(2)

    OPEN = f"ufw prepend allow 22/tcp comment {COMMENT}"

    def test_opens_after_ten_bad_minutes_and_closes_after_ten_good_ones(self):
        self.assertIn("If that lasts 10 minutes", self.fail())
        self.check(9)
        self.assertEqual(self.commands, [])
        self.check(2)
        self.assertEqual(self.commands, [self.OPEN])
        self.assertEqual(self.state(), {"open": True, "why": "Tailscale is offline"})
        self.check(60)
        self.problem = None
        self.check(2)
        self.check(9)
        self.assertEqual(len(self.commands), 1)
        self.check(2)
        self.assertEqual(self.commands[1], "ufw delete allow 22/tcp")
        self.commands.clear()
        self.check(20)
        self.assertEqual(self.commands, [])

    def test_a_tailscale_that_comes_and_goes_still_opens_ssh(self):
        self.fail()
        for _ in range(3):
            self.problem = None
            self.check(2)
            self.problem = "Tailscale is offline"
            self.check(2)
        self.assertEqual(self.commands, [self.OPEN])

    def test_a_short_problem_passes(self):
        self.fail()
        self.problem = None
        for _ in range(3):
            self.check(2)
        self.assertEqual(self.state(), {})
        self.problem = "Tailscale is offline"
        self.check(8)
        self.assertEqual(self.commands, [])

    def test_a_restart_forgets_nothing_that_matters(self):
        self.check()
        guard.STATE.unlink()  # a restart empties /run
        self.rules(TAILNET, OURS)
        self.check()
        self.check(11)
        self.assertEqual(self.commands[0], "ufw delete allow 22/tcp")
        # Tailscale is down from the start, but it is known to have worked before.
        guard.STATE.unlink()
        self.commands.clear()
        self.problem = "Tailscale is not connected (NeedsLogin)"
        self.check()
        self.check(11)
        self.assertEqual(self.commands, [self.OPEN])

    def test_ssh_that_is_open_by_choice_is_left_alone(self):
        self.fail()
        for rule in (PUBLIC, APP):
            self.rules(TAILNET, rule)
            for _ in range(3):
                self.check(11)
        self.output["ufw status"] = "Status: inactive\n"
        self.check(11)
        self.assertEqual(self.commands, [])

    def test_a_server_that_never_used_tailscale_is_left_alone(self):
        self.problem = "Tailscale is not installed"
        self.rules(ONE)
        for _ in range(3):
            self.check(11)
        self.assertEqual(self.commands, [])

    def test_lets_nobody_in_with_a_password_while_ssh_is_open(self):
        self.risk = "ssh accepts a password for guest"
        self.output["sshd -t"] = ""
        self.fail()
        self.assertFalse(guard.KEYS_ONLY.exists())
        self.check(11)
        self.assertEqual(self.commands, [self.OPEN])
        self.assertIn("PasswordAuthentication no", guard.KEYS_ONLY.read_text())
        self.problem = None
        self.check(2)
        self.check(11)
        self.assertFalse(guard.KEYS_ONLY.exists())

    def test_stays_closed_if_passwords_cannot_be_turned_off(self):
        self.risk, self.forcible = "ssh accepts a password for guest", False
        self.output["sshd -t"] = ""
        self.fail()
        self.assertIn("stays closed", self.check(11))
        self.assertEqual(self.commands, [])
        self.assertEqual(self.state()["risk"], self.risk)
        self.forcible = True
        self.check(2)
        self.assertEqual(self.commands, [self.OPEN])

    def test_an_error_in_sshd_settings_keeps_the_last_answer(self):
        self.fail()
        self.sshd = "sshd has an error in its settings"
        self.risk = "would be wrong now"
        del self.output["sshd -T"]
        self.check(11)
        self.assertEqual(self.commands, [self.OPEN])
        self.assertEqual(self.state()["sshd"], self.sshd)

    def test_a_broken_ufw_does_not_stop_it(self):
        self.fail()
        self.ufw_works = False
        del self.output["ufw status"]
        self.check(11)
        self.assertEqual(self.commands, [self.OPEN, "raw -I"])
        self.assertTrue(self.state()["open"])
        self.problem, self.ufw_works = None, True
        self.rules(TAILNET)
        self.check(2)
        self.check(11)
        self.assertIn("raw -D", self.commands)
        self.assertFalse(self.raw)

    def test_waits_while_the_hardener_changes_the_firewall_but_not_for_ever(self):
        import os
        self.fail()
        guard.PENDING.touch()
        self.check(11)
        self.assertEqual(self.commands, [])
        os.utime(guard.PENDING, (1, 1))
        self.check(2)
        self.assertEqual(self.commands, [self.OPEN])

    def test_an_unconfirmed_closing_of_ssh_is_undone(self):
        guard.REOPEN_AT.write_text(str(guard.time.time() + 60))
        self.check()
        self.assertEqual(self.commands, [])
        guard.REOPEN_AT.write_text(str(guard.time.time() - 60))
        self.assertIn("Nobody confirmed", self.check())
        self.assertEqual(len(self.commands), 1)
        self.assertNotIn(COMMENT, self.commands[0])  # the guard must not close it by itself
        self.assertFalse(guard.REOPEN_AT.exists())

    def test_settings_unconfirmed_before_a_restart_are_undone(self):
        folder = self.root / "backup"
        folder.mkdir()
        (folder / "vps_access.py").touch()
        guard.UNCONFIRMED.write_text(str(folder))
        guard.PENDING.write_text(str(folder))
        self.check()
        self.assertTrue(guard.UNCONFIRMED.exists())  # its own timer still runs
        guard.PENDING.unlink()  # a restart
        self.assertIn("Undoing them", self.check())
        self.assertEqual(guard.PENDING.read_text(), str(folder))
        self.assertFalse(guard.UNCONFIRMED.exists())


@unittest.skipUnless(sys.platform == "linux", "runs on a server")
class Sshd(unittest.TestCase):
    """sshd itself, kept running with the last settings that worked."""

    def test_broken_settings_fall_back_to_the_last_good_ones(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ssh, good = root / "ssh", root / "kept/ssh-last-good"
            (ssh / "sshd_config.d").mkdir(parents=True)
            (ssh / "sshd_config").write_text(f"Include {ssh}/sshd_config.d/*.conf\n")
            (ssh / "sshd_config.d/00.conf").write_text("PasswordAuthentication no\n")
            calls, valid, rescued = [], [True], [False]

            def run(*args):
                calls.append(" ".join(args))
                if args[0] == "sshd":
                    return "" if valid[0] or "-f" in args else None
                if args[:2] == ("systemctl", "is-active"):
                    return "" if rescued[0] else None
                return ""
            with mock.patch.multiple(guard, run=run, SSH=ssh, GOOD_SSH=good, answers=lambda a, p: valid[0]), \
                    mock.patch.object(guard.shutil, "which", lambda name: name), mock.patch.object(guard, "Path", lambda p: root / "run" if p == "/run/sshd" else Path(p)), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertIsNone(guard.mend_sshd(22))
                self.assertEqual((good / "sshd_config").read_text(), f"Include {good}/sshd_config.d/*.conf\n")
                self.assertEqual((good / "sshd_config.d/00.conf").read_text(), "PasswordAuthentication no\n")
                valid[0] = False
                (ssh / "sshd_config.d/00.conf").write_text("Nonsense\n")
                self.assertIn("error in its settings", guard.mend_sshd(22))
                self.assertTrue(any("systemd-run" in c and str(good / "sshd_config") in c for c in calls), calls)
                self.assertEqual((good / "sshd_config.d/00.conf").read_text(), "PasswordAuthentication no\n")
                valid[0] = rescued[0] = True
                calls.clear()
                self.assertIsNone(guard.mend_sshd(22))
                self.assertIn(f"systemctl stop {guard.RESCUE}", calls)
                self.assertTrue(any(c.startswith("systemctl restart ssh") for c in calls), calls)


if __name__ == "__main__":
    unittest.main()
