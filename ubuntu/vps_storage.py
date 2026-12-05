"""Size and verify persistent swap and journald storage for prepare_new_vps.sh."""
import fcntl
import os
from pathlib import Path
import stat
import subprocess
import sys

from vps_access import run, write


MIB = 1024**2
GIB = 1024**3
SWAP_FILE = Path("/var/lib/pcprep/swapfile")
SWAP_UNIT = Path("/etc/systemd/system/var-lib-pcprep-swapfile.swap")
FSTAB = Path("/etc/fstab")
JOURNAL = Path("/var/log/journal")
DROP_IN = Path("/etc/systemd/journald.conf.d/99-pcprep-vps-storage.conf")
MARKER = "# Managed by pcprep prepare_new_vps.sh"
JOURNALD = "systemd-journald.service"
COMMON_SWAP_FILES = (Path("/swapfile"), Path("/swap.img"))


def mib(size):
    return f"{size / MIB:,.1f} MiB"


def existing_directory(path):
    while not path.exists():
        path = path.parent
    return path


def filesystem(path):
    """Measure the backing mount, including when the final directory is still absent."""
    fs = os.statvfs(existing_directory(path))
    return fs.f_blocks * fs.f_frsize, fs.f_bavail * fs.f_frsize


def targets(ram, swap_available, journal_capacity):
    swap_mib = min(ram, 2 * GIB, swap_available // 10) // MIB
    return swap_mib, min(journal_capacity // 50, GIB)


def active_swaps():
    swaps = {}
    for row in Path("/proc/swaps").read_text().splitlines()[1:]:
        name, _, size, used, _ = row.split()
        swaps[name] = f"{mib(int(size) * 1024)} usable, {mib(int(used) * 1024)} used"
    return swaps


def swap_summary(swaps):
    return ", ".join(f"{name} ({detail})" for name, detail in swaps.items()) or "none"


def boot_swaps():
    # Some systemd versions return a failure for an empty --type=swap listing.
    units = run("systemctl", "list-unit-files", "--no-legend", "--no-pager", capture=True)
    states = {}
    for row in units.splitlines():
        name, state, *_ = row.split()
        if name.endswith(".swap"):
            states[name] = state
    sources = []
    fstab = FSTAB.read_text() if FSTAB.exists() else ""
    for row in fstab.splitlines():
        fields = row.partition("#")[0].split()
        if len(fields) >= 3 and fields[2] == "swap":
            sources.append(fields[0])
    return states, sources


def swap_unit_text():
    return f"{MARKER}\n[Swap]\nWhat={SWAP_FILE}\n\n[Install]\nWantedBy=swap.target\n"


def owns_swap_unit():
    return not SWAP_UNIT.is_symlink() and SWAP_UNIT.is_file() and SWAP_UNIT.read_text() == swap_unit_text()


def check_swap_directory():
    directory = SWAP_FILE.parent
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError(f"Unsafe owner or permissions on {directory}")


def recover_interrupted_swap():
    # Only a previous run holding the lock and owning the unit may have staged this file.
    stage = SWAP_FILE.with_name(".pcprep-swapfile.new")
    if os.path.lexists(stage):
        check_swap_directory()
        info = stage.lstat()
        if not owns_swap_unit() or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError(f"Review the unexpected staging file {stage} before creating swap.")
        print(f"Reclaiming {mib(info.st_size)} from interrupted swap setup before measuring free space.")
        stage.unlink()


def create_swapfile(size_mib):
    directory = SWAP_FILE.parent
    fs_type = run("findmnt", "--noheadings", "--output", "FSTYPE", "--target",
                  existing_directory(directory), capture=True).strip()
    if fs_type == "btrfs" and not directory.exists():
        print(f"Creating a separate Btrfs subvolume at {directory} so the parent can still be snapshotted.")
        run("btrfs", "subvolume", "create", directory)
        directory.chmod(0o700)
    else:
        directory.mkdir(mode=0o700, exist_ok=True)
    check_swap_directory()
    path = SWAP_FILE.with_name(".pcprep-swapfile.new")
    if os.path.lexists(path):
        raise ValueError(f"Unexpected staging file at {path}")
    try:
        print(f"Writing {size_mib} MiB to a private swap file on {fs_type}.")
        if fs_type == "btrfs":
            run("btrfs", "subvolume", "show", directory, capture=True)
            run("btrfs", "filesystem", "mkswapfile", "--size", f"{size_mib}M", path)
            path.chmod(0o600)
        else:
            path.touch(mode=0o600, exist_ok=False)
            run("dd", "if=/dev/zero", f"of={path}", "bs=1M", f"count={size_mib}", "conv=fsync", "status=none")
            run("mkswap", path)
        os.link(path, SWAP_FILE)  # Publish the initialized file without overwriting an existing path.
    finally:
        path.unlink(missing_ok=True)


def configure_swap(size_mib, before):
    unit = SWAP_UNIT.name
    states, sources = boot_swaps()
    managed = owns_swap_unit()
    if not managed:
        existing = [f"{name} ({state})" for name, state in states.items()] + sources
        if before or existing:
            print(f"Keeping existing swap. Configured units or fstab sources: {', '.join(existing) or 'none'}.")
            if not before:
                print("No swap is active. Review the existing configuration if it should be enabled.")
            elif not existing:
                print("Active swap has no visible systemd swap unit or fstab entry for boot.")
            return
        for path in COMMON_SWAP_FILES:
            if os.path.lexists(path):
                raise ValueError(f"Found inactive {path} without a swap unit or fstab entry. "
                                 "Review it before allocating another file.")
        if os.path.lexists(SWAP_UNIT) or os.path.lexists(SWAP_FILE):
            raise ValueError(f"Review the existing {SWAP_FILE} or {SWAP_UNIT} before creating swap.")
    new_file = not os.path.lexists(SWAP_FILE)
    if new_file:
        if size_mib < 1:
            raise ValueError("The swap allocation rounds below 1 MiB. Free disk space and rerun.")
        if not managed:
            write(SWAP_UNIT, swap_unit_text(), 0o644)
        try:
            create_swapfile(size_mib)
        except BaseException:
            if not managed and not os.path.lexists(SWAP_FILE):
                SWAP_UNIT.unlink()
            raise
    else:
        check_swap_directory()
        info = SWAP_FILE.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError(f"Expected a private root-owned regular file at {SWAP_FILE}")
        print(f"Keeping {SWAP_FILE} at its existing size of {mib(info.st_size)}.")

    if str(SWAP_FILE) not in before:
        print(f"Activating {SWAP_FILE}.")
        run("systemctl", "daemon-reload")
        try:
            run("systemctl", "start", unit)
        except subprocess.CalledProcessError:
            if new_file and str(SWAP_FILE) not in active_swaps():
                SWAP_FILE.unlink()
                if not managed:
                    SWAP_UNIT.unlink()
                run("systemctl", "daemon-reload")
                print("Removed the newly allocated inactive swap file after activation failed.", file=sys.stderr)
            raise
    if states.get(unit) != "enabled":
        print(f"Enabling {unit} for boot.")
        run("systemctl", "enable", unit)
    state = run("systemctl", "is-enabled", unit, capture=True).strip()
    if state != "enabled":
        raise ValueError(f"{unit} boot state is {state}, expected enabled")
    if str(SWAP_FILE) not in active_swaps():
        raise ValueError(f"{SWAP_FILE} is missing from the kernel's active swaps")
    print(f"Verified {SWAP_FILE} is active and enabled at boot.")


def journal_settings():
    config = run("systemd-analyze", "cat-config", "systemd/journald.conf", capture=True)
    settings = {}
    section = ""
    for line in config.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[Journal]" and "=" in line:
            key, value = line.split("=", 1)
            if key.strip() in ("Storage", "SystemMaxUse"):
                settings[key.strip()] = value.strip()
    return settings


def journal_usage(machine_dir):
    if not machine_dir.exists():
        return "0 B (no persistent journal for this machine)"
    return run("journalctl", f"--directory={machine_dir}", "--disk-usage", capture=True).strip()


def configure_journal(limit, machine_dir):
    if DROP_IN.is_symlink():
        raise ValueError(f"Refusing to replace symlink {DROP_IN}")
    old = DROP_IN.read_text() if DROP_IN.exists() else None
    if old is not None and old.splitlines()[:1] != [MARKER]:
        raise ValueError(f"Review the operator-owned file {DROP_IN} before rerunning.")
    data = f"{MARKER}\n[Journal]\nStorage=persistent\nSystemMaxUse={limit}\n"
    changed = data != old
    if changed:
        print(f"Setting persistent storage and a {mib(limit)} cap in {DROP_IN}.")
        DROP_IN.parent.mkdir(mode=0o755, exist_ok=True)
        write(DROP_IN, data, 0o644)
    else:
        print(f"Journal configuration already matches {DROP_IN}.")
    restarting = False
    try:
        settings = journal_settings()
        actual = settings.get("SystemMaxUse", "")
        if settings.get("Storage") != "persistent" or not actual:
            raise ValueError(f"A journald setting overrides {DROP_IN}. Review systemd-analyze cat-config systemd/journald.conf.")
        if actual != str(limit) and run("numfmt", "--from=iec", actual, capture=True).strip() != str(limit):
            raise ValueError(f"Effective SystemMaxUse={actual}, expected {limit} bytes. Review later journald drop-ins.")
        if changed or not (machine_dir / "system.journal").is_file():
            restarting = True
            print("Restarting systemd-journald to apply persistent storage and its cap.")
            run("systemctl", "restart", JOURNALD)
        else:
            run("systemctl", "start", JOURNALD)
        run("systemctl", "is-active", "--quiet", JOURNALD)
        run("journalctl", "--flush")
        if not (machine_dir / "system.journal").is_file():
            raise ValueError(f"Persistent journal missing after flush: {machine_dir}/system.journal")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        if changed:
            print(f"Journal setup failed ({error}). Restoring the previous configuration at {DROP_IN}.", file=sys.stderr)
            if old is None:
                DROP_IN.unlink()
            else:
                write(DROP_IN, old, 0o644)
            if restarting:
                run("systemctl", "restart", JOURNALD)
        raise
    print(f"Journal after: Storage=persistent, SystemMaxUse={actual} ({mib(limit)}). {journal_usage(machine_dir)}")


def configure():
    recover_interrupted_swap()
    memory = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        if key in ("MemTotal", "MemAvailable"):
            memory[key] = int(value.split()[0]) * 1024  # /proc/meminfo uses KiB.
    swap_capacity, free = filesystem(SWAP_FILE.parent)
    journal_capacity, journal_free = filesystem(JOURNAL)
    swap_mib, limit = targets(memory["MemTotal"], free, journal_capacity)
    machine_dir = JOURNAL / Path("/etc/machine-id").read_text().strip()
    before = active_swaps()
    settings = journal_settings()
    old_limit = settings.get("SystemMaxUse") or f"systemd default (up to {mib(min(journal_capacity // 10, 4 * GIB))})"
    if old_limit.isdecimal():
        old_limit = f"{old_limit} bytes ({mib(int(old_limit))})"
    print(f"RAM: {mib(memory['MemTotal'])} total, {mib(memory['MemAvailable'])} available now.")
    print(f"Swap filesystem ({SWAP_FILE.parent}): {mib(swap_capacity)} total, {mib(free)} available.")
    print(f"Journal filesystem ({JOURNAL}): {mib(journal_capacity)} total, {mib(journal_free)} available.")
    print(f"Swap before: {swap_summary(before)}.")
    print(f"Journal before: Storage={settings.get('Storage') or 'auto'}, SystemMaxUse={old_limit}. {journal_usage(machine_dir)}")
    print(f"Size if creating swap: least of total RAM, 2048 MiB and 10% of available disk, rounded down = {swap_mib} MiB.")
    print(f"Persistent journal target: least of 2% of its filesystem and 1 GiB = {limit} bytes ({mib(limit)}).")
    if limit < 256 * MIB:
        print("The journal filesystem is small. Its 2% limit takes priority over the preferred 256 MiB minimum.")
    configure_swap(swap_mib, before)
    print(f"Swap after: {swap_summary(active_swaps())}. Filesystem now has {mib(filesystem(SWAP_FILE.parent)[1])} available.")
    configure_journal(limit, machine_dir)
    print("VPS swap and persistent journal checks completed.")


if __name__ == "__main__":
    try:
        if os.geteuid() != 0:
            raise ValueError("Run the storage setup with sudo.")
        os.environ["LC_ALL"] = "C"
        with open("/run/pcprep-vps-storage.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            configure()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"VPS storage setup failed: {error}")
