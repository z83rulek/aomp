#!/usr/bin/env python3
"""Test-only stub that mimics the aomenc CLI surface used by aomp.

Reads Y4M from stdin and writes an AV1 IVF using ffmpeg's libaom encoder, so the
full aomp pipeline (pipe, IVF segments, concat, mux, validation) can be exercised
on machines that do not have a real aomenc binary.

Behavior:
  aomenc --y4m - -o out.ivf --ivf [other options ignored]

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
    if "--help" in argv or "-h" in argv:
        print("stub aomenc (test-only): mimics `aomenc --y4m - -o out.ivf --ivf`")
        return 0
    out = None
    stdin_input = False
    fail_pattern = os.environ.get("AOMP_STUB_FAIL", "")

    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-o", "--output-file"):
            i += 1
            out = argv[i]
        elif a.startswith("--output-file="):
            out = a.split("=", 1)[1]
        elif a.startswith("--"):
            pass
        elif a == "-":
            stdin_input = True
        i += 1

    if not stdin_input:
        print("stub aomenc: expected input from stdin ('-')", file=sys.stderr)
        return 2
    if not out:
        print("stub aomenc: missing -o output", file=sys.stderr)
        return 2

    if fail_pattern and fail_pattern in os.path.basename(out):
        data = sys.stdin.buffer.read()
        print(f"stub aomenc: injected failure for {out} "
              f"(consumed {len(data)} bytes)", file=sys.stderr)
        return 3

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "yuv4mpegpipe", "-i", "-",
        "-c:v", "libaom-av1", "-crf", "30", "-cpu-used", "8",
        "-row-mt", "1", "-b:v", "0",
        "-f", "ivf", out,
    ]
    rc = subprocess.call(cmd, stdin=sys.stdin.buffer)
    return rc


if __name__ == "__main__":
    sys.exit(main())
