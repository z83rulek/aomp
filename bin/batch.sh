#!/usr/bin/env bash
# aomp batch launcher: encode every video file in the given directories (top
# level only) and/or explicit files. For each input directory the outputs go to
# a sibling "<dirname>_out" folder (so same-named files in different dirs never
# collide); explicit files are written next to the source file. Existing
# outputs are skipped; failures are logged and the batch continues, with a
# failed-list file recording them so a re-run only encodes the missing ones.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="$DIR${PYTHONPATH:+:$PYTHONPATH}"

OUT_DIR=""
WORKERS="$(nproc 2>/dev/null || echo 1)"
AOMENC_ARGS="--cpu-used=6 --end-usage=q --cq-level=30"
LOG_FILE="batch.log"
FAILED_FILE="batch.failed.txt"
DRY_RUN=0
AOMP_FLAGS=()
EXTS=(mp4 mkv mov avi m4v ts m2ts webm wmv flv mpg mpeg vob)
INPUTS=()

usage() {
  cat <<'EOF'
usage: batch.sh [OPTIONS] [INPUT...]

Batch-encode videos with aomp. INPUT can be directories (scanned at the top
level only) and/or explicit files. Outputs go to a sibling "<dirname>_out"
folder per input directory (or next to the source file for explicit files);
existing outputs are skipped.

Options:
  -o, --out DIR        single output directory for all files (default: per
                       input directory, sibling "<dirname>_out")
  -w, --workers N      aomp workers per file (default: number of CPU cores)
  -x, --ext EXT        extra video extension to include (repeatable; default:
                       mp4 mkv mov avi m4v ts m2ts webm wmv flv mpg mpeg vob)
  -a, --aomenc-args S  replace the default aomenc args (default:
                       "--cpu-used=6 --end-usage=q --cq-level=30")
  --aomp-flag FLAG     extra flag passed through to every aomp call (repeatable)
  --dry-run            print the commands without running them
  --log FILE           log file (default: batch.log)
  --failed FILE        failed-inputs list (default: batch.failed.txt)
  -h, --help           show this help
EOF
}

log() { printf '%s\n' "$*" | tee -a "$LOG_FILE"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    -o|--out) OUT_DIR="$2"; shift 2 ;;
    -w|--workers) WORKERS="$2"; shift 2 ;;
    -x|--ext) EXTS+=("$2"); shift 2 ;;
    -a|--aomenc-args) AOMENC_ARGS="$2"; shift 2 ;;
    --aomp-flag) AOMP_FLAGS+=("$2"); shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --log) LOG_FILE="$2"; shift 2 ;;
    --failed) FAILED_FILE="$2"; shift 2 ;;
    -*) echo "unknown option: $1" >&2; exit 2 ;;
    *) INPUTS+=("$1"); shift ;;
  esac
done

if [[ ${#INPUTS[@]} -eq 0 ]]; then
  echo "no input given" >&2
  usage >&2
  exit 2
fi

find_args=()
for e in "${EXTS[@]}"; do
  if [[ ${#find_args[@]} -eq 0 ]]; then
    find_args=(-iname "*.$e")
  else
    find_args+=(-o -iname "*.$e")
  fi
done

ok=0
fail=0
skip=0

run_one() {
  local src="$1" dst="$2"
  if [[ -e "$dst" ]]; then
    log "SKIP $src (output exists: $dst)"
    skip=$((skip + 1))
    return
  fi
  mkdir -p "$(dirname "$dst")"
  local cmd=(python3 -m aomp "$src" -o "$dst" -w "$WORKERS" --quiet \
    --aomenc-args "$AOMENC_ARGS" "${AOMP_FLAGS[@]}")
  if (( DRY_RUN )); then
    printf '$ '
    printf '%q ' "${cmd[@]}"
    printf '\n'
    return
  fi
  if "${cmd[@]}"; then
    log "OK   $src -> $dst"
    ok=$((ok + 1))
  else
    local rc=$?
    if (( rc == 130 )); then
      log "INTERRUPTED at $src"
      exit 130
    fi
    log "FAIL $src -> $dst (rc=$rc)"
    printf '%s\n' "$src" >> "$FAILED_FILE"
    fail=$((fail + 1))
  fi
}

for input in "${INPUTS[@]}"; do
  if [[ -d "$input" ]]; then
    local_outdir="$(dirname "$input")/$(basename "$input")_out"
    [[ -n "$OUT_DIR" ]] && local_outdir="$OUT_DIR"
    mapfile -d '' -t files < <(
      find "$input" -maxdepth 1 -type f \( "${find_args[@]}" \) -print0 | sort -z
    ) || true
    if [[ ${#files[@]} -eq 0 ]]; then
      log "WARN no matching videos in $input"
      continue
    fi
    for f in "${files[@]}"; do
      base="$(basename "$f")"
      stem="${base%.*}"
      run_one "$f" "$local_outdir/$stem.av1.mkv"
    done
  elif [[ -f "$input" ]]; then
    local_outdir="$(dirname "$input")"
    [[ -n "$OUT_DIR" ]] && local_outdir="$OUT_DIR"
    base="$(basename "$input")"
    stem="${base%.*}"
    run_one "$input" "$local_outdir/$stem.av1.mkv"
  else
    log "WARN no such file or directory: $input"
  fi
done

log "done: ok=$ok failed=$fail skipped=$skip"
if (( fail > 0 )); then
  echo "failed inputs listed in $FAILED_FILE" >&2
  exit 1
fi
