"""Media analysis via ffprobe."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from fractions import Fraction

from .util import parse_fraction, probe_threads, run_capture


class MediaError(Exception):
    pass


@dataclass
class AudioStream:
    index: int
    codec: str
    sample_rate: int
    channels: int


@dataclass
class MediaInfo:
    path: str
    size: int
    mtime_ns: int
    container: str
    duration: float
    video_codec: str
    width: int
    height: int
    pix_fmt: str
    field_order: str
    fps: Fraction
    avg_frame_rate: Fraction
    r_frame_rate: Fraction
    nb_frames: int = 0
    sar: Fraction | None = None
    color_primaries: str | None = None
    color_transfer: str | None = None
    color_space: str | None = None
    color_range: str | None = None
    audio: list[AudioStream] = field(default_factory=list)
    subtitle_count: int = 0
    chapters: int = 0
    frame_count: int = 0
    vfr: bool = False


def _parse_ratio(s):
    if not s:
        return None
    return parse_fraction(s.replace(":", "/"))


def probe_input(ffprobe, path):
    st = os.stat(path)
    cmd = [
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_streams", "-show_format", "-show_chapters", path,
    ]
    rc, out, err = run_capture(cmd)
    if rc != 0:
        raise MediaError(
            "ffprobe failed on %s:\n%s" % (path, err.decode("utf-8", "replace").strip())
        )
    data = json.loads(out.decode("utf-8", "replace"))
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    video = None
    audio = []
    subs = 0
    for s in streams:
        t = s.get("codec_type")
        if t == "video" and video is None:
            video = s
        elif t == "audio":
            audio.append(s)
        elif t == "subtitle":
            subs += 1
    if video is None:
        raise MediaError("no video stream found in input")

    try:
        duration = float(fmt.get("duration") or video.get("duration") or 0)
    except (ValueError, TypeError):
        duration = 0.0
    if duration <= 0:
        raise MediaError("could not determine input duration")

    avg = parse_fraction(video.get("avg_frame_rate"))
    r = parse_fraction(video.get("r_frame_rate"))
    fps = avg if (avg and avg > 0) else (r if (r and r > 0) else None)
    if fps is None or fps <= 0:
        raise MediaError("could not determine input frame rate")
    vfr = bool(avg and r and r > 0 and avg != r)

    try:
        nb_frames = int(video.get("nb_frames") or 0)
    except (ValueError, TypeError):
        nb_frames = 0

    sar = _parse_ratio(video.get("sample_aspect_ratio"))
    if sar is not None and sar == Fraction(0):
        sar = None

    def _int(v):
        try:
            return int(v)
        except (ValueError, TypeError):
            return 0

    return MediaInfo(
        path=os.path.abspath(path),
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        container=fmt.get("format_name") or "",
        duration=duration,
        video_codec=video.get("codec_name") or "?",
        width=_int(video.get("width")),
        height=_int(video.get("height")),
        pix_fmt=video.get("pix_fmt") or "",
        field_order=video.get("field_order") or "unknown",
        fps=fps,
        avg_frame_rate=avg or fps,
        r_frame_rate=r or fps,
        nb_frames=nb_frames,
        sar=sar,
        color_primaries=video.get("color_primaries"),
        color_transfer=video.get("color_transfer"),
        color_space=video.get("color_space"),
        color_range=video.get("color_range"),
        audio=[
            AudioStream(
                index=s.get("index", -1),
                codec=s.get("codec_name") or "?",
                sample_rate=_int(s.get("sample_rate")),
                channels=_int(s.get("channels")),
            )
            for s in audio
        ],
        subtitle_count=subs,
        chapters=len(data.get("chapters") or []),
        vfr=vfr,
    )


def stream_start_times(ffprobe, path):
    """Return (file_start, subtitle_start) from the container headers.

    subtitle_start is None when the input has no subtitle stream. The muxer uses
    the difference to keep copied subtitles aligned when they are attached in a
    second pass (see mux._mux_with_subtitles): ffmpeg normalises a subtitle-only
    input by the subtitle stream's own start_time, so without the shift PGS
    lands (subtitle_start - file_start) too early.
    """
    cmd = [
        ffprobe, "-v", "error",
        "-show_entries", "format=start_time:stream=codec_type,start_time",
        "-of", "json", path,
    ]
    rc, out, err = run_capture(cmd)
    if rc != 0:
        return 0.0, None

    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    data = json.loads(out.decode("utf-8", "replace"))
    streams = data.get("streams") or []
    base = _num((data.get("format") or {}).get("start_time"))
    if base is None:
        others = [_num(s.get("start_time")) for s in streams
                  if s.get("codec_type") != "subtitle"]
        others = [v for v in others if v is not None]
        base = min(others) if others else 0.0
    sub = None
    for s in streams:
        if s.get("codec_type") == "subtitle":
            sub = _num(s.get("start_time"))
            break
    return base, sub


def keyframe_times(ffprobe, path):
    """Return (video_start_time, [relative keyframe times in seconds]).

    Container-level packet scan (no decode). Relative to the video stream's
    start time, matching the coordinate ffmpeg's input `-ss` uses. Returns
    ([], start) when keyframes cannot be determined; callers then fall back
    to plain input seeking.
    """
    cmd = [
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=start_time:packet=pts_time,flags",
        "-of", "json", path,
    ]
    rc, out, err = run_capture(cmd)
    if rc != 0:
        return 0.0, []
    data = json.loads(out.decode("utf-8", "replace"))
    start = 0.0
    streams = data.get("streams") or []
    if streams and streams[0].get("start_time"):
        try:
            start = float(streams[0]["start_time"])
        except (ValueError, TypeError):
            start = 0.0
    kfs = []
    for p in data.get("packets", []):
        if "K" not in (p.get("flags") or ""):
            continue
        try:
            pts = float(p["pts_time"])
        except (KeyError, ValueError, TypeError):
            continue
        kfs.append(pts - start)
    return start, kfs


def count_frames(ffprobe, path):
    cmd = [
        ffprobe, "-v", "error", "-threads", str(probe_threads()),
        "-count_frames",
        "-select_streams", "v:0",
        "-show_entries", "stream=nb_read_frames",
        "-of", "default=nw=1:nk=1", path,
    ]
    rc, out, err = run_capture(cmd)
    if rc != 0:
        raise MediaError(
            "frame count failed:\n%s" % err.decode("utf-8", "replace").strip()
        )
    txt = out.decode("utf-8", "replace").strip()
    # ffprobe prints the entry once per matching section: MPEG-TS inputs expose
    # their streams both under programs[] and at the top level, so the same
    # count is emitted twice. Accept repeated identical values, reject conflicts.
    vals = {line.strip() for line in txt.splitlines() if line.strip()}
    if len(vals) != 1:
        raise MediaError("could not determine frame count (ffprobe returned %r)"
                         % sorted(vals))
    txt = vals.pop()
    if not txt.isdigit():
        raise MediaError("could not determine frame count (ffprobe returned %r)" % txt)
    return int(txt)


def _vfr_from_pts(pts):
    """Detect VFR from presentation-order frame timestamps.

    CFR timestamps still jitter by up to ~1ms because of container timebase
    quantization (e.g. 24fps stored as alternating 41/42ms), so we compare
    against the median delta with a tolerance that scales with the frame rate.
    """
    if len(pts) < 3:
        return False
    deltas = [pts[i + 1] - pts[i] for i in range(len(pts) - 1)]
    med = sorted(deltas)[len(deltas) // 2]
    tol = max(0.002, 0.05 * med)
    dev = sum(1 for d in deltas if abs(d - med) > tol)
    return dev / len(deltas) > 0.01


def analyze_frames(ffprobe, path):
    """Decode the video once; return (frame_count, is_vfr).

    frame_count comes from -count_frames (authoritative). is_vfr is derived from
    presentation-order frame timestamps, which are immune to b-frame reordering.
    Decoding is parallelised with -threads (see util.probe_threads) because
    ffprobe would otherwise decode with a single thread.
    """
    cmd = [
        ffprobe, "-v", "error", "-threads", str(probe_threads()),
        "-count_frames", "-select_streams", "v:0",
        "-show_entries", "stream=nb_read_frames:frame=pts_time",
        "-of", "json", path,
    ]
    rc, out, err = run_capture(cmd)
    if rc != 0:
        raise MediaError(
            "frame analysis failed:\n%s" % err.decode("utf-8", "replace").strip()
        )
    data = json.loads(out.decode("utf-8", "replace"))
    try:
        frame_count = int(data["streams"][0].get("nb_read_frames") or 0)
    except (KeyError, IndexError, ValueError, TypeError):
        frame_count = 0
    pts = []
    for f in data.get("frames", []):
        pts_time = f.get("pts_time")
        if pts_time is not None:
            try:
                pts.append(float(pts_time))
            except (ValueError, TypeError):
                pass
    if frame_count <= 0 and pts:
        frame_count = len(pts)
    if frame_count <= 0:
        raise MediaError("could not determine frame count (no decodable frames)")
    return frame_count, _vfr_from_pts(pts)


CHROMA_OF = {
    "yuv420p": "420", "yuvj420p": "420", "yuv420p9le": "420",
    "yuv420p10le": "420", "yuv420p12le": "420",
    "yuv422p": "422", "yuvj422p": "422", "yuv422p9le": "422",
    "yuv422p10le": "422", "yuv422p12le": "422",
    "yuv444p": "444", "yuvj444p": "444", "yuv444p9le": "444",
    "yuv444p10le": "444", "yuv444p12le": "444",
}

DEPTH_OF = {
    "yuv420p": 8, "yuvj420p": 8, "yuv422p": 8, "yuvj422p": 8,
    "yuv444p": 8, "yuvj444p": 8,
    "yuv420p9le": 9, "yuv422p9le": 9, "yuv444p9le": 9,
    "yuv420p10le": 10, "yuv422p10le": 10, "yuv444p10le": 10,
    "yuv420p12le": 12, "yuv422p12le": 12, "yuv444p12le": 12,
}


def resolve_pix_fmt(source_pix_fmt, target_depth=None):
    """Return (ffmpeg -pix_fmt value, bit depth, warning note)."""
    chroma = CHROMA_OF.get(source_pix_fmt)
    if chroma is None:
        return "yuv420p", 8, (
            "unsupported pixel format %r; converting to yuv420p" % source_pix_fmt
        )
    depth = DEPTH_OF.get(source_pix_fmt, 8)
    target = target_depth if target_depth else depth
    name = "yuv%sp" % chroma if target == 8 else "yuv%sp%dle" % (chroma, target)
    note = ""
    if target != depth:
        note = "converting %s (%d-bit) to %s (%d-bit)" % (source_pix_fmt, depth, name, target)
    return name, target, note
