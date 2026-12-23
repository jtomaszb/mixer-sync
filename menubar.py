#!/usr/bin/env python3
"""Menubar item for sync.sh — click "Sync now" instead of running the script.

Run with ./run-menubar.sh (uses the local .venv with rumps installed).
"""

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import rumps

HERE = Path(__file__).resolve().parent
SYNC = HERE / "sync.sh"
CLEAN = HERE / "clean_raw.py"
SOURCE_CANDIDATES = [Path("/Volumes/Tascam/MTR"), Path("/Volumes/TASCAM_M/MTR")]


def find_source():
    return next((p for p in SOURCE_CANDIDATES if p.is_dir()), SOURCE_CANDIDATES[0])


def find_volume():
    """Mount point of the inserted card (even if it has no MTR folder), or None."""
    return next((p.parent for p in SOURCE_CANDIDATES if p.parent.is_mount()), None)


DEST = Path.home() / "Music" / "Mixer"
LOG = Path.home() / "Library" / "Logs" / "mixer-sync.log"

ANSI = re.compile(r"\x1b\[[0-9;]*m")
STEP = re.compile(r"^Step (\d): (.*)")
CLEAN_RESULT = re.compile(r"Verified: (\d+) file\(s\), (\d+) raw track\(s\), (.+?) can be freed")
CHECK_RESULT = re.compile(r"^Result: new=(\d+) bytes=(\d+) changed=(\d+)$")
DISSENTER = re.compile(r"dissented by PID \d+ \((.+?)\)(?: Dissenter|$)")  # diskutil: volume in use

# GUI apps don't inherit the shell PATH; sync.sh needs ffmpeg and rsync from brew.
ENV = {**os.environ, "PATH": f"/opt/homebrew/bin:/usr/local/bin:{os.environ.get('PATH', '')}"}

IDLE, BUSY, PENDING = "🎚", "🎚…", "🎚●"  # PENDING: the card has files not yet synced


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# Known failure signatures in the sync log, checked in order; the first match is shown in the
# menu. Each entry is (regex, message); "{free}" is filled with the free space on ~/Music.
DIAGNOSES = [
    (re.compile(r"No space left on device|error code: -28|ENOSPC", re.I),
     "Disk full: only {free} free. Free up space (or move old raw/processed audio), then sync again"),
    (re.compile(r"Required tool not found|\b(ffmpeg|ffprobe|rsync)(: command)? not found", re.I),
     "A required tool (ffmpeg/rsync) is missing. Try: brew install ffmpeg rsync"),
    (re.compile(r"Permission denied|Operation not permitted", re.I),
     "Permission denied. Give the app Full Disk Access / Removable Volumes access in System Settings"),
    # Not a bare "SD card": sync.sh prints "Step 1: Copy from SD card" on every run.
    (re.compile(r"Input/output error|Device not configured|Source not found", re.I),
     "SD card unreadable or removed mid-sync. Re-insert it and sync again"),
]


# Cheap pre-filter so the full run output isn't kept in memory, only lines that might matter.
DIAGNOSE_HINT = re.compile("|".join(p.pattern for p, _ in DIAGNOSES), re.I)


def free_space():
    try:
        return human(shutil.disk_usage(DEST.parent if DEST.parent.exists() else Path.home()).free)
    except OSError:
        return "little space"


def diagnose(lines):
    """Return a one-line explanation for the first known failure found in `lines`, or None."""
    text = "\n".join(lines)
    for pattern, message in DIAGNOSES:
        if pattern.search(text):
            return message.format(free=free_space())
    return None


def confirm(title, message, ok_label):
    """Modal Yes/No dialog via osascript (safe from a worker thread). True if confirmed."""
    esc = lambda t: t.replace("\\", "\\\\").replace('"', '\\"')
    script = (f'display dialog "{esc(message)}" with title "{esc(title)}" '
              f'buttons {{"Cancel", "{esc(ok_label)}"}} default button "Cancel" with icon caution')
    return subprocess.run(["osascript", "-e", script], capture_output=True).returncode == 0


def notify(title, message):
    # osascript works without an app bundle, unlike rumps.notification on recent macOS.
    esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{esc(message)}" with title "{esc(title)}"'
    subprocess.run(["osascript", "-e", script], check=False)


class MixerSync(rumps.App):
    def __init__(self):
        super().__init__("Mixer Sync", title=IDLE, quit_button="Quit")
        self.status = rumps.MenuItem("Idle")
        self.diagnosis = rumps.MenuItem("")
        self.sync_item = rumps.MenuItem("Sync now", callback=self.sync_now)
        self.check_item = rumps.MenuItem("Check SD card for new files", callback=self.check_card)
        self.clean_item = rumps.MenuItem("Clean raw files…", callback=self.clean_raw)
        self.eject_item = rumps.MenuItem("Eject SD card", callback=self.eject_card)
        self.menu = [
            self.sync_item,
            self.check_item,
            self.clean_item,
            self.eject_item,
            self.status,
            self.diagnosis,
            None,
            rumps.MenuItem("Open processed folder", callback=lambda _: self.open(DEST / "processed")),
            rumps.MenuItem("Open raw folder", callback=lambda _: self.open(DEST / "raw")),
            rumps.MenuItem("Show last log", callback=lambda _: self.open(LOG)),
        ]
        self.running = False
        self.show_diagnosis(None)

    def show_diagnosis(self, text):
        """Show the diagnosis line only when there is one; hide it otherwise."""
        if text:
            self.diagnosis.title = f"Diagnosis: {text}"[:120]
        self.diagnosis._menuitem.setHidden_(not text)

    @staticmethod
    def open(path):
        subprocess.run(["open", str(path)], check=False)

    def sync_now(self, _):
        if self.running:
            return
        if not find_source().is_dir():
            notify("Mixer Sync", "SD card not found — is it plugged in?")
            self.status.title = "SD card not found"
            return
        self.set_busy(True)
        self.status.title = "Starting…"
        threading.Thread(target=self.run_sync, daemon=True).start()

    def set_busy(self, busy):
        """Grey out the actions (and show the busy icon) while one of them runs."""
        self.running = busy
        self.title = BUSY if busy else IDLE
        self.sync_item.set_callback(None if busy else self.sync_now)
        self.check_item.set_callback(None if busy else self.check_card)
        self.clean_item.set_callback(None if busy else self.clean_raw)
        self.eject_item.set_callback(None if busy else self.eject_card)

    def check_card(self, _):
        if self.running:
            return
        if not find_source().is_dir():
            notify("Mixer Sync", "SD card not found — is it plugged in?")
            self.status.title = "SD card not found"
            return
        self.set_busy(True)
        self.status.title = "Checking card…"
        threading.Thread(target=self.run_check, daemon=True).start()

    def clean_raw(self, _):
        if self.running:
            return
        if not (DEST / "raw").is_dir() or not (DEST / "processed").is_dir():
            notify("Mixer Sync", "No raw/ and processed/ folders to clean yet")
            return
        self.set_busy(True)
        self.status.title = "Verifying raw files…"
        threading.Thread(target=self.run_clean, daemon=True).start()

    def eject_card(self, _):
        if self.running:
            return
        volume = find_volume()
        if not volume:
            notify("Mixer Sync", "SD card not found — is it plugged in?")
            self.status.title = "SD card not found"
            return
        self.set_busy(True)
        self.status.title = "Ejecting SD card…"
        threading.Thread(target=self.run_eject, args=(volume,), daemon=True).start()

    def run_eject(self, volume):
        """Eject the card with diskutil. Never forced: if a file is in use, it stays mounted."""
        error = None
        try:
            p = subprocess.run(["/usr/sbin/diskutil", "eject", str(volume)], capture_output=True,
                               text=True, stdin=subprocess.DEVNULL, timeout=120)
            if p.returncode != 0:
                error = " ".join((p.stderr.strip() or p.stdout.strip() or "eject failed").split())
                blocker = DISSENTER.search(error)
                if blocker:
                    error = f"card in use by {Path(blocker.group(1)).name}. Close it and try again"
        except Exception as exc:  # timeout, ...
            error = str(exc)
        if error:
            notify("Mixer Sync: eject failed", error)
            self.status.title = f"Eject failed: {error}"[:80]
        else:
            notify("Mixer Sync", "SD card ejected, safe to remove")
            self.status.title = f"SD card ejected ({time.strftime('%H:%M')})"
            self.sync_item.title = "Sync now"  # an earlier check's count was for this card
        self.set_busy(False)
        if self.sync_item.title != "Sync now":
            self.title = PENDING  # still mounted, with files an earlier check found unsynced

    def run_clean(self):
        """Run clean_raw.py once: it verifies, we ask, and it deletes only what it verified."""
        pending = self.title == PENDING
        error, summary = None, None
        try:
            # stderr goes to a file: an unread pipe would block the script once it filled up.
            with tempfile.TemporaryFile("w+") as errors, subprocess.Popen(
                [str(CLEAN), "-j", "4", "--delete", "--stdin-confirm"], text=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                env={**ENV, "PYTHONUNBUFFERED": "1"},
            ) as proc:
                answered = False
                for raw in proc.stdout:
                    line = ANSI.sub("", raw).strip()
                    m = CLEAN_RESULT.search(line)
                    if m and not answered:
                        files, tracks, size = m.groups()
                        if tracks == "0":  # nothing verified: the script exits without asking
                            continue
                        answered = True
                        summary = (tracks, size)
                        self.status.title = f"Waiting for confirmation ({size})"
                        ok = confirm("Clean raw files",
                                     f"{tracks} raw tracks ({size}) are verified as fully represented "
                                     "in processed/ and will be permanently deleted. processed/ "
                                     "becomes the only copy, so make sure it is backed up. Files that "
                                     "fail verification are kept.", "Delete")
                        proc.stdin.write("yes\n" if ok else "no\n")
                        proc.stdin.close()
                        self.status.title = "Deleting verified raw files…" if ok else "Clean cancelled"
                        if not ok:
                            summary = None
                    elif not answered:
                        prog = re.search(r"\[(\d+)/(\d+)\]", line)
                        if prog:
                            self.status.title = f"Verifying raw files ({prog.group(1)}/{prog.group(2)})…"
                code = proc.wait()
                errors.seek(0)
                err = errors.read().strip()
            if not answered and code == 0:
                self.status.title = "No raw files to clean"
                notify("Mixer Sync", "No raw files are verified as safely cleanable")
            elif code != 0 and (summary or not answered):  # not a "Cancel", which also exits 1
                error = (err.splitlines() or ["clean_raw.py failed"])[-1]
            elif summary:
                tracks, size = summary
                notify("Mixer Sync", f"Removed {tracks} raw tracks, freed {size}")
                self.status.title = f"Cleaned raw: freed {size} ({time.strftime('%H:%M')})"
        except Exception as exc:  # clean_raw.py missing, ...
            error = str(exc)
        if error:
            notify("Mixer Sync: clean failed", error)
            self.status.title = "Clean failed"
            self.show_diagnosis(diagnose([error]) or error)
        self.set_busy(False)
        if pending:
            self.title = PENDING

    def run_check(self):
        """Run `sync.sh --check` (metadata only, a few seconds) and report what's unsynced."""
        result = None
        try:
            p = subprocess.run([str(SYNC), "--check"], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, env=ENV, timeout=300)
            for line in reversed(ANSI.sub("", p.stdout).splitlines()):
                result = CHECK_RESULT.match(line.strip())
                if result:
                    break
            error = None if result else (p.stderr.strip().splitlines() or ["check failed"])[-1]
        except Exception as exc:  # sync.sh missing, timeout, ...
            error = str(exc)

        stamp = time.strftime("%H:%M")
        pending = False
        if not result:
            notify("Mixer Sync", f"Card check failed: {error}")
            self.status.title = "Card check failed"
        else:
            new, nbytes, changed = (int(g) for g in result.groups())
            pending = bool(new or changed)
            parts = []
            if new:
                parts.append(f"{new} new file{'s' * (new != 1)} ({human(nbytes)}) not synced")
            if changed:
                parts.append("1 file differs from its synced copy" if changed == 1
                             else f"{changed} files differ from their synced copies")
            if parts:
                msg = "; ".join(parts)
                notify("Mixer Sync: card check", msg + ("" if not changed else ". See sync.sh --check."))
                self.status.title = f"{msg} ({stamp})"[:80]
            else:
                notify("Mixer Sync: card check", "Everything on the card has been synced")
                self.status.title = f"Card fully synced ✓ ({stamp})"
            self.sync_item.title = f"Sync now ({new} new)" if new else "Sync now"
        self.set_busy(False)
        if pending:
            self.title = PENDING

    def run_sync(self):
        LOG.parent.mkdir(parents=True, exist_ok=True)
        tail, problems = [], []
        try:
            with open(LOG, "w") as log, subprocess.Popen(
                [str(SYNC)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, text=True, env=ENV,
            ) as proc:
                for raw in proc.stdout:
                    line = ANSI.sub("", raw).rstrip()
                    log.write(line + "\n")
                    log.flush()
                    if line.strip():
                        tail.append(line.strip())
                        tail = tail[-30:]
                        if DIAGNOSE_HINT.search(line) and len(problems) < 200:
                            problems.append(line.strip())
                    m = STEP.match(line)
                    if m:
                        self.status.title = f"Step {m.group(1)}: {m.group(2)}"[:60]
                code = proc.wait()
        except Exception as exc:  # e.g. sync.sh missing or not executable
            code, tail = -1, [str(exc)]

        if code == 0:
            # sync.sh summary lines look like "Merged: 3  |  Skipped: 0  |  Errors: 0";
            # report just the leading count for each step.
            parts = []
            for key in ("Merged:", "Trimmed:", "Normalized:"):
                line = next((l for l in reversed(tail) if l.startswith(key)), "")
                if line:
                    parts.append(line.split("|")[0].strip())
            notify("Mixer Sync finished", " · ".join(parts) or "All done")
            self.status.title = "Last sync: OK"
            self.show_diagnosis(None)
            self.sync_item.title = "Sync now"  # whatever the last check found has been copied
        else:
            reason = diagnose(problems or tail)
            self.show_diagnosis(reason or "unknown, see the log")
            notify("Mixer Sync failed", reason or (tail[-1] if tail else f"exit {code}"))
            self.status.title = f"Last sync failed (exit {code})"
        self.set_busy(False)
        if self.sync_item.title != "Sync now":
            # A failed sync leaves the files an earlier check found still unsynced: keep the
            # icon in step with the "Sync now (N new)" label (success resets the label above).
            self.title = PENDING


def hide_dock_icon():
    """Run as a menu-bar-only (accessory) app: no Dock icon, no app-switcher entry."""
    from AppKit import NSApplication, NSApplicationActivationPolicyAccessory
    NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)


if __name__ == "__main__":
    hide_dock_icon()
    MixerSync().run()
