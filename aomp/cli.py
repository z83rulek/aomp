"""Command-line interface and orchestration."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import threading

from . import __version__
from .encode import EncodeConfig, JobManager, ivf_frame_count
from .manifest import args_hash, compatible, load, new, save
from .media import (MediaError, analyze_frames, count_frames, keyframe_times,
                    probe_input, resolve_pix_fmt)
from .mux import MuxError, mux
from .progress import Progress
from .segment import plan_segments
from .util import (AOMENC_MAX_THREADS, aomenc_supports_y4m, auto_threads,
                   ffmpeg_supports_libopus, run_capture, sha256_file)
from .verify import verify_output

_PRIMARIES = {
    "bt709": "bt709", "bt470m": "bt470m", "bt470bg": "bt470bg",
    "smpte170m": "bt601", "smpte240m": "smpte240", "film": "generic_film",
    "bt2020": "bt2020", "smpte428": "smpte428", "smpte431": "xyz",
    "smpte432": "xyz", "srgb": "srgb",
}
_TRANSFER = {
    "bt709": "bt709", "gamma22": "bt470m", "gamma28": "bt470bg",
    "smpte170m": "bt601", "smpte240m": "smpte240", "linear": "linear",
    "log100": "log100", "log316": "log100_sqrt10", "iec61966-2-1": "srgb",
    "iec61966-2-4": "iec61966", "bt2020-10": "bt2020", "bt2020-12": "bt2020",
    "smpte2084": "smpte2084", "smpte428": "smpte428",
    "arib-std-b67": "hlg", "bt1361e": "bt1361",
}
_MATRIX = {
    "bt709": "bt709", "fcc": "fcc", "bt470bg": "bt470bg",
    "smpte170m": "bt601", "smpte240m": "smpte240",
    "bt2020nc": "bt2020_ncl", "bt2020c": "bt2020_cl", "smpte2085": "smpte2085",
}


class ConfigError(Exception):
    pass


def parse_args(argv):
    if argv is None:
        argv = sys.argv[1:]
    argv = list(argv)
    i = 0
    while i < len(argv):
        t = argv[i]
        if t in ("-a", "--aomenc-arg", "--aomenc-args") and not t.startswith("-a=") \
                and not t.startswith("--aomenc-args=") and i + 1 < len(argv):
            argv[i] = f"{t}={argv[i + 1]}"
            del argv[i + 1]
        i += 1
    epilog = (
        "aomenc arguments:\n"
        "  Use --aomenc-args for a full shell-quoted argument string (repeatable), and/or\n"
        "  -a/--aomenc-arg for individual verbatim arguments (repeatable). Quoting follows\n"
        "  POSIX shell rules; values containing spaces must be quoted, e.g.:\n"
        "    --aomenc-args \"--cpu-used=6 --end-usage=q --cq-level=30\"\n"
        "  Arguments aomp controls itself (input file, --y4m, --ivf, -o, --limit, multi-pass,\n"
        "  --webm) cannot be overridden."
    )
    p = argparse.ArgumentParser(
        prog="aomp",
        description="Parallel aomenc (AV1) video encoder with frame-accurate segmentation,"
        " resumable jobs and lossless final muxing.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=epilog,
    )
    p.add_argument("input", nargs="?", help="input video file")
    p.add_argument("-o", "--output", help="output file (default: <input>.av1.mkv)")
    p.add_argument("-w", "--workers", type=int, default=1,
                   help="number of parallel aomenc workers (default: 1)")
    p.add_argument("-s", "--segment-duration", type=float, default=None,
                   help="segment length in seconds (default: 60)")
    p.add_argument("--segment-frames", type=int, default=None,
                   help="frames per segment (alternative to --segment-duration)")
    p.add_argument("--aomenc-args", action="append", default=[], metavar="STRING",
                   help="aomenc arguments as a shell-quoted string; repeatable")
    p.add_argument("-a", "--aomenc-arg", action="append", default=[], metavar="ARG",
                   help="single verbatim aomenc argument; repeatable")
    p.add_argument("--ffmpeg", default=None, help="path to ffmpeg (default: from PATH)")
    p.add_argument("--ffprobe", default=None, help="path to ffprobe (default: from PATH)")
    p.add_argument("--aomenc", default=None, help="path to aomenc (default: from PATH)")
    p.add_argument("--workdir", default=None,
                   help="temporary work directory (default: <output>.work)")
    p.add_argument("--container", choices=("mkv", "webm"), default=None,
                   help="output container (default: mkv, or webm if output ends in .webm)")
    p.add_argument("--audio-bitrate", type=int, default=None,
                   help="Opus bitrate in kbps for non-Opus audio converted during muxing "
                        "(default: auto, channels x 48k, min 64k)")
    p.add_argument("--threads", type=int, default=None,
                   help=f"aomenc threads per worker (default: cpu_count // workers, "
                        f"capped at {AOMENC_MAX_THREADS} = libaom MAX_NUM_THREADS)")
    p.add_argument("--aomenc-input", choices=("auto", "y4m", "raw", "file"), default="auto",
                   help="how to feed video to aomenc: auto (default) feeds Y4M (magic "
                        "auto-detected by modern builds), as a pipe on Linux/macOS and as "
                        "per-segment temp files on Windows (some Windows builds crash on "
                        "stdin in good-quality mode); y4m forces the Y4M pipe (relying on "
                        "stdin auto-detection when --y4m is unavailable); raw forces raw "
                        "planar input; file writes each segment to a temp Y4M file")
    p.add_argument("--strict-seek", action="store_true",
                   help="decode from the start for each segment (slower, maximal seek accuracy)")
    p.add_argument("--keep-temp", action="store_true",
                   help="keep temporary files after success")
    p.add_argument("--no-verify", action="store_true", help="skip final output validation")
    p.add_argument("--infer-color-metadata", action="store_true",
                   help="inject source color primaries/transfer/matrix into aomenc arguments")
    p.add_argument("--allow-cfr-convert", action="store_true",
                   help="allow VFR input to be re-timed as constant frame rate")
    p.add_argument("--fast-count", action="store_true",
                   help="trust the container frame count instead of decoding to count frames")
    p.add_argument("--max-retries", type=int, default=2,
                   help="per-segment retry attempts before marking failed (default: 2)")
    p.add_argument("--fresh", action="store_true",
                   help="ignore any existing manifest and restart encoding from scratch")
    p.add_argument("--quiet", action="store_true", help="suppress progress output")
    p.add_argument("--check-env", action="store_true",
                   help="check ffmpeg/ffprobe/aomenc versions and exit")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p.parse_args(argv)


def which_or(name, explicit):
    if explicit:
        if os.path.isfile(explicit):
            return os.path.abspath(explicit)
        w = shutil.which(explicit)
        if w:
            return os.path.abspath(w)
        raise ConfigError(f"{name} not found at {explicit!r}")
    w = shutil.which(name)
    if not w:
        raise ConfigError(
            f"{name} not found in PATH; install it or pass --{name} <path>"
        )
    return os.path.abspath(w)


VALUE_TAKING_LONG = {
    "--cfg", "--codec", "--passes", "--pass", "--fpf", "--limit", "--skip",
    "--psnr", "--q-hist", "--rate-hist", "--width", "--height",
    "--forced_max_frame_width", "--forced_max_frame_height", "--fps",
    "--threads", "--input-bit-depth", "--bit-depth", "--color-primaries",
    "--transfer-characteristics", "--matrix-coefficients",
    "--input-chroma-subsampling-x", "--input-chroma-subsampling-y",
    "--two-pass-output", "--second-pass-log", "--fwd-kf-dist",
    "--strict-level-conformance", "--sb-qp-sweep", "--dist-metric",
    "--kf-max-pyr-height", "--gf-max-pyr-height", "--kf-max-dist",
    "--target-bitrate", "--crf", "--cq-level", "--cpu-used", "--lag-in-frames",
    "--arnr-maxframes", "--arnr-strength", "--quant-b-adapt", "--bias-pct",
    "--tune", "--aq-mode", "--deltaq-mode", "--end-usage",
    "--validate-hbd-input", "--enable-tx-size-search", "--loopfilter-control",
    "--sharpness",
}

FLAG_SHORT = ("-D", "-q", "-v")


def collect_aomenc_args(args):
    toks = []
    for s in args.aomenc_args:
        try:
            toks.extend(__import__("shlex").split(s))
        except ValueError as e:
            raise ConfigError(f"cannot parse --aomenc-args {s!r}: {e}")
    toks.extend(args.aomenc_arg)

    out = []
    has_threads = False
    has_passes = False
    bit_depth = None
    passes = 1
    i = 0
    n = len(toks)
    while i < n:
        tok = toks[i]
        if not tok.startswith("-"):
            raise ConfigError(
                f"aomenc argument {tok!r} is not an option; only options are allowed "
                "(e.g. --cpu-used=4)"
            )
        name = tok.split("=", 1)[0]
        has_value = "=" in tok
        value = tok.split("=", 1)[1] if has_value else None
        next_is_value = False
        if not has_value and i + 1 < n and not toks[i + 1].startswith("-"):
            if len(name) == 2 and name not in FLAG_SHORT:
                next_is_value = True
            elif name in VALUE_TAKING_LONG:
                next_is_value = True
        if not has_value and next_is_value:
            value = toks[i + 1]
            has_value = True

        if name in ("-o", "--output", "--output-file", "--y4m", "--ivf", "--obu",
                    "--limit", "--pass", "--fpf"):
            raise ConfigError(
                f"aomenc option {name!r} is managed by aomp and cannot be overridden"
            )
        if name == "--webm":
            print("warning: --webm is managed by aomp (use --container webm); ignoring it")
            i += 1
            continue
        if name in ("--passes", "-p"):
            has_passes = True
            try:
                v = int(value) if has_value else 1
            except (TypeError, ValueError):
                raise ConfigError(f"aomenc option {name!r} needs a value like {name}=2")
            if v not in (1, 2):
                raise ConfigError("only 1 or 2 encoding passes are supported (got %s)" % v)
            passes = v
        if name in ("--threads", "-t"):
            has_threads = True
            try:
                tv = int(value) if has_value else None
            except (TypeError, ValueError):
                tv = None
            if tv is not None and tv > AOMENC_MAX_THREADS:
                raise ConfigError(
                    f"aomenc option {name!r} value {tv} exceeds libaom's "
                    f"MAX_NUM_THREADS ({AOMENC_MAX_THREADS})"
                )
        if name in ("--bit-depth", "-b"):
            try:
                bd = int(value) if has_value else None
            except (TypeError, ValueError):
                raise ConfigError(f"aomenc option {name!r} needs a value like {name}=10")
            if bd not in (8, 10, 12):
                raise ConfigError("--bit-depth must be 8, 10 or 12")
            bit_depth = bd
        if name == "--input-bit-depth":
            raise ConfigError(
                "--input-bit-depth is not supported; aomp feeds Y4M and the bit depth "
                "follows the source (override with --bit-depth)"
            )
        out.append(tok)
        i += 1
        if next_is_value:
            out.append(toks[i])
            i += 1
    return out, has_threads, bit_depth, passes, has_passes


def infer_color_args(media, existing):
    given = set()
    for tok in existing:
        if "=" in tok:
            given.add(tok.split("=", 1)[0])
    out = []
    for flag, val, table in (
        ("--color-primaries", media.color_primaries, _PRIMARIES),
        ("--transfer-characteristics", media.color_transfer, _TRANSFER),
        ("--matrix-coefficients", media.color_space, _MATRIX),
    ):
        if flag in given or not val or val == "unknown":
            continue
        mapped = table.get(val)
        if mapped:
            out.append(f"{flag}={mapped}")
    return out


def check_env(args):
    rows = []
    for name, flag, vargs in (
        ("ffmpeg", "ffmpeg", ["-version"]),
        ("ffprobe", "ffprobe", ["-version"]),
        ("aomenc", "aomenc", ["--help"]),
    ):
        explicit = getattr(args, flag)
        if explicit:
            # Resolve like a real run does (which_or -> absolute path); a bare
            # relative path would otherwise fail here but work when encoding.
            try:
                exe = which_or(name, explicit)
            except ConfigError as e:
                rows.append((name, False, str(e), ""))
                continue
        else:
            exe = shutil.which(name)
        if not exe:
            rows.append((name, False, "not found", ""))
            continue
        try:
            rc, out, err = run_capture([exe] + vargs)
            first = (out or err).decode("utf-8", "replace").splitlines()[:1]
            rows.append((name, rc == 0, exe, "\n".join(first)))
        except OSError as e:
            rows.append((name, False, exe, str(e)))
    for name, ok, exe, ver in rows:
        print(f"[{'ok' if ok else 'FAIL'}] {name}: {exe}")
        if ver:
            print(f"        {ver}")
    return 0 if all(r[1] for r in rows) else 1


def media_to_dict(m):
    return {
        "duration": m.duration,
        "fps": str(m.fps),
        "frame_count": m.frame_count,
        "width": m.width,
        "height": m.height,
        "pix_fmt": m.pix_fmt,
        "vfr": m.vfr,
        "interlaced": m.field_order not in ("progressive", "unknown", "undetermined"),
        "container": m.container,
        "video_codec": m.video_codec,
        "audio": [
            {"codec": a.codec, "sample_rate": a.sample_rate, "channels": a.channels}
            for a in m.audio
        ],
        "subtitle_count": m.subtitle_count,
        "chapters": m.chapters,
    }


def _crash_like_failures(manifest):
    for s in manifest["segments"]:
        if s["status"] == "failed":
            rc = s.get("exit_code")
            if isinstance(rc, int) and (rc < 0 or rc >= 0xC0000000):
                return True
    return False


def seg_to_dict(s):
    return {
        "index": s.index,
        "start_frame": s.start_frame,
        "end_frame": s.end_frame,
        "start_time": s.start_time,
        "frames": s.frames,
        "duration": s.duration,
    }


def fresh_manifest(args, manifest_path, workdir, segments_dir, logs_dir, media, plan,
                   aomenc_args, ahash, threads, pix_fmt, deinterlace,
                   y4m_input=True, file_input=False, passes=1):
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(segments_dir, exist_ok=True)
    os.makedirs(logs_dir, exist_ok=True)
    m = new(args.input)
    m["media"] = media_to_dict(media)
    m["plan"] = {
        "segment_duration": args.segment_duration,
        "segment_frames": args.segment_frames,
        "segments": [seg_to_dict(s) for s in plan],
    }
    m["encode"] = {
        "aomenc_args": aomenc_args,
        "args_hash": ahash,
        "workers": args.workers,
        "threads": threads,
        "pix_fmt": pix_fmt,
        "strict": args.strict_seek,
        "deinterlace": deinterlace,
        "allow_cfr_convert": args.allow_cfr_convert,
        "infer_color": args.infer_color_metadata,
        "max_retries": args.max_retries,
        "y4m": y4m_input,
        "file_input": file_input,
        "passes": passes,
        "audio_bitrate": args.audio_bitrate,
    }
    m["segments"] = [
        {
            "index": i,
            "status": "pending",
            "ivf": None,
            "size": None,
            "sha256": None,
            "exit_code": None,
            "error": "",
            "encode_seconds": None,
            "encoded_at": None,
        }
        for i in range(len(plan))
    ]
    save(manifest_path, m)
    return m


def reconcile(manifest_path, m, segments_dir):
    plan_frames = {s["index"]: s.get("frames")
                   for s in (m.get("plan") or {}).get("segments") or []}
    changed = False
    for s in m["segments"]:
        if s["status"] == "done":
            ivf = s.get("ivf")
            p = os.path.join(segments_dir, ivf) if ivf else None
            ok = bool(p) and os.path.exists(p)
            if ok:
                ok = os.path.getsize(p) == s.get("size")
            if ok and s.get("sha256"):
                ok = sha256_file(p) == s["sha256"]
            if ok:
                # Catches segments produced by an aomenc pass that wrote no
                # frames (e.g. old workdirs from before the frame-count check).
                expected = plan_frames.get(s["index"])
                if expected is not None and ivf_frame_count(p) != expected:
                    ok = False
            if not ok:
                print(f"warning: segment {s['index']} is incomplete/corrupt; will re-encode")
                s["status"] = "pending"
                s["ivf"] = None
                s["size"] = None
                s["sha256"] = None
                s["exit_code"] = None
                s["error"] = ""
                s["encode_seconds"] = None
                s["encoded_at"] = None
                if p and os.path.exists(p):
                    os.remove(p)
                changed = True
        elif s["status"] == "failed" or s["status"] == "running":
            s["status"] = "pending"
            s["error"] = ""
            changed = True
    if changed:
        save(manifest_path, m)
    return m


def run(args):
    if not args.input:
        raise ConfigError("no input file given (see --help)")
    if not os.path.exists(args.input):
        raise ConfigError(f"input file not found: {args.input}")
    if not os.path.isfile(args.input):
        raise ConfigError(f"input is not a regular file: {args.input}")
    if args.workers < 1:
        raise ConfigError("--workers must be >= 1")
    if args.threads is not None:
        if args.threads < 0:
            raise ConfigError("--threads must be >= 0")
        if args.threads > AOMENC_MAX_THREADS:
            raise ConfigError(
                f"--threads must be <= {AOMENC_MAX_THREADS} (libaom MAX_NUM_THREADS)"
            )
    if args.segment_frames is not None and args.segment_frames < 1:
        raise ConfigError("--segment-frames must be >= 1")
    if args.segment_duration is not None and args.segment_duration <= 0:
        raise ConfigError("--segment-duration must be > 0")
    if args.segment_frames is not None and args.segment_duration is not None:
        raise ConfigError("use either --segment-duration or --segment-frames, not both")
    if args.audio_bitrate is not None and args.audio_bitrate < 1:
        raise ConfigError("--audio-bitrate must be >= 1 (kbps)")

    ffmpeg = which_or("ffmpeg", args.ffmpeg)
    ffprobe = which_or("ffprobe", args.ffprobe)
    aomenc = which_or("aomenc", args.aomenc)

    output = args.output
    if not output:
        base = os.path.splitext(os.path.basename(args.input))[0]
        output = os.path.join(os.path.dirname(os.path.abspath(args.input)), base + ".av1.mkv")
    if os.path.abspath(output) == os.path.abspath(args.input):
        raise ConfigError("output file must not be the same as the input file")
    out_dir = os.path.dirname(os.path.abspath(output))
    if not os.path.isdir(out_dir):
        raise ConfigError(f"output directory does not exist: {out_dir}")
    container = args.container or ("webm" if output.lower().endswith(".webm") else "mkv")
    workdir = args.workdir or (os.path.splitext(output)[0] + ".work")
    segments_dir = os.path.join(workdir, "segments")
    logs_dir = os.path.join(workdir, "logs")
    manifest_path = os.path.join(workdir, "manifest.json")

    if not args.quiet:
        print(f"ffmpeg : {ffmpeg}")
        print(f"ffprobe: {ffprobe}")
        print(f"aomenc : {aomenc}")
        print(f"input  : {args.input}")
        print(f"output : {output}")

    media = probe_input(ffprobe, args.input)
    if not args.quiet:
        print(f"video  : {media.video_codec} {media.width}x{media.height} {media.pix_fmt} "
              f"{media.fps} fps")

    non_opus = [a for a in media.audio if (a.codec or "").lower() != "opus"]
    if non_opus:
        if not ffmpeg_supports_libopus(ffmpeg):
            raise ConfigError(
                "input has non-Opus audio (e.g. %s) but this ffmpeg build lacks the "
                "libopus encoder; aomp converts audio to Opus during muxing"
                % non_opus[0].codec
            )
        if not args.quiet:
            print(f"audio  : {len(non_opus)} non-Opus stream(s) will be converted to "
                  f"Opus during muxing")
    elif args.audio_bitrate is not None and not args.quiet:
        print("note: --audio-bitrate ignored because all audio streams are already Opus")

    if args.fast_count:
        if media.nb_frames and media.nb_frames > 0:
            frame_count = media.nb_frames
            media.vfr = media.avg_frame_rate != media.r_frame_rate
            print(f"using container frame count {frame_count} (--fast-count)")
        else:
            print("warning: container has no frame count; decoding to count frames")
            frame_count = count_frames(ffprobe, args.input)
            media.vfr = False
    else:
        frame_count, vfr = analyze_frames(ffprobe, args.input)
        media.frame_count = frame_count
        media.vfr = vfr

    if media.vfr and not args.allow_cfr_convert:
        raise ConfigError(
            "input appears to be variable frame rate (VFR); aomenc encodes constant "
            "frame rate only and re-timing would slightly change duration. Re-run with "
            "--allow-cfr-convert to proceed."
        )
    if media.vfr:
        print("warning: input is VFR; segments are computed from the average frame rate "
              "and video will be re-timed to constant frame rate")

    media.frame_count = frame_count
    if frame_count <= 0:
        raise ConfigError("input has no decodable frames")

    _, keyframes = keyframe_times(ffprobe, args.input)

    aomenc_args, has_threads, bit_depth, passes, has_passes = collect_aomenc_args(args)
    pix_fmt, depth, note = resolve_pix_fmt(media.pix_fmt, bit_depth)
    if note:
        print("warning: " + note)
    chroma = pix_fmt[3:6] if len(pix_fmt) >= 6 else "420"
    aomenc_has_y4m_flag = aomenc_supports_y4m(aomenc)
    if args.aomenc_input == "file":
        y4m_input = True
        file_input = True
        if not aomenc_has_y4m_flag:
            print("warning: this aomenc build has no --y4m flag; writing .y4m temp files "
                  "and relying on the build auto-detecting Y4M by file extension")
    elif args.aomenc_input == "y4m":
        y4m_input = True
        file_input = False
        if not aomenc_has_y4m_flag:
            print("warning: this aomenc build has no --y4m flag; feeding Y4M via stdin "
                  "(relies on the build auto-detecting the YUV4MPEG2 header)")
    elif args.aomenc_input == "raw":
        y4m_input = False
        file_input = False
        print(f"warning: forcing raw planar input "
              f"({chroma}, {depth}-bit); Y4M is auto-detected by modern aomenc builds")
    else:
        # auto: always feed Y4M. Modern libaom (>= v1.0.0) has no --y4m flag but
        # auto-detects the YUV4MPEG2 magic on stdin and file alike, so raw planar
        # input is never needed. On Windows some good-quality aomenc builds crash
        # on any stdin input (access violation); default to per-segment .y4m files
        # there so a crash-then-fallback round is not wasted.
        if not aomenc_has_y4m_flag and os.name == "nt":
            y4m_input = True
            file_input = True
        else:
            y4m_input = True
            file_input = False

    if passes >= 2 and not file_input:
        raise ConfigError(
            "2-pass encoding needs re-readable input: aomenc's second pass cannot "
            "re-read a one-shot pipe and would silently write an empty segment. "
            "Add --aomenc-input file (or drop -p 2)."
        )

    deinterlace = media.field_order not in ("progressive", "unknown", "undetermined")
    if deinterlace:
        print("warning: input is interlaced; will deinterlace with yadif during extraction")

    threads = args.threads
    if threads is None and not has_threads:
        wanted = (os.cpu_count() or 1) // max(1, args.workers)
        threads = auto_threads(os.cpu_count(), args.workers)
        if not args.quiet:
            print(f"aomenc threads per worker: {threads} (auto)")
            if wanted > threads:
                print(f"note: capped at {AOMENC_MAX_THREADS} (libaom MAX_NUM_THREADS); "
                      f"cpu_count // workers would be {wanted}")
    elif threads is None and has_threads:
        if not args.quiet:
            print("aomenc threads: controlled by --aomenc-args")
    elif args.threads is not None and has_threads:
        print("warning: --threads ignored because --aomenc-args contains --threads")

    seg_duration = args.segment_duration if args.segment_duration is not None else 60.0
    plan = plan_segments(frame_count, media.fps, seg_duration, args.segment_frames)
    if not args.quiet:
        print(f"segments: {len(plan)}  frames per segment: "
              f"{plan[0].frames if plan else 0}")

    try:
        free = shutil.disk_usage(os.path.dirname(os.path.abspath(workdir)) or ".").free
        if free < media.size * 2:
            print("warning: free disk space is low relative to input size "
                  f"({free // (1024 * 1024)} MiB free)")
    except OSError:
        pass

    if args.infer_color_metadata:
        inject = infer_color_args(media, aomenc_args)
        if inject:
            aomenc_args = list(aomenc_args) + inject
            print("injected color metadata: " + " ".join(inject))

    encode_cfg = {
        "aomenc_args": aomenc_args,
        "threads": threads,
        "pix_fmt": pix_fmt,
        "strict": args.strict_seek,
        "deinterlace": deinterlace,
        "y4m": y4m_input,
        "file_input": file_input,
        "passes": passes,
        "keyframes": keyframes,
        "plan": [[s.start_frame, s.end_frame] for s in plan],
    }
    ahash = args_hash(encode_cfg)

    if os.path.exists(manifest_path) and not args.fresh:
        try:
            m = load(manifest_path)
        except (ValueError, OSError, KeyError) as e:
            print(f"warning: cannot read existing manifest ({e}); starting fresh")
            m = fresh_manifest(args, manifest_path, workdir, segments_dir, logs_dir,
                media, plan, aomenc_args, ahash, threads, pix_fmt,
                deinterlace, y4m_input, file_input, passes)
        else:
            if compatible(m, args.input, ahash, plan):
                m = reconcile(manifest_path, m, segments_dir)
                resumed = sum(1 for s in m["segments"] if s["status"] == "done")
                if not args.quiet:
                    print(f"resuming: {resumed}/{len(plan)} segments already completed")
            else:
                print("warning: input or configuration changed; restarting encoding")
                m = fresh_manifest(args, manifest_path, workdir, segments_dir, logs_dir,
                    media, plan, aomenc_args, ahash, threads, pix_fmt,
                    deinterlace, y4m_input, file_input, passes)
    else:
        m = fresh_manifest(args, manifest_path, workdir, segments_dir, logs_dir,
                           media, plan, aomenc_args, ahash, threads, pix_fmt,
                           deinterlace, y4m_input, file_input, passes)

    cfg = EncodeConfig(
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        aomenc=aomenc,
        input=os.path.abspath(args.input),
        segments_dir=segments_dir,
        logs_dir=logs_dir,
        strict=args.strict_seek,
        deinterlace=deinterlace,
        pix_fmt=pix_fmt,
        y4m_input=y4m_input,
        file_input=file_input,
        aomenc_has_y4m_flag=aomenc_has_y4m_flag,
        chroma=chroma,
        bit_depth=depth,
        aomenc_args=aomenc_args,
        has_threads_arg=has_threads,
        has_passes_arg=has_passes,
        threads=threads,
        max_retries=args.max_retries,
        workers=args.workers,
        passes=passes,
        sar=media.sar,
        width=media.width,
        height=media.height,
        fps=media.fps,
        keyframes=keyframes,
        audio_bitrate=args.audio_bitrate,
    )
    cfg.stop_event = threading.Event()
    cfg.save_manifest = lambda: save(manifest_path, m)

    if not args.quiet:
        print(f"encoding {len(plan)} segments with {args.workers} workers...")
    progress = Progress(enabled=not args.quiet)
    jm = JobManager(cfg, m, plan, progress)
    stats = jm.run()

    if not file_input and _crash_like_failures(m):
        print("warning: aomenc appears to crash when reading from stdin; "
              "retrying with per-segment Y4M temp files (--aomenc-input file)",
              file=sys.stderr)
        file_input = True
        y4m_input = True
        for s in m["segments"]:
            s["status"] = "pending"
            s["error"] = ""
            s["exit_code"] = None
        encode_cfg["file_input"] = True
        encode_cfg["y4m"] = True
        m["encode"]["args_hash"] = args_hash(encode_cfg)
        m["encode"]["y4m"] = True
        m["encode"]["file_input"] = True
        save(manifest_path, m)
        cfg.file_input = True
        cfg.y4m_input = True
        jm = JobManager(cfg, m, plan, progress)
        stats = jm.run()

    not_done = [s for s in m["segments"] if s["status"] != "done"]
    if not_done:
        failed = [s for s in m["segments"] if s["status"] == "failed"]
        print("ENCODING FAILED", file=sys.stderr)
        for s in failed:
            print(f"  segment {s['index']}: {s.get('error', '')[:300]}", file=sys.stderr)
        pending = sum(1 for s in m["segments"] if s["status"] == "pending")
        if pending:
            print(f"  {pending} segment(s) left pending", file=sys.stderr)
        print("re-run the same command to resume; completed segments are kept.", file=sys.stderr)
        print(f"work directory kept: {workdir}", file=sys.stderr)
        return 1

    if not args.quiet:
        print(f"encoding finished in {stats['frames_done']} frames; muxing...")
    try:
        mux(cfg, m, output, container)
    except MuxError as e:
        print(f"mux error: {e}", file=sys.stderr)
        m["final"] = {"status": "failed", "output": output, "error": str(e)}
        save(manifest_path, m)
        return 1

    if not args.no_verify:
        if not args.quiet:
            print("validating output...")
        report = verify_output(cfg, media, output, container)
        if not args.quiet:
            for c in report["checks"]:
                status = "ok  " if c["ok"] else "FAIL"
                print(f"  {status} {c['name']}: {c['detail']}")
        if not report["ok"]:
            print("VALIDATION FAILED", file=sys.stderr)
            m["final"] = {"status": "failed", "output": output, "error": "validation failed"}
            save(manifest_path, m)
            return 1
    else:
        print("skipping validation (--no-verify)")

    m["final"] = {"status": "done", "output": output, "error": ""}
    save(manifest_path, m)
    if not args.keep_temp:
        shutil.rmtree(workdir, ignore_errors=True)
    print(f"done: {output}")
    return 0


def _relax_console_encoding():
    """Never let an unencodable character in tool output crash the run.

    e.g. --check-env on a cp950 Windows console printing a version string
    decoded with U+FFFD used to raise UnicodeEncodeError.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def main(argv=None):
    _relax_console_encoding()
    args = parse_args(argv)
    if args.check_env:
        return check_env(args)
    try:
        return run(args)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except MediaError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except MuxError as e:
        print(f"mux error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted by user", file=sys.stderr)
        return 130
