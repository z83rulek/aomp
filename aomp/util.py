"""Small shared helpers. Standard library only."""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
from fractions import Fraction

# libaom's av1/encoder/enc_enums.h: MAX_NUM_THREADS. aomenc rejects larger
# values at encoder init ("g_threads out of range [..MAX_NUM_THREADS]").
AOMENC_MAX_THREADS = 64

# ffprobe's -threads defaults to a single decode thread, so -count_frames on a
# long 1080p input spends minutes of wall time while the rest of the machine
# idles. Probing happens once per input, before any segment worker starts, so
# it may use a generous number of cores; past ~32 the scan levels off and only
# memory use keeps growing.
PROBE_MAX_THREADS = 32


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


def auto_threads(cpu_count, workers):
    """Per-worker aomenc thread count, capped at libaom's MAX_NUM_THREADS.

    The uncapped value is cpu_count // workers so that workers * threads does
    not oversubscribe; on hosts with more than 64 cores that default would be
    rejected by aomenc on every segment, so clamp it here.
    """
    return max(1, min((cpu_count or 1) // max(1, workers), AOMENC_MAX_THREADS))


def probe_threads(cpu_count=None):
    """Decode thread count for ffprobe's frame scan, capped at PROBE_MAX_THREADS.

    ffprobe does not pick a thread count on its own (-threads defaults to 1),
    which makes the authoritative frame count the dominant startup cost: ~273s
    for a 907s 1080p H.264 file versus ~15s with 32 threads on a 128-core host.
    The value only changes speed, never the resulting frame count.
    """
    if cpu_count is None:
        cpu_count = os.cpu_count() or 1
    return max(1, min(int(cpu_count), PROBE_MAX_THREADS))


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
