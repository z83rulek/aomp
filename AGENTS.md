# AGENTS.md

`aomp` is a zero-dependency CLI that encodes video in parallel with `aomenc` (AV1): frame-accurate segmentation -> parallel `ffmpeg | aomenc` -> lossless concat. Python stdlib only; built for offline Linux, developed on Windows. No CI.

## Commands
- Run: `python -m aomp --help` (`./bin/aomp` is a bash-only launcher; on Windows use `python -m aomp`)
- Tests: `python tests/run_tests.py` from repo root — a plain script, **not** pytest. Requires `ffmpeg`/`ffprobe` on PATH; aomenc is replaced by `tests/stub_aomenc.py` (ffmpeg libaom), so no real aomenc is needed. Takes ~2.5 min; exits 1 on failure.
- Check toolchain on target machine: `python -m aomp --check-env` (resolves explicit paths like a real run via `which_or()`; `main()` sets stdout/stderr to `errors="replace"` so a cp950 Windows console cannot crash on the version strings)

## Constraints
- `aomp/` and `tests/` must stay **stdlib-only** (no third-party imports). Runtime needs only Python 3.9+, ffmpeg, ffprobe, aomenc.
- No linter, typecheck, or test framework is configured; the test suite is the only automated verification. Keep it green.
- Architecture authority: `docs/DESIGN.md`. User docs (`README.md`) are in Traditional Chinese — keep that for doc changes.

## Architecture
- Flow: `cli.py` (orchestration, args) -> `media.py` (probe / authoritative frame count / VFR detection) -> `segment.py` (frame-index ranges) -> `encode.py` (worker threads, `ffmpeg | aomenc` pipe) -> `mux.py` (concat + stream copy, zero video re-encode; non-Opus audio converted to Opus) -> `verify.py` (probe + full `-f framecrc` decode).
- Resume: `<output>.work/manifest.json`. IVF written as `seg_XXXXXX.ivf.part` then atomic `os.replace`; resume re-verifies size + SHA-256. Input signature (path/size/mtime_ns) or args-hash change invalidates and restarts. Re-run the same command to resume.
- Exit codes: 0 ok, 1 encoding/mux/validation failure (resumable), 2 config/media error (not resumable), 130 Ctrl-C.

## aomenc quirks (do not "fix")
- aomenc CLI varies by build; capability is probed at runtime via `aomenc --help`. Modern libaom (>= v1.0.0) has **no `--y4m` flag at all** — Y4M input is auto-detected from the `YUV4MPEG2` magic bytes (stdin and file alike). aomp always feeds Y4M.
- Some Windows builds (e.g. v3.14.1) crash (access violation) reading any stdin input in good-quality mode; file input works. So on Windows `--aomenc-input auto` defaults to per-segment `.y4m` file input; other platforms default to Y4M via stdin. The stdin-crash fallback (`_crash_like_failures` -> `--aomenc-input file`) remains a safety net for forced-stdin or non-Windows cases. Crash = exit code < 0 or >= 0xC0000000 (`cli.py:_crash_like_failures`).
- Rejected aomenc args (aomp manages them): `-o`/`--output-file`, `--y4m`, `--ivf`, `--obu`, `--limit`, `--pass`, `--fpf`; `--passes=3` unsupported; `--webm` stripped with a warning. 2-pass requires `--aomenc-input file` (pipe is rejected at startup). VFR input rejected (exit 2) unless `--allow-cfr-convert`.
- `--fast-count` trusts the container frame count and skips VFR detection — only for confirmed-CFR sources.

## Verified aomenc pitfalls (libaom v3.15.3 `daa4d0b`, 2026-12; full analysis: `docs/AOMENC-PITFALLS.md`)
- **Good-quality mode defaults to `-p 2`**; only `--rt` (realtime) and all-intra clamp to 1, and `--end-usage=q|vbr|cbr` never changes the pass count. A one-shot Y4M **pipe cannot be re-read**, so pass 2 encodes 0 frames while aomenc still exits **0** with a 32-byte IVF header. Three invariants now guard this — keep all three: (1) `encode.build_aomenc_cmd()` always appends `--passes=N` unless the user passed `-p`/`--passes` (`cfg.has_passes_arg`); (2) `cli.run()` rejects 2-pass over a pipe with `ConfigError` (exit 2) pointing at `--aomenc-input file`; (3) `encode.encode_segment()` counts IVF records (`encode.ivf_frame_count()`) and fails the segment unless the count equals `seg.frames`. Never weaken that check back to `getsize(tmp) == 0`.
- **libaom `MAX_NUM_THREADS = 64`** (`av1/encoder/enc_enums.h`). `util.auto_threads()` clamps the auto value (`cpu_count // workers`); an explicit over-limit `--threads N` or `--aomenc-args --threads=N` is a `ConfigError` at startup (exit 2), not a per-segment failure.
- IVF frame records are 4-byte size + **8-byte timestamp** + payload, so the stride is `12 + payload` (and the file starts with a 32-byte `DKIF` header).
- Neither pitfall is reachable through the stub suite as an actual aomenc behaviour or through Windows' default file input — verify pipe-path changes against a **real** aomenc on Linux.

## Tests
- Tests invoke `python -m aomp` with `--ffmpeg`/`--ffprobe`/`--aomenc` pointed at the stub; `--quiet` is always injected. Use `--keep-temp` to inspect `<output>.work` and read `manifest.json` for per-segment state.
- Stub env knobs: `AOMP_STUB_NO_Y4M=1` simulates a y4m-less build (exercises raw + y4m-sniffing paths); `AOMP_STUB_FAIL=<substr>` injects a failing segment (returns rc=3, not crash-like); `AOMP_STUB_EMPTY_IVF=<substr|1>` writes only a 32-byte IVF header and exits 0 (simulates aomenc's silent empty pass); `AOMP_STUB_ARGV_LOG=<path>` appends each invocation's argv as a JSON line so tests can assert the exact aomenc command.
- On Windows the runner generates `tests/aomenc-stub.cmd` (gitignored). `aomenc.exe` and `*.m2ts` at repo root are gitignored dev artifacts, not source.
