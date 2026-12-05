"""Exercise allocation bounds, ownership, reruns and recovery without host changes."""
import io
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if sys.platform == "linux":
    import vps_storage as storage


@unittest.skipUnless(sys.platform == "linux", "requires Linux")
class StorageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.swap = self.root / "pcprep" / "swapfile"
        self.unit = self.root / "var-lib-pcprep-swapfile.swap"
        self.drop = self.root / "journald.conf.d" / "99-pcprep-vps-storage.conf"
        self.machine = self.root / "machine"
        self.fstab = self.root / "fstab"
        self.fstab.write_text("# inactive example: /dev/example none swap sw 0 0\n")
        self.active = {}
        self.units = {"systemd-journald.service": "static"}
        self.calls = []
        self.failure = None
        self.later_config = ""
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.multiple(storage, SWAP_FILE=self.swap, SWAP_UNIT=self.unit, FSTAB=self.fstab,
                                           DROP_IN=self.drop, COMMON_SWAP_FILES=(self.root / "swap.img",)))
        stack.enter_context(patch.object(storage, "run", side_effect=self.run_tool))
        stack.enter_context(patch.object(storage, "active_swaps", side_effect=lambda: self.active.copy()))
        self.output = stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(redirect_stderr(io.StringIO()))

    def run_tool(self, *args, capture=False):
        self.calls.append(args)
        if args[:2] == self.failure:
            raise subprocess.CalledProcessError(1, args)
        if args[:2] == ("systemctl", "list-unit-files"):
            return "".join(f"{name} {state} -\n" for name, state in self.units.items())
        if args[0] == "findmnt":
            return "ext4\n"
        if args[0] == "dd":
            dest = next(Path(arg[3:]) for arg in args if arg.startswith("of="))
            count = next(int(arg[6:]) for arg in args if arg.startswith("count="))
            with dest.open("r+b") as stream:
                stream.truncate(count * storage.MIB)
        elif args[:2] == ("systemctl", "start") and args[2] == self.unit.name:
            self.assertTrue(self.swap.is_file())
            self.active[str(self.swap)] = "fixture swap"
        elif args[:2] == ("systemctl", "enable"):
            self.units[self.unit.name] = "enabled"
        elif args[:2] == ("systemctl", "is-enabled"):
            return self.units.get(self.unit.name, "disabled")
        elif args[0] == "systemd-analyze":
            return ("[Journal]\nStorage=auto\n" + (self.drop.read_text() if self.drop.exists() else "")
                    + self.later_config)
        elif args[:2] == ("journalctl", "--flush"):
            self.machine.mkdir(exist_ok=True)
            (self.machine / "system.journal").touch()
        return ""

    def test_sizing_uses_separate_filesystems_and_respects_small_disks(self):
        g, m = storage.GIB, storage.MIB
        for ram, free, journal_fs, want_swap, want_cap in (
            (8 * g, 6 * g, 25 * g, 614, 512 * m), (8 * g, 100 * g, 100 * g, 2048, g),
            (512 * m, 100 * g, 5 * g, 512, (5 * g) // 50), (g, 9 * m, 50 * g, 0, g),
        ):
            with self.subTest(ram=ram, free=free, journal_fs=journal_fs):
                self.assertEqual(storage.targets(ram, free, journal_fs), (want_swap, want_cap))

    def test_first_allocation_and_rerun_keep_the_same_active_file(self):
        storage.configure_swap(2, {})
        self.assertEqual(self.swap.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.swap.stat().st_size, 2 * storage.MIB)
        self.assertEqual(self.units[self.unit.name], "enabled")
        self.assertIn(f"What={self.swap}", self.unit.read_text())
        inode = self.swap.stat().st_ino
        self.calls.clear()
        storage.configure_swap(1, self.active)
        self.assertEqual((self.swap.stat().st_ino, self.swap.stat().st_size), (inode, 2 * storage.MIB))
        self.assertFalse(any(call[0] in ("dd", "mkswap") or call[1] in ("start", "enable") for call in self.calls))
        self.active.clear()
        self.units[self.unit.name] = "disabled"
        storage.configure_swap(1, {})
        self.assertEqual(self.swap.stat().st_ino, inode)
        self.assertIn(str(self.swap), self.active)
        self.assertEqual(self.units[self.unit.name], "enabled")

    def test_existing_swap_including_disabled_boot_entries_is_preserved(self):
        storage.configure_swap(123, {"/dev/zram0": "128 MiB"})
        self.units["provider.swap"] = "disabled"
        storage.configure_swap(123, {})
        del self.units["provider.swap"]
        self.fstab.write_text("/provider.img none swap noauto 0 0\n")
        storage.configure_swap(123, {})
        self.assertFalse(self.swap.exists())
        self.assertFalse(self.unit.exists())
        self.assertTrue(all(call[:2] == ("systemctl", "list-unit-files") for call in self.calls))

    def test_low_space_and_unmanaged_files_are_reported(self):
        with self.assertRaisesRegex(ValueError, "below 1 MiB"):
            storage.configure_swap(0, {})
        existing = self.root / "swap.img"
        existing.write_text("operator data")
        with self.assertRaisesRegex(ValueError, "inactive"):
            storage.configure_swap(100, {})
        self.assertEqual(existing.read_text(), "operator data")
        self.assertFalse(self.unit.exists())

    def test_activation_failure_reclaims_disk_and_allows_retry(self):
        self.failure = ("systemctl", "start")
        with self.assertRaises(subprocess.CalledProcessError):
            storage.configure_swap(2, {})
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.swap.exists())
        self.failure = None
        storage.configure_swap(1, {})
        self.assertIn(str(self.swap), self.active)

    def test_interrupted_write_is_reclaimed_only_for_an_owned_unit(self):
        self.swap.parent.mkdir()
        stage = self.swap.with_name(".pcprep-swapfile.new")
        stage.write_text("partial allocation")
        with self.assertRaisesRegex(ValueError, "unexpected staging"):
            storage.recover_interrupted_swap()
        self.assertTrue(stage.exists())
        self.unit.write_text(storage.swap_unit_text())
        storage.recover_interrupted_swap()
        self.assertFalse(stage.exists())
        storage.configure_swap(1, {})
        self.assertIn(str(self.swap), self.active)

    def test_failed_boot_enablement_keeps_active_swap_for_a_retry(self):
        self.failure = ("systemctl", "enable")
        with self.assertRaises(subprocess.CalledProcessError):
            storage.configure_swap(2, {})
        inode = self.swap.stat().st_ino
        self.assertIn(str(self.swap), self.active)
        self.failure = None
        storage.configure_swap(1, self.active)
        self.assertEqual(self.swap.stat().st_ino, inode)
        self.assertEqual(self.units[self.unit.name], "enabled")

    def test_before_and_after_report_uses_actual_filesystems(self):
        journal = self.root / "journal"
        self.machine = journal / Path("/etc/machine-id").read_text().strip()
        journal.mkdir()
        sizes = {journal: (25 * storage.GIB, storage.GIB), self.swap.parent: (storage.GIB, 25 * storage.MIB)}
        with patch.object(storage, "JOURNAL", journal), patch.object(storage, "filesystem", side_effect=sizes.__getitem__):
            storage.configure()
        output = self.output.getvalue()
        for detail in ("available now", "Swap before: none", "Journal before: Storage=auto",
                       "rounded down = 2 MiB", "Swap after:", "Journal after: Storage=persistent",
                       "SystemMaxUse=536870912 (512.0 MiB)", "checks completed"):
            self.assertIn(detail, output)

    def test_journal_applies_cap_and_skips_restart_on_identical_rerun(self):
        storage.configure_journal(storage.GIB, self.machine)
        self.assertIn("Storage=persistent\nSystemMaxUse=1073741824\n", self.drop.read_text())
        self.assertIn(("systemctl", "restart", storage.JOURNALD), self.calls)
        self.calls.clear()
        storage.configure_journal(storage.GIB, self.machine)
        self.assertNotIn(("systemctl", "restart", storage.JOURNALD), self.calls)
        self.assertIn(("journalctl", "--flush"), self.calls)

    def test_later_override_and_failed_flush_restore_previous_configuration(self):
        self.later_config = "[Journal]\nStorage=volatile\n"
        with self.assertRaisesRegex(ValueError, "overrides"):
            storage.configure_journal(storage.GIB, self.machine)
        self.assertFalse(self.drop.exists())
        self.later_config = ""
        storage.configure_journal(storage.MIB, self.machine)
        old = self.drop.read_text()
        self.failure = ("journalctl", "--flush")
        with self.assertRaises(subprocess.CalledProcessError):
            storage.configure_journal(storage.GIB, self.machine)
        self.assertEqual(self.drop.read_text(), old)

    def test_operator_journal_dropin_is_preserved(self):
        self.drop.parent.mkdir()
        self.drop.write_text("[Journal]\nStorage=auto\n")
        with self.assertRaisesRegex(ValueError, "operator-owned"):
            storage.configure_journal(storage.GIB, self.machine)
        self.assertEqual(self.drop.read_text(), "[Journal]\nStorage=auto\n")
