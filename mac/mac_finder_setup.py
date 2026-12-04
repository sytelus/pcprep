#!/usr/bin/env python3
"""Configure Finder for development. Running without arguments only previews."""

# python3 mac_finder_setup.py          # Preview current and proposed settings
# python3 mac_finder_setup.py apply    # Apply settings and install Copy Full Path
# python3 mac_finder_setup.py keys     # Print the shortcut guide anytime
# python3 mac_finder_setup.py viewer   # Optional: install/open KeyClu

import argparse
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import uuid

FINDER = "com.apple.finder"
GLOBAL = "NSGlobalDomain"
LABEL = "Copy Full Path (⌥⌘C)"
SERVICES = Path.home() / "Library/Services"
WORKFLOW = SERVICES / (LABEL + ".workflow")

# Comment out any row you don't want. The title setting applies to Finder
# windows showing real folders. Individual apps control their own window titles.
PREFS = [
    (FINDER, "_FXShowPosixPathInTitle", True, "Full folder path in Finder titles"),
    (FINDER, "ShowPathbar", True, "Clickable folder hierarchy  ⌥⌘P"),
    (FINDER, "ShowStatusBar", True, "Item count and free disk space  ⌘/"),
    (FINDER, "AppleShowAllFiles", True, "Dotfiles in Finder  ⇧⌘."),
    (GLOBAL, "AppleShowAllFiles", True, "Dotfiles in native Open/Save dialogs  ⇧⌘."),
    (GLOBAL, "AppleShowAllExtensions", True, "Show extensions such as .json and .txt"),
    (FINDER, "_FXSortFoldersFirst", True, "Folders first when sorting by name"),
    (FINDER, "FXDefaultSearchScope", "SCcf", "Start searches in the current repo  ⌘F"),
    (GLOBAL, "NSNavPanelExpandedStateForSaveMode", True, "Expanded Save dialogs"),
    (GLOBAL, "NSNavPanelExpandedStateForSaveMode2", True, "Expanded Save dialogs, alternate key"),

    # Optional if you write shell commands in Notes, Mail, or TextEdit:
    # (GLOBAL, "NSAutomaticQuoteSubstitutionEnabled", False, "Keep straight quotes"),
    # (GLOBAL, "NSAutomaticDashSubstitutionEnabled", False, "Keep consecutive hyphens"),
]

KEYS = """⌘ Command    ⌥ Option    ⇧ Shift    ⌃ Control

Finder       ⌥⌘C       Copy selected file or folder paths as text
Finder       ⌥⌘P       Toggle the path bar
Finder       ⌘/        Toggle the status bar
Finder       ⌃⌘T       Pin the selected folder to the sidebar. Try ~/GitHubSrc.
Finder       ⌘F        Search the current folder after applying this setup
Finder       Space     Quick Look at the selected file
Finder       ⌘I        Get Info
File views   ⇧⌘G       Go to a path, such as ~/.ssh or ~/GitHubSrc
File views   ⇧⌘.       Toggle hidden items
File views   ⌘↑        Go up one folder
File views   ⇧⌘H       Go to your home folder
Most apps    ⌘,        Open Settings
VS Code      ⇧⌘P       Command Palette
VS Code      ⌘K ⌘S     Keyboard Shortcuts. Press the two chords in sequence.
KeyClu       ⌘ twice   Hold the second press to see the active app's shortcuts.
"""


def install_copy_action():
    # Use Apple's built-in Automator shell action. Finder supplies each
    # selected file or folder as a separate argument.
    shell_action = Path("/System/Library/Automator/Run Shell Script.action")
    meta = plistlib.loads((shell_action / "Contents/Info.plist").read_bytes())

    # Preserve spaces, apostrophes, Unicode, and shell punctuation.
    # Multiple paths are separated by newlines, with no extra newline at the end.
    command = r"""[ "$#" -gt 0 ] || exit 0
IFS=$'\n'
printf '%s' "$*" | LC_ALL=en_US.UTF-8 /usr/bin/pbcopy"""

    action = {
        "ActionBundlePath": str(shell_action),
        "ActionName": meta["AMName"],
        "BundleIdentifier": meta["CFBundleIdentifier"],
        "Class Name": meta["NSPrincipalClass"],
        "AMActionVersion": meta["CFBundleShortVersionString"],
        "AMAccepts": {"Container": "List", "Optional": True,
                      "Types": ["com.apple.cocoa.path"]},
        "AMProvides": meta["AMProvides"],
        "ActionParameters": dict(meta["AMDefaultParameters"], inputMethod=1,
                                 shell="/bin/bash", CheckedForUserDefaultShell=True,
                                 COMMAND_STRING=command),
    }
    for key in ("UUID", "InputUUID", "OutputUUID"):
        action[key] = str(uuid.uuid5(uuid.NAMESPACE_DNS, "finder-copy-path." + key))

    service = {
        "NSMenuItem": {"default": LABEL},
        "NSMessage": "runWorkflowAsService",
        "NSRequiredContext": {"NSApplicationIdentifier": FINDER},
        "NSSendFileTypes": ["public.item"],
    }
    info = {"CFBundleIdentifier": "local.finder.copy-full-path",
            "CFBundleName": LABEL, "CFBundleShortVersionString": "1.0",
            "NSServices": [service]}
    workflow_meta = {
        "workflowTypeIdentifier": "com.apple.Automator.servicesMenu",
        "serviceApplicationBundleID": FINDER,
        "serviceInputTypeIdentifier": "com.apple.Automator.fileSystemObject",
        "serviceOutputTypeIdentifier": "com.apple.Automator.nothing",
        "serviceProcessesInput": 0,
        "presentationMode": 11,
    }
    document = {"AMDocumentVersion": "2", "AMApplicationVersion": "2.10",
                "actions": [{"action": action}], "connectors": {},
                "workflowMetaData": workflow_meta}
    files = {"Contents/Info.plist": info, "Contents/Resources/document.wflow": document}

    # Reruns reuse an identical action. Preserve any custom one with this name.
    if os.path.lexists(WORKFLOW):
        for rel, expected in files.items():
            path = WORKFLOW / rel
            if WORKFLOW.is_symlink() or not path.is_file():
                raise SystemExit(f"Existing workflow needs review: {WORKFLOW}")
            if plistlib.loads(path.read_bytes()) != expected:
                raise SystemExit(f"Preserved your different existing workflow: {WORKFLOW}")
        return

    SERVICES.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=SERVICES, prefix=".finder-setup-") as tmp:
        bundle = Path(tmp) / WORKFLOW.name
        for rel, contents in files.items():
            path = bundle / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(plistlib.dumps(contents))
        bundle.rename(WORKFLOW)  # Make the complete action visible in one step.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", default="status",
                        choices=["status", "apply", "keys", "viewer"])
    mode = parser.parse_args().mode
    if mode == "keys":
        print(KEYS)
        return
    if sys.platform != "darwin" or (mode != "status" and os.geteuid() == 0):
        raise SystemExit("Run this on macOS as your regular user.")

    if mode == "viewer":
        # Optional third-party utility. macOS will ask you to grant Accessibility.
        locations = (Path("/Applications"), Path.home() / "Applications")
        if not any((folder / "KeyClu.app").is_dir() for folder in locations):
            brew = shutil.which("brew")
            if not brew:
                raise SystemExit("Install KeyClu from https://sergii.tatarenkov.name/apps/keyclu/")
            subprocess.run([brew, "install", "--cask", "keyclu"], check=True)
        subprocess.run(["/usr/bin/open", "-a", "KeyClu"], check=True)
        print("Press ⌘ twice and hold the second press.")
        return

    if mode == "apply":
        install_copy_action()

    for domain, key, value, label in PREFS:
        current = subprocess.run(["/usr/bin/defaults", "read", domain, key],
                                 capture_output=True, text=True)
        old = current.stdout.strip() if current.returncode == 0 else "(unset)"
        if isinstance(value, bool):
            kind, target = "-bool", str(int(value))
        else:
            kind, target = "-string", value
        print(f"{label}: {old} → {target}")
        if mode == "apply":
            subprocess.run(["/usr/bin/defaults", "write", domain, key, kind, target],
                           check=True)

    if mode == "apply":
        print(f"\nFinder action: {WORKFLOW}")
        print("If Finder needs refreshing, hold ⌥, right-click Finder in the Dock, and choose Relaunch.")
        print("Reopen apps to refresh their Open and Save dialogs.")
    print()
    print(KEYS)


if __name__ == "__main__":
    main()