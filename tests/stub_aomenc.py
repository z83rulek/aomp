#!/usr/bin/env python3
"""Test-only stub that mimics the aomenc CLI surface used by aomp.

Reads Y4M or raw planar input from stdin and writes an AV1 IVF using ffmpeg's
libaom encoder, so the full aomp pipeline (pipe, IVF segments, concat, mux,
validation) can be exercised on machines that do not have a real aomenc binary.

Behavior (mirrors real aomenc builds):
  aomenc --y4m - -o out.ivf --ivf [other options ignored]
  aomenc --i420 --width=W --height=H --fps=N/D [--input-bit-depth=D] - \
         -o out.ivf --ivf [other options ignored]
  aomenc - -o out.ivf --ivf          # sniffs YUV4MPEG2 magic on stdin

When AOMP_STUB_NO_Y4M is set, --help does not advertise --y4m and an un-flagged
stdin stream is sniffed (like the real Windows build the user relies on).

Failure injection:
  set AOMP_STUB_FAIL=<substring> ; if the substring appears in the output file
  name, the stub consumes stdin and then exits non-zero (simulating a segment
  that died mid-encode and left a .part file behind).
"""

import os
import subprocess
import sys


def main():
    argv = sys.argv[1:]
    no_y4m = os.environ.get("AOMP_STUB_NO_Y4M", "") not in ("", "0")
    if "--help" in argv:
        print("stub aomenc (test-only): mimics aomenc's CLI")
        if no_y4m:
            print("  --i420 --width=W --height=H --fps=N/D --ivf -o out.ivf -")
            print("  (stdin YUV4MPEG2 is auto-detected)")
        else:
            print("  --y4m --ivf -o out.ivf -")
        return 0

    out = None
    src = None
    width = height = fps = None
    bit_depth = None
    raw_chroma = "420"
    fail_pattern = os.environ.get("AOMP_STUB_FAIL", "")

    explicit_y4m = "--y4m" in argv
    explicit_raw = any(a in argv for a in ("--i420", "--i422", "--i444", "--i400"))

    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-o", "--output-file"):
            i += 1
            out = argv[i]
        elif a.startswith("--output-file="):
            out = a.split("=", 1)[1]
        elif a in ("--i420", "--i422", "--i444", "--i400"):
            raw_chroma = a[3:]
        elif a.startswith("--width="):
            width = a.split("=", 1)[1]
        elif a.startswith("--height="):
            height = a.split("=", 1)[1]
        elif a.startswith("--fps="):
            fps = a.split("=", 1)[1]
        elif a.startswith("--input-bit-depth="):
            bit_depth = a.split("=", 1)[1]
        elif len(a) == 2 and a[0] == "-" and a[1].isalpha() and a not in ("-q", "-D", "-v", "-o"):
            pass  # short option with a space-separated value; value skipped below
        elif a.startswith("--"):
            pass
        elif a == "-":
            src = "-"
        elif src is None and not a.startswith("-"):
            src = a
        i += 1
        if len(a) == 2 and a[0] == "-" and a[1].isalpha() and a not in ("-q", "-D", "-v", "-o"):
            if i < len(argv):
                i += 1  # skip the short option's value

    if src is None:
        print("stub aomenc: expected input from stdin ('-') or a file", file=sys.stderr)
        return 2
    if not out:
        print("stub aomenc: missing -o output", file=sys.stderr)
        return 2

    if fail_pattern and fail_pattern in os.path.basename(out):
        if src == "-":
            data = sys.stdin.buffer.read()
        else:
            data = open(src, "rb").read()
        print(f"stub aomenc: injected failure for {out} "
              f"(consumed {len(data)} bytes)", file=sys.stderr)
        return 3

    if explicit_y4m:
        mode = "y4m"
    elif explicit_raw:
        mode = "raw"
    elif src != "-":
        mode = "sniff"
    elif no_y4m:
        mode = "sniff"
    else:
        mode = "y4m"

    data = None
    if mode == "sniff":
        data = sys.stdin.buffer.read() if src == "-" else open(src, "rb").read()
        if data[:9] == b"YUV4MPEG2":
            mode = "y4m"
        else:
            mode = "raw"
            if width is None or height is None or fps is None:
                print("stub aomenc: cannot sniff input and missing raw geometry",
                      file=sys.stderr)
                return 2
    elif src != "-":
        data = open(src, "rb").read()

    if mode == "y4m":
        in_args = ["-f", "yuv4mpegpipe", "-i", "-"]
    else:
        pix_fmt = f"yuv{raw_chroma}p"
        if bit_depth not in (None, "8"):
            pix_fmt += f"{bit_depth}le"
        in_args = [
            "-f", "rawvideo", "-pix_fmt", pix_fmt,
            "-s", f"{width}x{height}", "-r", fps,
            "-i", "-",
        ]

    ffmpeg_cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        *in_args,
        "-c:v", "libaom-av1", "-crf", "30", "-cpu-used", "8",
        "-row-mt", "1", "-b:v", "0",
        "-f", "ivf", out,
    ]
    if data is not None:
        p = subprocess.Popen(ffmpeg_cmd, stdin=subprocess.PIPE)
        p.communicate(input=data)
        return p.returncode
    return subprocess.call(ffmpeg_cmd, stdin=sys.stdin.buffer)


if __name__ == "__main__":
    sys.exit(main())
