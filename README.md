# aomp — parallel aomenc (AV1) video encoder

`aomp` is a small, dependency-free command-line tool that encodes a video with
`aomenc` in parallel:

```
input video
   → frame-accurate segmentation (frame indices, not rough time cuts)
   → N parallel ffmpeg | aomenc jobs (each writes an AV1 IVF segment)
   → FFmpeg concat demuxer + stream copy (video is NEVER re-encoded)
   → original audio / subtitles / chapters / metadata preserved
   → final container + full validation
```

It is designed for fully offline Linux environments: only **Python 3 (stdlib)**,
**ffmpeg**, **ffprobe** and **aomenc** are required. No pip packages, no Docker,
no AV1an.

---

## Requirements

| Tool     | Notes                                                        |
|----------|--------------------------------------------------------------|
| Python   | 3.9+ (standard library only)                                 |
| ffmpeg   | >= 4.1 recommended (9.x tested)                              |
| ffprobe  | ships with ffmpeg                                            |
| aomenc   | from the libaom package (e.g. `libaom-tools` on Debian/Ubuntu) |

Run `aomp --check-env` to verify that all three binaries are found and report
their versions.

---

## Installation

No installation is required — copy the `aomp/` directory anywhere and run it:

```bash
# from the repository root
python3 -m aomp --help

# or via the bundled launcher
./bin/aomp --help

# or optionally install as a package
pip install .            # needs an internet build for setuptools; offline users skip this
```

Offline deployment: copy the whole repository (or just `aomp/`) to the target
machine. Point at non-PATH binaries with `--ffmpeg`, `--ffprobe`, `--aomenc`.

---

## Usage

```
aomp [options] INPUT
```

| Option | Meaning |
|---|---|
| `-o, --output PATH` | output file (default `<input>.av1.mkv`) |
| `-w, --workers N` | number of parallel aomenc jobs (default 1) |
| `-s, --segment-duration SEC` | segment length in seconds (default 60) |
| `--segment-frames N` | frames per segment (alternative to duration) |
| `--aomenc-args "STRING"` | aomenc options as one shell-quoted string (repeatable) |
| `-a, --aomenc-arg ARG` | a single verbatim aomenc option (repeatable) |
| `--container mkv\|webm` | output container (default mkv; webm if output ends in `.webm`) |
| `--threads N` | aomenc threads per worker (default `cpu_count // workers`) |
| `--strict-seek` | decode-from-start per segment (slower, maximal seek accuracy) |
| `--keep-temp` | keep the work directory after success |
| `--no-verify` | skip final validation |
| `--infer-color-metadata` | inject source color primaries/transfer/matrix into aomenc |
| `--allow-cfr-convert` | allow VFR input to be re-timed to constant frame rate |
| `--fast-count` | trust the container frame count instead of decoding once |
| `--max-retries N` | per-segment retries before marking failed (default 2) |
| `--fresh` | ignore the existing manifest and start from scratch |
| `--workdir DIR` | custom temporary work directory |
| `--ffmpeg / --ffprobe / --aomenc PATH` | override binary locations |
| `--check-env` | print tool versions and exit |
| `--quiet` | suppress progress output |

### Passing aomenc arguments

Two forms are supported; both are combined in order:

```bash
# full string (POSIX quoting; values with spaces must be quoted)
--aomenc-args "--cpu-used=6 --end-usage=q --cq-level=30"

# or individual tokens
-a --cpu-used=6
-a --end-usage=q
-a --cq-level=30
```

Arguments that aomp controls itself are rejected with a clear error:
`-o`, `--output-file`, `--y4m`, `--ivf`, `--obu`, `--limit`, `--pass`,
`--passes` (multi-pass), `--fpf`, `--webm`, and stray positional tokens.
Multi-pass is not supported in parallel mode.

### Threads / oversubscription

`aomp` defaults to `aomenc --threads=<cpu_count // workers>` so that
`workers × threads` does not oversubscribe the CPU. If your `--aomenc-args`
already contain `--threads`, your value is respected. Use `--threads N` to set
it explicitly.

---

## Examples

```bash
# basic encode, 8 workers, 60 s segments
aomp input.mkv -o output.mkv --workers 8 --segment-duration 60 \
  --aomenc-args "--cpu-used=6 --end-usage=q --cq-level=30"

# short segment test
aomp input.mkv -o test.mkv --workers 2 --segment-duration 10 \
  --aomenc-args "--cpu-used=8 --end-usage=q --cq-level=40"

# resume an interrupted/failed run (same command, completed segments are reused)
aomp input.mkv -o output.mkv --workers 8 --segment-duration 60 \
  --aomenc-args "--cpu-used=6 --end-usage=q --cq-level=30"

# check the environment (offline machines)
aomp --check-env
```

### Resume semantics

Every run writes `<output>.work/manifest.json`. On a later run with the same
input and configuration, segments whose IVF file exists **and** matches the
recorded size + SHA-256 are skipped. Encode output is written to
`seg_XXXXXX.ivf.part` and renamed only after a clean exit, so a crashed job can
never be mistaken for a finished one. On failure aomp exits non-zero, keeps the
work directory, and lists the failed segments — re-run the identical command to
finish only the missing work.

If the input file changed, or the aomenc arguments / segment plan changed, the
manifest is considered stale and encoding restarts automatically (with a
warning).

---

## How it works

1. **Analyze** — ffprobe reads duration, frame rate, dimensions, pixel format,
   audio/subtitle/chapter/color metadata, SAR.
2. **Count frames** — one decode pass (`-count_frames`) yields the authoritative
   frame count *and* the presentation-order timestamps used for VFR detection.
3. **Plan** — segments are frame-index ranges (`[start_frame, end_frame)`) so
   nothing is lost, duplicated or reordered.
4. **Encode** — each worker runs
   `ffmpeg -ss <start> -i input -frames:v <n> -f yuv4mpegpipe - | aomenc --y4m - --ivf -o seg.ivf …`
   (no intermediate raw files; the Y4M is streamed). Jobs are pulled from a
   queue; at most `--workers` run at once.
5. **Mux** — `ffmpeg -f concat` recombines the IVF segments with `-c copy`
   (video never re-encoded) and copies the original audio, subtitles, chapters
   and metadata into an MKV/WebM.
6. **Verify** — the output is probed and fully decoded: container, codec,
   dimensions, frame rate, audio streams, duration and exact frame count.

### Correctness notes

- **Frame accuracy**: `-ss` before `-i` is frame-accurate for re-encoding
  (ffmpeg seeks to the nearest keyframe and decodes forward). The final
  validation decodes the whole output and asserts the exact frame count, so any
  pathological container that mis-seeks fails validation instead of silently
  producing a wrong file. `--strict-seek` (decode-from-start) is the fallback.
- **VFR**: inputs whose presentation timestamps vary are **rejected** by default
  (`--allow-cfr-convert` re-times to the average frame rate, slightly changing
  duration; frame count is preserved).
- **Interlaced input**: automatically de-interlaced with `yadif` (warned).
- **Anamorphic video**: the source SAR is preserved in the output.
- **10/12-bit video**: fed to aomenc as 10/12-bit Y4M (`-strict -1`); the bit
  depth is preserved. `--bit-depth` overrides the depth (conversion is done by
  ffmpeg).
- **Color metadata**: not set by default; use `--infer-color-metadata` to inject
  the source primaries/transfer/matrix into aomenc when the source reports them.

---

## Work directory

```
<output>.work/
  manifest.json      # input signature, media info, plan, args, per-segment state
  segments/
    seg_000000.ivf        # completed AV1 segment (atomic rename from .part)
    seg_000000.ivf.part   # in-progress output
    concat.txt            # concat demuxer list (built at mux time)
  logs/
    seg_000000_ffmpeg.log
    seg_000000_aomenc.log
    mux.log
```

After a successful run the work directory is removed unless `--keep-temp` is
given. After a failure it is always kept so you can resume.

---

## Testing

The test suite is stdlib-only and uses a **stub `aomenc`** that mimics the
aomenc CLI and encodes with ffmpeg's `libaom` encoder, so the full pipeline can
be exercised on machines without a real aomenc binary:

```bash
python3 tests/run_tests.py
```

Covered scenarios: basic flow (video+audio+subs+chapters+metadata), workers=1,
many segments, resume (only the missing segment is re-encoded), segment failure
then resume, keep-temp, `--check-env`, `--help`, argument validation, input
change invalidation, VFR reject/convert, SAR preservation, and aomenc-arg
quoting passthrough.

To test against a real aomenc, point `--aomenc /usr/bin/aomenc` in any command.

---

## Known limitations

- **Multi-pass encoding** is not supported (`--passes=2` is rejected).
- **Multiple video streams** in the input: only the first is encoded; extra
  video tracks are dropped.
- **VFR input** is rejected unless `--allow-cfr-convert` is used; conversion
  re-times the video to the average frame rate (duration changes slightly, frame
  count is preserved).
- **Interlaced input** is auto-de-interlaced; no "keep interlaced" mode.
- **WebM output** requires audio that WebM accepts (e.g. Opus/Vorbis) since the
  audio is stream-copied, never re-encoded.
- **Fast count mode** (`--fast-count`) trusts the container's frame count and
  disables VFR detection; use it only on known CFR files.
- The work directory must be exclusive to one run at a time.
- A full `aomenc` CLI (colors, `--threads`, pass handling) could not be verified
  offline on the development machine; the tool only hardcodes the stable aomenc
  interface (`--y4m`, `-`, `--ivf`, `-o`, `--threads`) and passes everything
  else through verbatim. Run `aomp --check-env` on the target machine first.
