"""Small shared helpers. Standard library only."""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
from fractions import Fraction


def run_capture(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.returncode, p.stdout, p.stderr


def run_checked(cmd, logfile=None):
    if logfile:
        with open(logfile, "wb") as f:
            p = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT)
    else:
        p = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return p.returncode


def sha256_file(path, chunksize=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunksize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def tail(path, n=60, maxbytes=2_000_000):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - maxbytes))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return "<no log>"
    lines = data.splitlines()
    return "\n".join(lines[-n:])


def kill_procs(procs):
    for p in procs:
        if p is None or p.poll() is not None:
            continue
        try:
            if os.name == "posix":
                os.killpg(os.getpgid(p.pid), signal.SIGKILL)
            else:
                subprocess.run(
                    ["taskkill", "/PID", str(p.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except (ProcessLookupError, PermissionError, OSError):
            pass


def atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(tmp, path)


def path_for_concat(p):
    return os.path.abspath(p).replace(os.sep, "/")


def parse_fraction(s):
    if not s:
        return None
    try:
        return Fraction(s)
    except (ValueError, ZeroDivisionError):
        return None


def human_duration(sec):
    sec = max(0, int(sec))
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def ffmpeg_supports_libopus(ffmpeg):
    """Check whether this ffmpeg build has the libopus encoder (for audio remux)."""
    try:
        rc, out, err = run_capture([ffmpeg, "-hide_banner", "-encoders"])
    except OSError:
        return False
    text = (out or b"") + (err or b"")
    return b"libopus" in text


def aomenc_supports_y4m(aomenc):
    """Probe whether this aomenc build still advertises a --y4m flag.

    Modern libaom (>= v1.0.0) removed --y4m entirely; Y4M input is auto-detected
    from the YUV4MPEG2 magic bytes (stdin and file alike), so aomp always feeds
    Y4M. The flag only matters to pass --y4m explicitly on older builds. Assume
    y4m support on probe failure so unknown builds keep the common behaviour.
    """
    try:
        rc, out, err = run_capture([aomenc, "--help"])
    except OSError:
        return True
    text = (out or b"") + (err or b"")
    return b"--y4m" in text
