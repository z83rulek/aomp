"""Final assembly: concat AV1 segments + original audio/subs into a container."""

from __future__ import annotations

import os
from fractions import Fraction

from .media import stream_start_times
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


def _write_concat(manifest, segments_dir):
    list_path = os.path.join(segments_dir, "concat.txt")
    with open(list_path, "w", encoding="utf-8") as f:
        f.write(_concat_list(manifest, segments_dir))
    return list_path


def _audio_args(manifest, audio_bitrate=None):
    """Audio must be Opus for webm and pcm_bluray cannot be stored in mkv, so
    any non-Opus audio stream is re-encoded to Opus; Opus-only audio is copied.
    """
    audio = manifest.get("media", {}).get("audio") or []
    if not audio:
        return ["-c:a", "copy"]
    if all((a.get("codec") or "").lower() == "opus" for a in audio):
        return ["-c:a", "copy"]
    if audio_bitrate:
        return ["-c:a", "libopus", "-b:a", f"{audio_bitrate}k"]
    channels = max((a.get("channels") or 2) for a in audio)
    kbps = max(64, channels * 48)
    return ["-c:a", "libopus", "-b:a", f"{kbps}k"]


def _aspect_args(cfg):
    if cfg.sar and cfg.sar != Fraction(1, 1):
        dar = float(Fraction(cfg.sar.numerator * cfg.width, cfg.sar.denominator * cfg.height))
        return ["-aspect", f"{dar:.6f}"]
    return []


def _run(cfg, cmd, logname, out):
    log = os.path.join(cfg.logs_dir, logname)
    rc = run_checked(cmd, logfile=log)
    if rc != 0:
        raise MuxError(f"final muxing failed (rc={rc})\n{tail(log)}")
    if not os.path.exists(out) or os.path.getsize(out) == 0:
        raise MuxError("final muxing produced no output file")


def _base_cmd(cfg):
    return [
        cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-fflags", "+genpts",
    ]


def mux(cfg, manifest, out, container):
    """Mux the encoded segments, the original audio and any subtitles.

    Subtitles are attached in a second pass (see _mux_with_subtitles); everything
    else is a single pass.
    """
    subs = int((manifest.get("media") or {}).get("subtitle_count") or 0)
    if container == "mkv" and subs > 0:
        _mux_with_subtitles(cfg, manifest, out)
    else:
        _mux_single_pass(cfg, manifest, out, container)


def _mux_single_pass(cfg, manifest, out, container):
    list_path = _write_concat(manifest, cfg.segments_dir)
    cmd = _base_cmd(cfg)
    cmd += ["-f", "concat", "-safe", "0", "-i", list_path, "-i", cfg.input]
    cmd += ["-map", "0:v:0", "-map", "1:a?", "-map", "1:s?", "-map", "1:d?"]
    cmd += ["-map_chapters", "1", "-map_metadata", "1"]
    cmd += ["-c:v", "copy", "-c:s", "copy", "-c:d", "copy"]
    cmd += _audio_args(manifest, getattr(cfg, "audio_bitrate", None))
    cmd += _aspect_args(cfg)
    cmd += ["-r", str(cfg.fps)]
    cmd += ["-f", "matroska" if container == "mkv" else "webm", out]
    _run(cfg, cmd, "mux.log", out)


def _mux_with_subtitles(cfg, manifest, out):
    """Video+audio first, then attach subtitle/data streams in a second pass.

    Mixing sparse PGS packets into the same pass as the video/audio interleave
    leaves the muxer holding them until the end, where they start a new cluster
    with an older Timecode: the cluster order goes backwards (measured
    119.981s -> 0.876s on a 130s file), so the Cue index no longer matches the
    file and a player that seeks into the affected range decodes video without
    any audio (measured: 0 bytes of audio for seeks into 69-100s of a 1422s
    file). Dropping the subtitle mapping, or muxing in two passes, keeps the
    clusters monotonic and seeking intact.

    The subtitle input is shifted by (subtitle start_time - file start_time):
    ffmpeg normalises a subtitle-only input by the subtitle stream's own
    start_time, which lands PGS exactly that much early (measured 83 ms on the
    S2 material, where the first subtitle is 83 ms after the video starts).
    """
    list_path = _write_concat(manifest, cfg.segments_dir)
    step1 = os.path.join(cfg.segments_dir, "mux_video_audio.mkv")

    cmd = _base_cmd(cfg)
    cmd += ["-f", "concat", "-safe", "0", "-i", list_path, "-i", cfg.input]
    cmd += ["-map", "0:v:0", "-map", "1:a?"]
    cmd += ["-map_chapters", "1", "-map_metadata", "1"]
    cmd += ["-c:v", "copy"]
    cmd += _audio_args(manifest, getattr(cfg, "audio_bitrate", None))
    cmd += _aspect_args(cfg)
    cmd += ["-r", str(cfg.fps)]
    cmd += ["-f", "matroska", step1]
    _run(cfg, cmd, "mux_step1.log", step1)

    keep_step1 = True
    try:
        base, sub_start = stream_start_times(cfg.ffprobe, cfg.input)
        cmd = _base_cmd(cfg)
        cmd += ["-i", step1]
        if sub_start is not None:
            delta = sub_start - (base or 0.0)
            if abs(delta) > 0.001:
                cmd += ["-itsoffset", f"{delta:.6f}"]
        cmd += ["-i", cfg.input]
        cmd += ["-map", "0", "-map", "1:s?", "-map", "1:d?"]
        cmd += ["-map_chapters", "0", "-map_metadata", "0", "-c", "copy"]
        cmd += ["-f", "matroska", out]
        _run(cfg, cmd, "mux_step2.log", out)
        keep_step1 = False
    finally:
        # On failure the work directory is kept as well (resume), and
        # mux_step2.log refers to this file, so leave it for debugging.
        if not keep_step1 and os.path.exists(step1):
            os.remove(step1)
