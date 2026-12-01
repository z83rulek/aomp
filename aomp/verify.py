"""Output validation with ffprobe + full decode."""

from __future__ import annotations

import json

from .util import parse_fraction, run_capture


def _count_framecrc_lines(out):
    n = 0
    for line in out.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line and line[0].isdigit():
            n += 1
    return n


def verify_output(cfg, media, out, container):
    report = {"ok": False, "checks": []}

    def check(name, ok, detail):
        report["checks"].append({"name": name, "ok": bool(ok), "detail": str(detail)})
        return ok

    rc, o, e = run_capture(
        [cfg.ffprobe, "-v", "error", "-print_format", "json",
         "-show_streams", "-show_format", out]
    )
    if rc != 0:
        check("probe", False, e.decode("utf-8", "replace").strip() or f"rc={rc}")
        return report
    data = json.loads(o.decode("utf-8", "replace"))
    fmt = data.get("format", {})
    streams = data.get("streams", [])

    expected_container = {"mkv": "matroska", "webm": "webm"}
    check("container", expected_container[container] in (fmt.get("format_name") or ""),
          fmt.get("format_name") or "?")

    videos = [s for s in streams if s.get("codec_type") == "video"]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not videos:
        check("video_stream", False, "no video stream")
        return report
    v = videos[0]
    check("codec", v.get("codec_name") == "av1", v.get("codec_name") or "?")
    check("dimensions", (v.get("width"), v.get("height")) == (media.width, media.height),
          f"{v.get('width')}x{v.get('height')} vs {media.width}x{media.height}")
    ofps = parse_fraction(v.get("avg_frame_rate"))
    if ofps and media.fps and media.fps > 0:
        diff = abs(float(ofps) - float(media.fps)) / float(media.fps)
        check("frame_rate", diff < 0.01, f"{v.get('avg_frame_rate')} vs {media.fps}")
    else:
        check("frame_rate", False, f"cannot parse fps {v.get('avg_frame_rate')!r}")

    check("audio_count", len(audios) == len(media.audio),
          f"{len(audios)} streams vs {len(media.audio)} expected")
    for i, (a, src) in enumerate(zip(audios, media.audio)):
        try:
            ch_ok = int(a.get("channels") or 0) == src.channels
            if src.codec.lower() == "opus":
                sr_ok = int(a.get("sample_rate") or 0) == src.sample_rate
            else:
                sr_ok = a.get("codec_name") == "opus" \
                    and int(a.get("sample_rate") or 0) == 48000
        except (ValueError, TypeError):
            sr_ok = ch_ok = False
        check(f"audio_{i}", sr_ok and ch_ok,
              f"{a.get('codec_name')} {a.get('sample_rate')}/{a.get('channels')} "
              f"vs {src.codec} {src.sample_rate}/{src.channels}")

    rc, o, e = run_capture(
        [cfg.ffmpeg, "-v", "error", "-i", out, "-map", "0:v:0", "-f", "framecrc", "-"]
    )
    n = _count_framecrc_lines(o)
    check("decode_and_frame_count", rc == 0 and n == media.frame_count,
          f"decoded {n} frames, expected {media.frame_count} (rc={rc})")

    odur = None
    try:
        odur = float(fmt.get("duration") or 0)
    except (ValueError, TypeError):
        pass
    # The container duration is the end of the *longest* track, which is usually
    # the audio: source priming plus the target codec's padding make it run a
    # little past the last video frame (measured 7-67 ms on real material). So
    # compare against whichever of the two references is larger, and allow two
    # frames or 250 ms - real damage (dropped frames, truncation) is seconds.
    if odur and media.frame_count > 0 and media.fps > 0:
        video_span = media.frame_count / float(media.fps)
        src_dur = float(getattr(media, "duration", 0) or 0)
        tol = max(2.0 / float(media.fps), 0.25)
        # The output may legitimately match either reference: the video-derived
        # span (e.g. after --allow-cfr-convert re-times the input) or the source
        # length (audio priming/padding makes the container a little longer than
        # the last video frame). Accept whichever is closer; a truncated or
        # frame-dropping output is far from both.
        best = abs(odur - video_span)
        if src_dur > 0:
            best = min(best, abs(odur - src_dur))
        check("duration", best <= tol,
              f"{odur:.4f} vs video {video_span:.4f} / source {src_dur:.4f} "
              f"(closest {best:.4f}, tol {tol:.4f})")
    else:
        check("duration", False, f"cannot compare durations ({odur!r}, frames={media.frame_count})")

    report["ok"] = all(c["ok"] for c in report["checks"])
    report["frame_count"] = n
    report["duration"] = odur
    return report
