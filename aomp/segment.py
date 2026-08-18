"""Segment planning: frame-accurate boundaries."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction


@dataclass
class Segment:
    index: int
    start_frame: int
    end_frame: int
    start_time: float
    frames: int
    duration: float


def plan_segments(frame_count, fps, segment_duration=None, segment_frames=None):
    if segment_frames is not None:
        step = segment_frames
    else:
        step = max(1, int(round(float(fps) * (segment_duration if segment_duration else 60.0))))
    segs = []
    start = 0
    idx = 0
    while start < frame_count:
        end = min(start + step, frame_count)
        start_time = float(Fraction(start, 1) / fps)
        segs.append(
            Segment(
                index=idx,
                start_frame=start,
                end_frame=end,
                start_time=start_time,
                frames=end - start,
                duration=(end - start) / float(fps),
            )
        )
        start = end
        idx += 1
    return segs
