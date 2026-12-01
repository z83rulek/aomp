#!/usr/bin/env python3
"""End-to-end tests for aomp using a stub aomenc (ffmpeg libaom).

Run from the repository root:
    python tests/run_tests.py
Requires ffmpeg/ffprobe on PATH.
"""

import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
STUB_PY = os.path.join(ROOT, "tests", "stub_aomenc.py")
FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"

FAILURES = []


def make_aomenc_stub():
    if os.name == "nt":
        path = os.path.join(ROOT, "tests", "aomenc-stub.cmd")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f'@echo off\n@"{sys.executable}" "{STUB_PY}" %*\n')
        return path
    path = os.path.join(ROOT, "tests", "aomenc-stub")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f'#!/bin/sh\nexec "{sys.executable}" "{STUB_PY}" "$@"\n')
    os.chmod(path, 0o755)
    return path


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def aomp(args, extra_env=None):
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    return run(
        [sys.executable, "-m", "aomp", "--quiet", *args],
        cwd=ROOT,
        env=env,
    )


def make_input(path):
    meta = os.path.join(os.path.dirname(path), "meta.txt")
    with open(meta, "w", encoding="utf-8") as f:
        f.write(
            ";FFMETADATA1\n"
            "title=Test Movie\n"
            "[CHAPTER]\n"
            "TIMEBASE=1/1000\n"
            "START=0\n"
            "END=5000\n"
            "title=Chapter 1\n"
            "[CHAPTER]\n"
            "TIMEBASE=1/1000\n"
            "START=5000\n"
            "END=12000\n"
            "title=Chapter 2\n"
        )
    subs = os.path.join(os.path.dirname(path), "subs.srt")
    with open(subs, "w", encoding="utf-8") as f:
        f.write(
            "1\n00:00:01,000 --> 00:00:03,000\nhello\n\n"
            "2\n00:00:05,000 --> 00:00:07,000\nworld\n\n"
        )
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-f", "srt", "-i", subs,
        "-t", "12",
        "-map", "0:v", "-map", "1:a", "-map", "2:s",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        "-c:s", "srt",
        "-y", os.path.join(os.path.dirname(path), "base.mkv"),
    ]
    r = run(cmd)
    assert r.returncode == 0, r.stderr
    r = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "ffmetadata", "-i", meta,
             "-i", os.path.join(os.path.dirname(path), "base.mkv"),
             "-map", "1", "-c", "copy", "-map_metadata", "0", path])
    assert r.returncode == 0, r.stderr


def probe(path, select="v:0", extra=None):
    cmd = [FFPROBE, "-v", "error", "-select_streams", select, "-count_frames",
           "-show_entries", "stream=nb_read_frames,codec_name,avg_frame_rate,sample_rate,channels,sample_aspect_ratio",
           "-of", "default=nw=1", path]
    if extra:
        cmd = cmd[:-1] + extra + [path]
    r = run(cmd)
    return r.stdout.strip()


def ivf_mtimes(work, manifest):
    out = {}
    for s in manifest["segments"]:
        ivf = s.get("ivf")
        p = os.path.join(work, "segments", ivf) if ivf else None
        out[s["index"]] = os.path.getmtime(p) if p and os.path.exists(p) else None
    return out


def check(name, cond, detail=""):
    tag = "PASS" if cond else "FAIL"
    print(f"  [{tag}] {name} {detail}")
    if not cond:
        FAILURES.append(name)


def manifest_of(workdir):
    with open(os.path.join(workdir, "manifest.json"), encoding="utf-8") as f:
        return json.load(f)


def read_argv_log(path):
    """Argv lines recorded by the stub (AOMP_STUB_ARGV_LOG)."""
    if not os.path.exists(path):
        return []
    argvs = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                argvs.append(json.loads(line))
    return argvs


def test_basic_flow(tmp):
    inp = os.path.join(tmp, "in.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out.mkv")
    work = os.path.join(tmp, "out.work")
    r = aomp([
        "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
        "-o", out, "--workers", "2", "--segment-duration", "4",
        inp,
    ])
    check("basic_flow_rc", r.returncode == 0, f"rc={r.returncode}\n{r.stderr[-2000:]}")
    if r.returncode == 0:
        frames = probe(out).splitlines()
        check("basic_flow_frames", "nb_read_frames=288" in "\n".join(frames),
              "\n".join(frames))
        check("basic_flow_codec", "codec_name=av1" in "\n".join(frames))
        check("basic_flow_fps", "avg_frame_rate=24/1" in "\n".join(frames))
        audio = probe(out, "a:0").splitlines()
        check("basic_flow_audio", "codec_name=opus" in "\n".join(audio)
              and "sample_rate=48000" in "\n".join(audio), "\n".join(audio))
        subs = probe(out, "s").splitlines()
        check("basic_flow_subs", bool(subs), "\n".join(subs))
        chapters = run([FFPROBE, "-v", "error", "-show_chapters",
                        "-of", "default=nw=1", out]).stdout
        check("basic_flow_chapters", "Chapter" in chapters or "chapter" in chapters)
        title = run([FFPROBE, "-v", "error", "-show_entries", "format_tags=title",
                     "-of", "default=nw=1", out]).stdout
        check("basic_flow_title", "Test Movie" in title, title.strip())
    check("basic_flow_cleanup", not os.path.exists(work),
          "workdir should be removed after success")


def test_workers_one(tmp):
    inp = os.path.join(tmp, "in2.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out2.mkv")
    r = aomp([
        "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
        "-o", out, "--workers", "1", "--segment-frames", "96", inp,
    ])
    check("workers1_rc", r.returncode == 0, r.stderr[-1000:])
    if r.returncode == 0:
        frames = probe(out).splitlines()
        check("workers1_frames", "nb_read_frames=288" in "\n".join(frames))


def test_single_segment(tmp):
    inp = os.path.join(tmp, "in3.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out3.mkv")
    r = aomp([
        "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
        "-o", out, "--workers", "2", "--segment-frames", "288", inp,
    ])
    check("single_segment_rc", r.returncode == 0, r.stderr[-1000:])


def test_resume_skips_done(tmp):
    inp = os.path.join(tmp, "in4.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out4.mkv")
    base = [
        "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
        "-o", out, "--workers", "1", "--segment-frames", "96", "--keep-temp", inp,
    ]
    r = aomp(base)
    check("resume_run1_rc", r.returncode == 0, r.stderr[-1000:])
    work = os.path.splitext(out)[0] + ".work"
    m1 = manifest_of(work)
    m1m = ivf_mtimes(work, m1)
    all_done = all(s["status"] == "done" for s in m1["segments"])
    check("resume_run1_all_done", all_done)
    if all_done:
        target = os.path.join(work, "segments", m1["segments"][1]["ivf"])
        os.remove(target)
        r2 = aomp(base)
        check("resume_run2_rc", r2.returncode == 0, r2.stderr[-1000:])
        m2 = manifest_of(work)
        m2m = ivf_mtimes(work, m2)
        reencoded = [i for i in m1m if m1m[i] is not None and m2m.get(i) is not None
                     and abs(m2m[i] - m1m[i]) > 0.01]
        check("resume_only_one_reencoded", reencoded == [1], str(reencoded))


def test_failure_then_resume(tmp):
    inp = os.path.join(tmp, "in5.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out5.mkv")
    base = [
        "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
        "-o", out, "--workers", "1", "--segment-frames", "96", "--keep-temp", inp,
    ]
    r = aomp(base, extra_env={"AOMP_STUB_FAIL": "seg_000002"})
    check("fail_rc_nonzero", r.returncode != 0, f"rc={r.returncode}")
    work = os.path.splitext(out)[0] + ".work"
    m1 = manifest_of(work)
    statuses = {s["index"]: s["status"] for s in m1["segments"]}
    check("fail_marks_segment", statuses.get(2) == "failed", str(statuses))
    check("fail_keeps_others", statuses.get(0) == "done" and statuses.get(1) == "done",
          str(statuses))
    r2 = aomp(base)
    check("resume_after_fail_rc", r2.returncode == 0, r2.stderr[-1000:])
    m2 = manifest_of(work)
    check("resume_after_fail_all_done",
          all(s["status"] == "done" for s in m2["segments"]),
          str({s["index"]: s["status"] for s in m2["segments"]}))
    m1m = ivf_mtimes(work, m1)
    m2m = ivf_mtimes(work, m2)
    reencoded = [i for i in m1m if m2m.get(i) is not None
                 and (m1m[i] is None or abs(m2m[i] - m1m[i]) > 0.01)]
    check("resume_after_fail_only_failed", reencoded == [2], str(reencoded))


def test_keep_temp(tmp):
    inp = os.path.join(tmp, "in6.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out6.mkv")
    r = aomp([
        "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
        "-o", out, "--segment-frames", "288", "--keep-temp", inp,
    ])
    check("keep_temp_rc", r.returncode == 0, r.stderr[-1000:])
    work = os.path.splitext(out)[0] + ".work"
    check("keep_temp_workdir_exists", os.path.isdir(work))
    check("keep_temp_segments", len(os.listdir(os.path.join(work, "segments"))) >= 1)


def test_check_env(tmp):
    r = aomp(["--check-env", "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB])
    check("check_env_rc", r.returncode == 0, r.stderr)
    check("check_env_reports_aomenc", "[ok] aomenc" in r.stdout, r.stdout)
    rel = os.path.relpath(STUB, ROOT)
    r = aomp(["--check-env", "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", rel])
    check("check_env_relative_path", r.returncode == 0, f"{rel}\n{r.stdout}{r.stderr}")


def test_help(tmp):
    r = run([sys.executable, "-m", "aomp", "--help"], cwd=ROOT)
    check("help_rc", r.returncode == 0)
    check("help_mentions_options",
          "--aomenc-args" in r.stdout and "--workers" in r.stdout and "--segment-duration" in r.stdout)


def test_args_validation(tmp):
    inp = os.path.join(tmp, "in7.mkv")
    make_input(inp)
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "--aomenc-args", "-o", inp])
    check("forbidden_o_rejected", r.returncode == 2, f"rc={r.returncode}")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "--aomenc-args", "--passes=3", inp])
    check("threepass_rejected", r.returncode == 2, f"rc={r.returncode}")


def test_twopass_shortopts(tmp):
    """2-pass plus short options (-b/-p/-t/-w/-h) must be accepted and work.

    2-pass needs re-readable input, so this uses --aomenc-input file explicitly
    (the platform default is a pipe on Linux)."""
    inp = os.path.join(tmp, "in13.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out13.mkv")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--segment-frames", "96", "--aomenc-input", "file",
              "--aomenc-args",
              "-w 320 -h 180 -t 2 -b 8 -p 2 --cpu-used=8 --end-usage=q --cq-level=40 "
              "--lag-in-frames=32 --enable-fwd-kf=1 --quant-b-adapt=1 "
              "--webm",
              inp])
    check("twopass_rc", r.returncode == 0, r.stderr[-1500:])
    check("twopass_webm_warn", "ignoring it" in r.stderr or "ignoring it" in r.stdout,
          r.stderr[-300:] + r.stdout[-300:])
    if r.returncode == 0:
        frames = probe(out).splitlines()
        check("twopass_frames", "nb_read_frames=288" in "\n".join(frames),
              "\n".join(frames))


def ivf_write(path, payloads):
    with open(path, "wb") as f:
        f.write(b"DKIF" + (0).to_bytes(2, "little") + (32).to_bytes(2, "little")
                + b"AV01" + (320).to_bytes(2, "little") + (180).to_bytes(2, "little")
                + (0).to_bytes(16, "little"))
        for i, p in enumerate(payloads):
            f.write(len(p).to_bytes(4, "little"))
            f.write((i * 1000).to_bytes(8, "little"))
            f.write(p)


def test_ivf_frame_count_unit(tmp):
    """ivf_frame_count must count records (4-byte size + 8-byte timestamp +
    payload) and never trust the byte size: an aomenc pass that read no frames
    leaves only the 32-byte header."""
    from aomp.encode import ivf_frame_count

    p = os.path.join(tmp, "unit.ivf")
    ivf_write(p, [b"\x12" * 10, b"\x34" * 7, b"\x56" * 3])
    check("ivf_count_records", ivf_frame_count(p) == 3, str(ivf_frame_count(p)))
    ivf_write(p, [])
    check("ivf_count_empty_header", ivf_frame_count(p) == 0, str(ivf_frame_count(p)))
    with open(p, "r+b") as f:
        f.seek(0)
        f.write(b"JUNK")
    check("ivf_count_non_ivf", ivf_frame_count(p) == -1, str(ivf_frame_count(p)))
    with open(p, "wb") as f:
        f.write(b"DKIF")
    check("ivf_count_truncated", ivf_frame_count(p) == -1, str(ivf_frame_count(p)))


def test_empty_ivf_segment_fails(tmp):
    """aomenc exiting 0 with only a 32-byte IVF header must fail the segment
    instead of delivering an undecodable output."""
    inp = os.path.join(tmp, "in16.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out16.mkv")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--workers", "1", "--segment-frames", "96",
              "--max-retries", "0", "--keep-temp", inp],
             extra_env={"AOMP_STUB_EMPTY_IVF": "1"})
    check("empty_ivf_rc", r.returncode == 1, f"rc={r.returncode}")
    check("empty_ivf_msg", "0 frame(s), expected 96" in r.stderr, r.stderr[-600:])
    work = os.path.splitext(out)[0] + ".work"
    m = manifest_of(work)
    statuses = {s["index"]: s["status"] for s in m["segments"]}
    check("empty_ivf_all_failed", all(v == "failed" for v in statuses.values()),
          str(statuses))
    leftover = [f for f in os.listdir(os.path.join(work, "segments"))
                if f.endswith(".ivf")]
    check("empty_ivf_no_segment_delivered", leftover == [], str(leftover))
    check("empty_ivf_no_output", not os.path.exists(out))


def test_pass_count_always_explicit(tmp):
    """The aomenc pass count must always be stated (aomenc's own default is 2,
    which silently produces an empty segment on a one-shot pipe), and an
    explicit user -p/--passes must win without duplicating the option."""
    inp = os.path.join(tmp, "in17.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out17.mkv")
    log = os.path.join(tmp, "argv17.log")

    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--segment-frames", "288", inp],
             extra_env={"AOMP_STUB_ARGV_LOG": log})
    check("pass_default_rc", r.returncode == 0, r.stderr[-1000:])
    argvs = read_argv_log(log)
    check("pass_default_counted", bool(argvs), "no stub invocations logged")
    check("pass_default_explicit_1",
          argvs and all(a.count("--passes=1") == 1 and not any(
              t in ("-p", "--passes") for t in a) for a in argvs),
          str(argvs[:2]))

    out2 = os.path.join(tmp, "out17b.mkv")
    log2 = os.path.join(tmp, "argv17b.log")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out2, "--segment-frames", "96", "--aomenc-input", "file",
              "--aomenc-args", "-p 2", inp],
             extra_env={"AOMP_STUB_ARGV_LOG": log2})
    check("pass_user_rc", r.returncode == 0, r.stderr[-1000:])
    argvs = read_argv_log(log2)
    check("pass_user_not_duplicated",
          argvs and all(a.count("-p") == 1 and not any(
              t.startswith("--passes=") for t in a) for a in argvs),
          str(argvs[:2]))
    check("pass_user_fpf_per_segment",
          argvs and all(any(t.startswith("--fpf=") for t in a) for a in argvs),
          str(argvs[:2]))
    fpfs = [t for a in argvs for t in a if t.startswith("--fpf=")]
    check("pass_user_segments_distinct_fpf",
          len(argvs) >= 2 and len(set(fpfs)) == len(fpfs), str(fpfs))


def test_pipe_twopass_rejected(tmp):
    """2-pass over a one-shot pipe is invalid; fail fast (exit 2) and point at
    --aomenc-input file instead of encoding empty segments."""
    inp = os.path.join(tmp, "in18.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out18.mkv")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--segment-frames", "96", "--aomenc-input", "y4m",
              "--aomenc-args", "-p 2", inp])
    check("pipe_twopass_rc", r.returncode == 2, f"rc={r.returncode}")
    check("pipe_twopass_msg", "--aomenc-input file" in r.stderr, r.stderr[-600:])
    check("pipe_twopass_no_workdir", not os.path.exists(os.path.splitext(out)[0] + ".work"))


def test_thread_limits(tmp):
    """Auto threads must be clamped to libaom's MAX_NUM_THREADS, and an explicit
    over-limit value must fail at startup (exit 2), not once per segment."""
    from aomp.util import AOMENC_MAX_THREADS, auto_threads

    check("aomenc_max_threads", AOMENC_MAX_THREADS == 64, str(AOMENC_MAX_THREADS))
    check("auto_threads_128c_1w", auto_threads(128, 1) == 64, str(auto_threads(128, 1)))
    check("auto_threads_128c_2w", auto_threads(128, 2) == 64, str(auto_threads(128, 2)))
    check("auto_threads_128c_8w", auto_threads(128, 8) == 16, str(auto_threads(128, 8)))
    check("auto_threads_small", auto_threads(8, 1) == 8, str(auto_threads(8, 1)))
    check("auto_threads_min_one", auto_threads(1, 4) == 1, str(auto_threads(1, 4)))
    check("auto_threads_none", auto_threads(None, 1) == 1, str(auto_threads(None, 1)))

    inp = os.path.join(tmp, "in19.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out19.mkv")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--threads", "128", inp])
    check("threads_128_rejected", r.returncode == 2, f"rc={r.returncode} {r.stderr[-300:]}")
    check("threads_128_msg", "MAX_NUM_THREADS" in r.stderr, r.stderr[-300:])
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--aomenc-args", "--threads=128", inp])
    check("args_threads_128_rejected", r.returncode == 2,
          f"rc={r.returncode} {r.stderr[-300:]}")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--threads", "-1", inp])
    check("threads_negative_rejected", r.returncode == 2, f"rc={r.returncode}")

    log = os.path.join(tmp, "argv19.log")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--segment-frames", "288", inp],
             extra_env={"AOMP_STUB_ARGV_LOG": log})
    check("auto_threads_rc", r.returncode == 0, r.stderr[-1000:])
    argvs = read_argv_log(log)
    vals = [int(t.split("=", 1)[1]) for a in argvs for t in a if t.startswith("--threads=")]
    check("auto_threads_within_limit",
          bool(vals) and all(1 <= v <= 64 for v in vals), str(vals))


def test_probe_threads(tmp):
    """ffprobe decodes with a single thread by default, so the frame scan must
    ask for more (capped) without changing the count it reports."""
    import aomp.media as media
    from aomp.util import PROBE_MAX_THREADS, probe_threads

    check("probe_max_threads", PROBE_MAX_THREADS == 32, str(PROBE_MAX_THREADS))
    check("probe_threads_128c", probe_threads(128) == 32, str(probe_threads(128)))
    check("probe_threads_2c", probe_threads(2) == 2, str(probe_threads(2)))
    check("probe_threads_1c", probe_threads(1) == 1, str(probe_threads(1)))
    check("probe_threads_degenerate",
          probe_threads(0) == 1 and 1 <= probe_threads(None) <= PROBE_MAX_THREADS,
          f"{probe_threads(0)} {probe_threads(None)}")

    cmds = []
    real = media.run_capture

    def fake(cmd):
        cmds.append(list(cmd))
        if any("frame=pts_time" in t for t in cmd):
            body = {"streams": [{"nb_read_frames": "48"}],
                    "frames": [{"pts_time": "0.000000"},
                               {"pts_time": "0.041667"},
                               {"pts_time": "0.083333"}]}
            return 0, json.dumps(body).encode(), b""
        return 0, b"48\n", b""

    media.run_capture = fake
    try:
        counted = media.count_frames("ffprobe", "in.mkv")
        analysed, vfr = media.analyze_frames("ffprobe", "in.mkv")
    finally:
        media.run_capture = real
    check("probe_count_frames_value", counted == 48, str(counted))
    check("probe_analyze_value", analysed == 48 and vfr is False, f"{analysed} {vfr}")

    seen = []
    for cmd in cmds:
        if "-count_frames" not in cmd or "-threads" not in cmd:
            continue
        seen.append(int(cmd[cmd.index("-threads") + 1]))
    check("probe_cmd_sets_threads_both_passes", len(seen) == 2, str(seen))
    check("probe_cmd_threads_in_range",
          bool(seen) and all(1 <= v <= PROBE_MAX_THREADS for v in seen), str(seen))

    # MPEG-TS exposes its stream under programs[] as well as streams[], so
    # ffprobe prints the same count twice; identical repeats are fine, a
    # conflict is a hard error rather than a silently wrong frame count.
    media.run_capture = lambda cmd: (0, b"48\n48\n", b"")
    try:
        deduped = media.count_frames("ffprobe", "in.ts")
    finally:
        media.run_capture = real
    check("probe_count_frames_accepts_program_duplicate", deduped == 48, str(deduped))

    media.run_capture = lambda cmd: (0, b"48\n47\n", b"")
    try:
        media.count_frames("ffprobe", "in.ts")
        conflict = "no error"
    except media.MediaError:
        conflict = "MediaError"
    finally:
        media.run_capture = real
    check("probe_count_frames_rejects_conflict", conflict == "MediaError", conflict)


def test_progress_block(tmp):
    """The progress block must stay at LINES lines (the TTY rewind depends on it)
    and must not list every running segment - with 64 workers that line is long
    enough to wreck the log."""
    from aomp.progress import LINES, Progress

    p = Progress(enabled=False)
    state = {"total": 120, "done": 40, "failed": 0, "pending": 58,
             "frames_done": 480000, "total_frames": 1440000, "elapsed": 600.0,
             "running": {i: i for i in range(35, 99)}}
    text = p._format(state)
    lines = text.splitlines()
    check("progress_line_count", len(lines) == LINES, f"{len(lines)} lines != LINES {LINES}")
    check("progress_no_active_line", "active" not in text.lower(), text.replace("\n", " | "))
    check("progress_running_count", "Running: 64" in text, text.replace("\n", " | "))
    check("progress_ends_with_newline", text.endswith("\n"), repr(text[-20:]))


def test_mux_two_pass(tmp):
    """Subtitles must be attached in a second pass: mixing sparse PGS packets
    into the video/audio interleave scrambles the cluster order and seeking
    into that range plays video without audio (measured on S2 material)."""
    import aomp.mux as muxmod
    from fractions import Fraction

    segs = os.path.join(tmp, "mux_segs")
    os.makedirs(segs, exist_ok=True)
    logs = os.path.join(tmp, "mux_logs")
    os.makedirs(logs, exist_ok=True)
    ivf = os.path.join(segs, "seg_000000.ivf")
    open(ivf, "wb").write(b"DKIF" + b"\0" * 60)

    class Cfg:
        ffmpeg = FFMPEG
        ffprobe = FFPROBE
        input = os.path.join(tmp, "mux_src.mkv")
        segments_dir = segs
        logs_dir = logs
        audio_bitrate = None
        sar = None
        width = 320
        height = 180
        fps = Fraction(24, 1)

    manifest = {
        "segments": [{"index": 0, "ivf": "seg_000000.ivf"}],
        "media": {"audio": [], "subtitle_count": 1},
    }

    calls = []
    real_run = muxmod.run_checked
    real_starts = muxmod.stream_start_times

    def fake_run(cmd, logfile=None):
        calls.append(list(cmd))
        path = cmd[-1]
        if path.endswith(".mkv"):
            open(path, "wb").write(b"\x1aE\xdf\xa3fake")
        return 0

    try:
        muxmod.run_checked = fake_run
        muxmod.stream_start_times = lambda ffprobe, path: (4200.0, 4200.083411)
        out = os.path.join(tmp, "mux_out.mkv")
        muxmod.mux(Cfg(), manifest, out, "mkv")
    finally:
        muxmod.run_checked = real_run
        muxmod.stream_start_times = real_starts

    check("mux_two_passes", len(calls) == 2, str(len(calls)))
    step1, step2 = calls[0], calls[1]
    check("mux_step1_skips_subs", "1:s?" not in step1, " ".join(step1[-6:]))
    check("mux_step1_is_matroska", step1[-3:-1] == ["-f", "matroska"], " ".join(step1[-4:]))
    check("mux_step2_adds_subs", "1:s?" in step2, " ".join(step2[-8:]))
    check("mux_step2_copies", "-c" in step2 and "copy" in step2, " ".join(step2[-8:]))
    idx = step2.index("-itsoffset") if "-itsoffset" in step2 else -1
    check("mux_step2_shifts_subs",
          idx >= 0 and abs(float(step2[idx + 1]) - 0.083411) < 1e-6,
          step2[idx:idx + 2] if idx >= 0 else "no -itsoffset")
    check("mux_step1_removed",
          not os.path.exists(os.path.join(segs, "mux_video_audio.mkv")), "left over")

    # A failing second pass must leave the intermediate behind (the work
    # directory is kept on failure, and mux_step2.log refers to that file).
    def fail_second(cmd, logfile=None):
        calls.append(list(cmd))
        if len(calls) == 2:
            return 1
        open(cmd[-1], "wb").write(b"\x1aE\xdf\xa3fake")
        return 0

    calls.clear()
    try:
        muxmod.run_checked = fail_second
        muxmod.stream_start_times = lambda ffprobe, path: (4200.0, 4200.083411)
        try:
            muxmod.mux(Cfg(), manifest, os.path.join(tmp, "mux_fail.mkv"), "mkv")
            raised = False
        except muxmod.MuxError:
            raised = True
    finally:
        muxmod.run_checked = real_run
        muxmod.stream_start_times = real_starts
    check("mux_step2_failure_raises", raised, "no MuxError")
    check("mux_step1_kept_on_failure",
          os.path.exists(os.path.join(segs, "mux_video_audio.mkv")), "intermediate gone")
    try:
        os.remove(os.path.join(segs, "mux_video_audio.mkv"))
    except OSError:
        pass

    # No subtitle stream -> single pass, no extra work.
    calls.clear()
    try:
        muxmod.run_checked = fake_run
        muxmod.stream_start_times = lambda ffprobe, path: (4200.0, None)
        muxmod.mux(Cfg(), {"segments": manifest["segments"],
                           "media": {"audio": [], "subtitle_count": 0}},
                   os.path.join(tmp, "mux_out2.mkv"), "mkv")
    finally:
        muxmod.run_checked = real_run
        muxmod.stream_start_times = real_starts
    check("mux_single_pass_without_subs", len(calls) == 1, str(len(calls)))


def test_verify_duration_tolerance(tmp):
    """The container duration is the end of the longest track (usually audio),
    so it must not be compared against the video-only span with a 1.5-frame
    tolerance: a few tens of ms of audio priming/padding used to fail a
    perfectly good mux (measured 67 ms on a synthetic 8 s clip)."""
    import aomp.verify as verify
    from fractions import Fraction

    src = os.path.join(tmp, "dur_in.mkv")
    r = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-t", "8", "-i", "testsrc2=size=320x180:rate=24",
             "-f", "lavfi", "-t", "8.15", "-i", "sine=frequency=440:sample_rate=48000",
             "-map", "0:v", "-map", "1:a",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", src])
    assert r.returncode == 0, r.stderr
    dur = float(run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                     "-of", "default=nw=1:nk=1", src]).stdout.strip() or 0)
    check("verify_duration_setup", dur > 8.10, f"container {dur:.3f}s")

    class Media:
        width = 320
        height = 180
        fps = Fraction(24, 1)
        frame_count = 192
        audio = []
        duration = dur

    class Cfg:
        ffprobe = FFPROBE
        ffmpeg = FFMPEG

    report = verify.verify_output(Cfg(), Media(), src, "mkv")
    checks = {c["name"]: c for c in report["checks"]}
    d = checks.get("duration")
    check("verify_duration_accepts_audio_padding", bool(d and d["ok"]),
          d["detail"] if d else "no duration check")
    check("verify_duration_detail_shows_both",
          bool(d) and "video" in d["detail"], d["detail"] if d else "")
    check("verify_frame_count_still_enforced",
          "decode_and_frame_count" in checks, str(sorted(checks)))


def test_reconcile_rejects_empty_segment(tmp):
    """A 'done' segment whose IVF holds no frames (e.g. left behind by an old
    aomenc 2-pass-on-pipe run) must be re-encoded on resume, never reused."""
    sys.path.insert(0, os.path.join(ROOT, "tests"))
    import stub_aomenc
    from aomp.util import sha256_file

    inp = os.path.join(tmp, "in20.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out20.mkv")
    base = ["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
            "-o", out, "--workers", "1", "--segment-frames", "96",
            "--keep-temp", inp]
    r = aomp(base)
    check("reconcile_run1_rc", r.returncode == 0, r.stderr[-1000:])
    work = os.path.splitext(out)[0] + ".work"
    m1 = manifest_of(work)
    m1m = ivf_mtimes(work, m1)
    seg = m1["segments"][1]
    p = os.path.join(work, "segments", seg["ivf"])
    with open(p, "wb") as f:
        f.write(stub_aomenc.empty_ivf_header(320, 180))
    seg["size"] = os.path.getsize(p)
    seg["sha256"] = sha256_file(p)
    with open(os.path.join(work, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(m1, f)

    r2 = aomp(base)
    check("reconcile_run2_rc", r2.returncode == 0, r2.stderr[-1000:])
    check("reconcile_warns", "re-encode" in r2.stdout + r2.stderr,
          (r2.stdout + r2.stderr)[-400:])
    m2 = manifest_of(work)
    m2m = ivf_mtimes(work, m2)
    reencoded = [i for i in m1m if m2m.get(i) is not None
                 and (m1m[i] is None or abs(m2m[i] - m1m[i]) > 0.01)]
    check("reconcile_only_empty_reencoded", reencoded == [1], str(reencoded))
    if r2.returncode == 0:
        frames = probe(out).splitlines()
        check("reconcile_frames", "nb_read_frames=288" in "\n".join(frames),
              "\n".join(frames))


def test_input_change_invalidates(tmp):
    inp = os.path.join(tmp, "in8.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out8.mkv")
    base = [
        "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
        "-o", out, "--segment-frames", "96", inp,
    ]
    r = aomp(base)
    check("input_change_run1", r.returncode == 0, r.stderr[-1000:])
    with open(inp, "ab") as f:
        f.write(b"\x00")
    r2 = aomp(base)
    check("input_change_run2", r2.returncode == 0, r2.stderr[-1000:])
    if r2.returncode == 0:
        frames = probe(out).splitlines()
        check("input_change_reencoded", "nb_read_frames=288" in "\n".join(frames))


def make_vfr_input(path):
    r = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30",
             "-vf", "select='not(eq(mod(n,3),0))'",
             "-fps_mode", "vfr", "-c:v", "libx264", "-preset", "ultrafast",
             "-t", "4", path])
    assert r.returncode == 0, r.stderr


def test_vfr_rejected_and_convert(tmp):
    inp = os.path.join(tmp, "in9.mkv")
    make_vfr_input(inp)
    out = os.path.join(tmp, "out9.mkv")
    base = ["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
            "-o", out, inp]
    r = aomp(base)
    check("vfr_rejected", r.returncode == 2, f"rc={r.returncode}")
    check("vfr_rejected_msg", "variable frame rate" in r.stderr, r.stderr[-300:])
    r2 = aomp(base + ["--allow-cfr-convert"])
    check("vfr_convert_rc", r2.returncode == 0, r2.stderr[-1000:])
    if r2.returncode == 0:
        frames = probe(out).splitlines()
        check("vfr_convert_frames", "nb_read_frames=80" in "\n".join(frames),
              "\n".join(frames))


def test_sar_preserved(tmp):
    sar = os.path.join(tmp, "sar_src.mkv")
    r = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
             "-t", "2", "-vf", "scale=320:180,setsar=4/3",
             "-c:v", "libx264", "-preset", "ultrafast", "-an", sar])
    assert r.returncode == 0, r.stderr
    out = os.path.join(tmp, "sar_out.mkv")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--segment-frames", "24", sar])
    check("sar_rc", r.returncode == 0, r.stderr[-1000:])
    if r.returncode == 0:
        sar_out = run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                       "-show_entries", "stream=sample_aspect_ratio",
                       "-of", "default=nw=1", out]).stdout.strip()
        check("sar_value", sar_out == "sample_aspect_ratio=4:3", sar_out)


def test_aomenc_args_passthrough(tmp):
    inp = os.path.join(tmp, "in10.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out10.mkv")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--segment-frames", "288",
              "--aomenc-args", "--cpu-used=6 --end-usage=q --cq-level=30",
              "-a", "--foo bar",
              "-a", "--verbose=2",
              inp])
    check("args_passthrough_rc", r.returncode == 0, r.stderr[-1500:])


def test_raw_input_mode(tmp):
    """--aomenc-input raw forces raw planar pipe on a build without --y4m."""
    inp = os.path.join(tmp, "in11.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out11.mkv")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--segment-frames", "96",
              "--aomenc-input", "raw", inp],
             extra_env={"AOMP_STUB_NO_Y4M": "1"})
    check("raw_mode_rc", r.returncode == 0, r.stderr[-1500:])
    if r.returncode == 0:
        frames = probe(out).splitlines()
        check("raw_mode_frames", "nb_read_frames=288" in "\n".join(frames),
              "\n".join(frames))
        check("raw_mode_codec", "codec_name=av1" in "\n".join(frames))
        audio = probe(out, "a:0").splitlines()
        check("raw_mode_audio", "sample_rate=48000" in "\n".join(audio))


def test_auto_input_platform_default(tmp):
    """auto + a build without --y4m: Windows defaults to per-segment file input
    (good-quality aomenc crashes on stdin there), other platforms to
    Y4M-via-stdin (magic auto-detection)."""
    inp = os.path.join(tmp, "in_auto.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out_auto.mkv")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--segment-frames", "96", "--keep-temp", inp],
             extra_env={"AOMP_STUB_NO_Y4M": "1"})
    check("auto_platform_rc", r.returncode == 0, r.stderr[-1500:])
    if r.returncode == 0:
        frames = probe(out).splitlines()
        check("auto_platform_frames", "nb_read_frames=288" in "\n".join(frames),
              "\n".join(frames))
        enc = manifest_of(os.path.splitext(out)[0] + ".work")["encode"]
        if os.name == "nt":
            check("auto_windows_file_input",
                  enc.get("file_input") is True and enc.get("y4m") is True,
                  str(enc))
        else:
            check("auto_linux_stdin_y4m",
                  enc.get("file_input") is False and enc.get("y4m") is True,
                  str(enc))


def test_forced_y4m_sniffing(tmp):
    """--aomenc-input y4m must pipe Y4M (no --y4m flag) on sniffing builds."""
    inp = os.path.join(tmp, "in12.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out12.mkv")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--segment-frames", "96",
              "--aomenc-input", "y4m", inp],
             extra_env={"AOMP_STUB_NO_Y4M": "1"})
    check("y4m_sniff_rc", r.returncode == 0, r.stderr[-1500:])
    if r.returncode == 0:
        frames = probe(out).splitlines()
        check("y4m_sniff_frames", "nb_read_frames=288" in "\n".join(frames),
              "\n".join(frames))
        check("y4m_sniff_codec", "codec_name=av1" in "\n".join(frames))


def test_file_input_mode(tmp):
    """--aomenc-input file writes per-segment Y4M temp files and passes filenames."""
    inp = os.path.join(tmp, "in14.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out14.mkv")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--segment-frames", "96", "--keep-temp",
              "--aomenc-input", "file", inp])
    check("file_mode_rc", r.returncode == 0, r.stderr[-1500:])
    if r.returncode == 0:
        frames = probe(out).splitlines()
        check("file_mode_frames", "nb_read_frames=288" in "\n".join(frames),
              "\n".join(frames))
    work = os.path.splitext(out)[0] + ".work"
    leftover = [f for f in os.listdir(os.path.join(work, "segments"))
                if f.endswith(".y4m")]
    check("file_mode_cleans_y4m", leftover == [], str(leftover))


def test_seek_command_construction(tmp):
    """Non-strict extraction must seek to the keyframe and discard the residual
    via output-side -ss, not plain input seeking (which is not frame-accurate on
    streams with open-GOP keyframes)."""
    from fractions import Fraction

    from aomp.encode import build_ffmpeg_cmd
    from aomp.segment import Segment

    class Cfg:
        pass

    cfg = Cfg()
    cfg.ffmpeg = "ffmpeg"
    cfg.input = "in.mkv"
    cfg.strict = False
    cfg.deinterlace = False
    cfg.pix_fmt = "yuv420p"
    cfg.y4m_input = True
    cfg.file_input = False
    cfg.chroma = "420"
    cfg.width = 320
    cfg.height = 180
    cfg.bit_depth = 8
    cfg.fps = Fraction(24000, 1001)
    cfg.passes = 1
    cfg.aomenc_args = []
    cfg.has_threads_arg = True
    cfg.threads = None
    cfg.aomenc = "aomenc"
    cfg.aomenc_has_y4m_flag = True

    seg = Segment(index=1, start_frame=48, end_frame=96, start_time=2.002,
                  frames=48, duration=2.002)

    cfg.keyframes = [0.0, 1.001, 1.5432, 2.6276]
    cmd = build_ffmpeg_cmd(cfg, seg)
    check("seek_keyframe_before_i", "-ss" in cmd and cmd[cmd.index("-ss") + 1] == "1.543200000",
          " ".join(cmd))
    check("seek_residual_after_i",
          cmd.index("-i") < cmd.index("-ss", cmd.index("-i")),
          " ".join(cmd))

    cfg.keyframes = None
    cmd = build_ffmpeg_cmd(cfg, seg)
    check("seek_plain_fallback",
          cmd.index("-ss") < cmd.index("-i") and "-ss" not in cmd[cmd.index("-i"):],
          " ".join(cmd))

    cfg.keyframes = [0.0, 1.001, 1.5432, 2.6276]
    cfg.strict = True
    cmd = build_ffmpeg_cmd(cfg, seg)
    check("seek_strict_unchanged",
          cmd.index("-i") < cmd.index("-ss") and cmd[cmd.index("-ss") + 1] == "2.002000000",
          " ".join(cmd))


def test_bluray_pcm_to_opus(tmp):
    """pcm_bluray audio (cannot be stream-copied into mkv) must be converted to Opus."""
    inp = os.path.join(tmp, "in_blu.m2ts")
    out = os.path.join(tmp, "out_blu.mkv")
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-t", "4",
        "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-g", "24", "-sc_threshold", "0",
        "-c:a", "pcm_bluray",
        "-y", inp,
    ]
    r = run(cmd)
    check("bluray_input_rc", r.returncode == 0, r.stderr[-1000:])
    if r.returncode != 0:
        return
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--segment-frames", "48", inp])
    check("bluray_rc", r.returncode == 0, r.stderr[-1500:])
    if r.returncode == 0:
        audio = probe(out, "a:0").splitlines()
        check("bluray_audio_opus", "codec_name=opus" in "\n".join(audio),
              "\n".join(audio))


def test_audio_args_bitrate(tmp):
    """_audio_args must apply --audio-bitrate to non-Opus conversion and keep
    Opus-only streams as stream copy."""
    from aomp.mux import _audio_args
    aac = {"media": {"audio": [{"codec": "aac", "channels": 2}]}}
    check("audio_auto_bitrate",
          _audio_args(aac) == ["-c:a", "libopus", "-b:a", "96k"],
          str(_audio_args(aac)))
    check("audio_custom_bitrate",
          _audio_args(aac, 48) == ["-c:a", "libopus", "-b:a", "48k"],
          str(_audio_args(aac, 48)))
    opus = {"media": {"audio": [{"codec": "opus", "channels": 2}]}}
    check("audio_opus_copy",
          _audio_args(opus, 48) == ["-c:a", "copy"],
          str(_audio_args(opus, 48)))


def test_audio_bitrate_option(tmp):
    """--audio-bitrate must be accepted end-to-end and keep audio as Opus."""
    inp = os.path.join(tmp, "in15.mkv")
    make_input(inp)
    out = os.path.join(tmp, "out15.mkv")
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "-o", out, "--segment-frames", "96",
              "--audio-bitrate", "48", inp])
    check("audio_bitrate_rc", r.returncode == 0, r.stderr[-1500:])
    if r.returncode == 0:
        audio = probe(out, "a:0").splitlines()
        check("audio_bitrate_opus", "codec_name=opus" in "\n".join(audio),
              "\n".join(audio))
        frames = probe(out).splitlines()
        check("audio_bitrate_frames", "nb_read_frames=288" in "\n".join(frames),
              "\n".join(frames))
    r = aomp(["--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--aomenc", STUB,
              "--audio-bitrate", "0", inp])
    check("audio_bitrate_zero_rejected", r.returncode == 2, f"rc={r.returncode}")


def main():
    global STUB
    tmp = tempfile.mkdtemp(prefix="aomp_test_")
    print(f"test dir: {tmp}")
    STUB = make_aomenc_stub()
    print(f"aomenc stub: {STUB}")
    tests = [
        test_basic_flow, test_workers_one, test_single_segment,
        test_resume_skips_done, test_failure_then_resume, test_keep_temp,
        test_check_env, test_help, test_args_validation,
        test_input_change_invalidates, test_vfr_rejected_and_convert,
        test_sar_preserved, test_aomenc_args_passthrough, test_raw_input_mode,
        test_forced_y4m_sniffing, test_twopass_shortopts, test_file_input_mode,
        test_auto_input_platform_default, test_seek_command_construction, test_bluray_pcm_to_opus,
        test_audio_args_bitrate, test_audio_bitrate_option,
        test_ivf_frame_count_unit, test_empty_ivf_segment_fails,
        test_pass_count_always_explicit, test_pipe_twopass_rejected,
        test_thread_limits, test_probe_threads, test_progress_block,
        test_mux_two_pass, test_verify_duration_tolerance, test_reconcile_rejects_empty_segment,
    ]
    t0 = time.time()
    for t in tests:
        print(f"== {t.__name__}")
        try:
            t(tmp)
        except Exception as e:
            import traceback

            check(t.__name__, False, f"exception: {e}\n{traceback.format_exc()}")
    print(f"\nelapsed {time.time() - t0:.1f}s")
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
        return 1
    print("\nALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
