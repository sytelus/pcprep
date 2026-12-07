"""What new_vps.py shows and logs: what happens on this computer ("here") and on the server.

On the screen, the server's output is sorted: headings, results, warnings and errors stay, in color.
The hundreds of lines that package installers print only pass by on one moving line at the bottom,
which also shows that it is alive. --verbose shows them all. The log file has everything, with times.
"""
from __future__ import annotations

import codecs
import os
import re
import shutil
import sys
import threading
import time

LABELS = {"ok": ("[ OK ]", "32"), "skip": ("[SKIP]", "36"), "info": ("[INFO]", "34"), "warn": ("[WARN]", "33"),
          "fail": ("[FAIL]", "1;31"), "todo": ("[TODO]", "35"), "ask": ("[ ?? ]", "1;36")}
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
#: What installers print by the hundred.
NOISE = re.compile("|".join((
    r"\s*$", r"debconf:", r"\(Reading database", r"(Reading|Building|Solving|Calculating|Collecting|Preparing|Executing|Verifying) \w",
    r"(Get|Hit|Ign|Err):\d+ ", r"Fetched \d", r"(Selecting previously|Preparing to unpack|Unpacking|Setting up|Processing triggers|Adding 'diversion)",
    r"(Created|Removed) ('|symlink|\"?/etc/systemd)", r"Synchronizing state", r" (create|delete|rename|mode) ", r"\+ ", r"\d+ upgraded", r"Need to get",
    r"After this operation", r"The following", r"\S+ is already the newest", r"\S+ set to manually", r"(No|Running) (services|containers|user sessions|VM guests|kernel)",
    r"Restarting services|Service restarts being|User sessions running| systemctl restart| /etc/needrestart", r"no change ", r"[-\\|/ ]+$",
    r".*\d+%", r"(Downloading|Downloaded|Extracting|info: |Requirement already|Installing collected)", r"\[(master|main) [0-9a-f]+\]", r" Author:",
    r" \d+ files? changed", r"(config\.\w+|event|run_id|started_at|finished_at|audit_log|latest_log|script|script_sha256|repo_\w+|uid|user|hostname|kernel|"
    r"wsl|invocation_directory|result|exit_status|duration_seconds)=", r"'[^']+' -> '", r"accepted Terms|Accepting Anaconda", r"update-alternatives:",
    r"Skipping adding existing rule|Rules? (added|updated)|New profiles:", r"Extracting templates", r"gpg: ",
    r"\[(min_system|extra_install)\] ", r"removed '", r"The \S+ APT repository|.* will come from ", r"Installed the unattended", r"  (tailscale|other) commit|  (long|go) version",
    r"(Skipping|rustup is already|\.bashrc has been|Startup|Validating sudo|Adding component|Updating package lists|Installing build dep)",
    r"(Status|Logging|Default): |To +Action|-- +---")))
BAD = re.compile(r"(ERROR|FAILED|E: |fatal:|error:|Traceback)|.*\bCRITICAL\b|.*failed \(exit|.*failed at line")
WARNING = re.compile(r"(WARN|W: |NOTE|RECOMMENDED|PENDING|Warning)|\[\w+\]\[WARN\]|Needs attention")
GOOD = re.compile(r"(OK:|Verified|Complete|Created user|Added your|Gave )")


def clock(seconds):
    return f"{int(seconds) // 60}:{int(seconds) % 60:02}"


class Screen:
    def __init__(self):
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        if os.name == "nt":
            os.system("")  # lets an older Windows console show colors
        self.out = sys.stdout
        self.tty = self.out.isatty()
        self.color = self.tty and not os.environ.get("NO_COLOR")
        self.verbose = False
        self.log = None
        self.started = time.monotonic()
        self.steps = []  # [title, when it started, how long it took]
        self._lock = threading.RLock()
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._rest = ""  # the part of a line that has arrived so far
        self._passing = None  # the line passing by at the bottom, and since when nothing else was shown
        self._drawn = False
        self._list = False  # inside a list of packages
        self._ticker = None

    # ---- the pieces

    def paint(self, code, text):
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else text

    def write(self, text="", logged=True):
        with self._lock:
            if self._drawn:
                self.out.write("\r\x1b[2K")
                self._drawn = False
            self.out.write(text + "\n")
            self.out.flush()
            if logged:
                self.record(text)

    def record(self, text):
        if self.log:
            stamp = time.strftime("%H:%M:%S ")
            self.log.write("".join(stamp + line + "\n" for line in ANSI.sub("", text).split("\n")))
            self.log.flush()

    def line(self, kind, text, where="here"):
        """One thing that happened, where it happened, and how it went."""
        label, code = LABELS[kind]
        first, *more = text.split("\n")
        self.write(f"{self.paint(code, label)} {self.paint('2', f'{where:<6}')} {first}" + "".join(f"\n              {m}" for m in more))

    def ok(self, text, where="here"):
        self.line("ok", text, where)

    def note(self, text, where="here"):
        self.line("info", text, where)

    def warn(self, text, where="here"):
        self.line("warn", text, where)

    def title(self, text):
        """A heading. The steps it names are timed, for the summary."""
        now = time.monotonic()
        self.end_step()
        if text[:1].isdigit():
            self.steps.append([text, now, None])
        so_far = f" {clock(now - self.started)}"
        bar = "━" * max(4, min(shutil.get_terminal_size((100, 20)).columns, 100) - len(text) - len(so_far) - 5)
        self.write("\n" + self.paint("1;36", f"━━ {text} {bar}") + self.paint("2", so_far))

    def end_step(self):
        if self.steps and self.steps[-1][2] is None:
            self.steps[-1][2] = time.monotonic() - self.steps[-1][1]

    def summary(self, failed=False):
        """Each step, and how long it took."""
        self.end_step()
        self.write()
        for number, (text, _, took) in enumerate(self.steps):
            bad = failed and number == len(self.steps) - 1
            self.write(f"{self.paint('1;31', '[FAIL]') if bad else self.paint('32', '[ OK ]')} {text:<40} {self.paint('2', clock(took))}")

    # ---- the server's output

    def server(self, piece):
        """Show output of the server's as it arrives, sorted. A piece may end in the middle of a line."""
        self._rest += self._decoder.decode(piece)
        *lines, self._rest = re.split(r"\r\n|\n|\r", self._rest)
        for text in lines:
            self._server_line(text.rstrip())

    def raw(self, piece):
        """Show output that is formatted already."""
        self._rest += self._decoder.decode(piece)
        *lines, self._rest = re.split(r"\r\n|\n", self._rest)
        for text in lines:
            self.write(text)

    def rest(self):
        """The server's output ended for now."""
        if self._rest.strip():
            self._server_line(self._rest.rstrip())
        with self._lock:
            self._rest, self._passing, self._list = "", None, False
            if self._drawn:
                self.out.write("\r\x1b[2K")
                self.out.flush()
                self._drawn = False

    def _server_line(self, text):
        plain = ANSI.sub("", text)
        # apt lists packages on lines that start with two spaces.
        self._list = plain.startswith("The following") or (self._list and plain.startswith("  "))
        if not self.verbose and (self._list or NOISE.match(plain)) and not BAD.match(plain):
            self.record(f"server | {plain}")
            self._pass_by(plain.strip())
            return
        self.record(f"server | {plain}")
        prefix = " " * 7 + self.paint("2", "server")
        if plain.startswith("==> "):
            self.write(f"{prefix} {self.paint('1', plain[4:])}", logged=False)
        else:
            code = "1;31" if BAD.match(plain) else "33" if WARNING.match(plain) else "32" if GOOD.match(plain) else None
            self.write(f"{prefix} {self.paint(code, plain) if code else text}", logged=False)
        with self._lock:
            if self._passing:
                self._passing = (self._passing[0], time.monotonic())

    def _pass_by(self, text):
        with self._lock:
            self._passing = (text or (self._passing or ("",))[0], (self._passing or (0, time.monotonic()))[1])
            if not self._ticker:
                self._ticker = threading.Thread(target=self._tick, daemon=True)
                self._ticker.start()
        self._draw()

    def _draw(self):
        with self._lock:
            if not self._passing:
                return
            text, since = self._passing
            quiet = time.monotonic() - since
            if self.tty:
                took = clock(time.monotonic() - (self.steps[-1][1] if self.steps else self.started))
                room = shutil.get_terminal_size((100, 20)).columns - 24
                self.out.write(f"\r\x1b[2K{self.paint('2', f'       server … {took} {text[:room]}')}")
                self.out.flush()
                self._drawn = True
            elif quiet > 60:
                self._passing = (text, time.monotonic())
                self.write(f"       server … still working: {text[:80]}", logged=False)

    def _tick(self):
        while True:
            time.sleep(1)
            self._draw()
