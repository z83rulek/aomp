"""Final assembly: concat AV1 segments + original audio/subs into a container."""

from __future__ import annotations

import os
from fractions import Fraction

from .util import path_for_concat, run_checked, tail


class MuxError(Exception):
    pass


def _concat_list(manifest, segments_dir):
    lines = []
    for s in manifest["segments"]:
        ivf = s.get("ivf")
        p = os.path.join(segments_dir, ivf) if ivf else None
        if not p or not os.path.exists(p):
            raise MuxError(f"missing encoded segment for index {s['index']}")
        esc = path_for_concat(p).replace("'", "'\\''")
        lines.append(f"file '{esc}'")
    return "\n".join(lines) + "\n"


def mux(cfg, manifest, out, container):
    list_path = os.path.join(cfg.segments_dir, "concat.txt")
    with open(list_path, "w", encoding="utf-8") as f:
        f.write(_concat_list(manifest, cfg.segments_dir))

    cmd = [
        cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-fflags", "+genpts",
        "-f", "concat", "-safe", "0", "-i", list_path,
        "-i", cfg.input,
        "-map", "0:v:0",
        "-map", "1:a?", "-map", "1:s?", "-map", "1:d?",
        "-map_chapters", "1",
        "-map_metadata", "1",
        "-c:v", "copy", "-c:a", "copy", "-c:s", "copy", "-c:d", "copy",
    ]
    if cfg.sar and cfg.sar != Fraction(1, 1):
        dar = float(Fraction(cfg.sar.numerator * cfg.width, cfg.sar.denominator * cfg.height))
        cmd += ["-aspect", f"{dar:.6f}"]
    cmd += ["-r", str(cfg.fps)]
    cmd += ["-f", "matroska" if container == "mkv" else "webm", out]

    log = os.path.join(cfg.logs_dir, "mux.log")
    rc = run_checked(cmd, logfile=log)
    if rc != 0:
        raise MuxError(f"final muxing failed (rc={rc})\n{tail(log)}")
    if not os.path.exists(out) or os.path.getsize(out) == 0:
        raise MuxError("final muxing produced no output file")
