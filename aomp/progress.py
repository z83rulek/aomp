"""Minimal progress UI."""

from __future__ import annotations

import sys
import time

from .util import human_duration

BAR_WIDTH = 50
LINES = 4


class Progress:
    def __init__(self, enabled=True):
        self.tty = enabled and sys.stdout.isatty()
        self.last_summary = 0.0
        self.rendered = False

    def _format(self, state):
        total = state["total"] or 1
        done_count = state["done"] + state["failed"]
        pct = 100.0 * done_count / total
        filled = min(BAR_WIDTH, int(BAR_WIDTH * done_count / total))
        bar = "=" * filled
        if filled < BAR_WIDTH:
            bar += ">"
            bar += " " * (BAR_WIDTH - filled - 1)
        rate = 0.0
        if state["elapsed"] > 0:
            rate = state["frames_done"] / state["elapsed"]
        eta = ""
        if rate > 0:
            rem = max(0, state["total_frames"] - state["frames_done"]) / rate
            eta = human_duration(rem)
        active = ", ".join(f"seg {i}" for i in sorted(state["running"].values())) or "none"
        return (
            f"Segments: {state['total']}   Completed: {state['done']}   "
            f"Running: {len(state['running'])}   Pending: {state['pending']}   Failed: {state['failed']}\n"
            f"Frames: {state['frames_done']}/{state['total_frames']} ({pct:.0f}%)   "
            f"Speed: {rate:.2f} fps   ETA: {eta}\n"
            f"[{bar}] {pct:.0f}%\n"
            f"active: {active}\n"
        )

    def _rewind(self):
        """Move the cursor back to the first progress line and clear the block."""
        sys.stdout.write("\x1b[%dA" % LINES)
        for _ in range(LINES):
            sys.stdout.write("\x1b[2K\x1b[1B")
        sys.stdout.write("\x1b[%dA" % LINES)

    def render(self, state):
        if self.tty:
            if self.rendered:
                self._rewind()
            self.rendered = True
        else:
            now = time.time()
            if self.last_summary and now - self.last_summary < 5.0:
                return
            self.last_summary = now
        sys.stdout.write(self._format(state))
        sys.stdout.flush()

    def render_final(self, state):
        if self.tty and self.rendered:
            self._rewind()
            self.rendered = False
        sys.stdout.write(self._format(state))
        sys.stdout.flush()
