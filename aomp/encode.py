"""Job queue, workers and segment encoding."""

from __future__ import annotations

import os
import subprocess
import threading
import time

from .util import kill_procs, sha256_file, tail


class JobCancelled(Exception):
    pass


class EncodeConfig:
    def __init__(self, **kw):
        self.stop_event = threading.Event()
        self.save_manifest = lambda: None
        for k, v in kw.items():
            setattr(self, k, v)


def format_time(t):
    return f"{t:.9f}"


def seg_input_file(cfg, idx):
    return os.path.join(cfg.segments_dir, f"seg_{idx:06d}.y4m")


def _seek_key(cfg, start_time):
    """Largest keyframe time <= start_time (with float tolerance), else 0."""
    best = 0.0
    for k in (getattr(cfg, "keyframes", None) or []):
        if k <= start_time + 1e-6 and k > best:
            best = k
    return best


def ivf_frame_count(path):
    """Count frame records in an IVF file; -1 if the file is not IVF.

    IVF layout: a 32-byte file header ('DKIF'), then per frame a 4-byte
    little-endian payload size, an 8-byte timestamp and the payload. aomenc
    happily exits 0 after writing just the 32-byte header (e.g. pass 2 of a
    one-shot pipe), so byte size alone proves nothing.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return -1
    if size < 32:
        return -1
    n = 0
    offset = 32
    with open(path, "rb") as f:
        if f.read(4) != b"DKIF":
            return -1
        while offset + 12 <= size:
            f.seek(offset)
            raw = f.read(4)
            if len(raw) < 4:
                break
            payload = int.from_bytes(raw, "little")
            if payload == 0:  # trailing zero-size record
                break
            n += 1
            offset += 12 + payload
    return n


def build_ffmpeg_cmd(cfg, seg):
    cmd = [cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    if cfg.strict:
        cmd += ["-i", cfg.input]
        cmd += ["-ss", format_time(seg.start_time)]
    elif getattr(cfg, "keyframes", None):
        # Fast keyframe seek + output-side residual discard. Plain input
        # seeking (-ss before -i) is not frame-accurate for streams whose
        # keyframes are non-IDR / open-GOP (drops frames and duplicates the
        # first decodable frame, causing periodic freeze in the output).
        kf = _seek_key(cfg, seg.start_time)
        cmd += ["-ss", format_time(kf)]
        cmd += ["-i", cfg.input]
        if seg.start_time - kf > 1e-9:
            cmd += ["-ss", format_time(seg.start_time - kf)]
    else:
        cmd += ["-ss", format_time(seg.start_time)]
        cmd += ["-i", cfg.input]
    cmd += ["-frames:v", str(seg.frames), "-an", "-sn", "-dn"]
    if cfg.deinterlace:
        cmd += ["-vf", "yadif"]
    cmd += ["-pix_fmt", cfg.pix_fmt]
    if cfg.file_input:
        cmd += ["-strict", "-1", "-f", "yuv4mpegpipe", seg_input_file(cfg, seg.index)]
    elif cfg.y4m_input:
        cmd += ["-strict", "-1", "-f", "yuv4mpegpipe", "-"]
    else:
        cmd += ["-f", "rawvideo", "-"]
    return cmd


def build_aomenc_cmd(cfg, out, idx):
    cmd = [cfg.aomenc]
    if cfg.file_input:
        if cfg.aomenc_has_y4m_flag:
            cmd += ["--y4m"]
        src = seg_input_file(cfg, idx)
    elif cfg.y4m_input:
        if cfg.aomenc_has_y4m_flag:
            cmd += ["--y4m"]
        src = "-"
    else:
        chroma_flag = {"420": "--i420", "422": "--i422", "444": "--i444"}.get(
            cfg.chroma, "--i420"
        )
        cmd += [
            chroma_flag,
            f"--width={cfg.width}",
            f"--height={cfg.height}",
            f"--fps={cfg.fps.numerator}/{cfg.fps.denominator}",
        ]
        if getattr(cfg, "bit_depth", 8) != 8:
            cmd.append(f"--input-bit-depth={cfg.bit_depth}")
        src = "-"
    cmd += ["--ivf", "-o", out]
    # aomenc's own default is 2 passes in good-quality AV1 mode, while a
    # one-shot pipe cannot be re-read for pass 2 (pass 2 then encodes 0 frames
    # and aomenc still exits 0). Always state the pass count so behaviour never
    # depends on the build default; an explicit user -p/--passes wins.
    if not getattr(cfg, "has_passes_arg", False):
        cmd.append(f"--passes={getattr(cfg, 'passes', 1)}")
    if getattr(cfg, "passes", 1) >= 2:
        cmd.append(f"--fpf={os.path.join(cfg.segments_dir, f'seg_{idx:06d}.fpf')}")
    cmd += cfg.aomenc_args
    if not cfg.has_threads_arg and cfg.threads is not None:
        cmd.append(f"--threads={cfg.threads}")
    cmd.append(src)
    return cmd


def _wait_checked(cfg, procs):
    while True:
        if cfg.stop_event.is_set():
            raise JobCancelled()
        if all(p.poll() is not None for p in procs):
            return [p.wait() for p in procs]
        time.sleep(0.2)


def encode_segment(cfg, seg, idx):
    tmp = os.path.join(cfg.segments_dir, f"seg_{idx:06d}.ivf.part")
    final = os.path.join(cfg.segments_dir, f"seg_{idx:06d}.ivf")
    fpf = os.path.join(cfg.segments_dir, f"seg_{idx:06d}.fpf")
    inp = seg_input_file(cfg, idx)
    log_ff = os.path.join(cfg.logs_dir, f"seg_{idx:06d}_ffmpeg.log")
    log_ao = os.path.join(cfg.logs_dir, f"seg_{idx:06d}_aomenc.log")
    for p in (tmp, fpf, inp):
        if os.path.exists(p):
            os.remove(p)
    t0 = time.time()
    try:
        fh = open(log_ff, "wb")
        ah = open(log_ao, "wb")
    except OSError as e:
        return False, f"cannot open log files: {e}", 0, 0.0, None, None
    try:
        if cfg.file_input:
            rc1, rc2 = _encode_file(cfg, seg, idx, tmp, inp, fh, ah)
        else:
            rc1, rc2 = _encode_pipe(cfg, seg, idx, tmp, fh, ah)
    except JobCancelled:
        raise
    finally:
        fh.close()
        ah.close()
    if rc1 != 0 or rc2 != 0:
        err = (
            f"ffmpeg rc={rc1}, aomenc rc={rc2}\n"
            f"--- aomenc log ---\n{tail(log_ao)}\n"
            f"--- ffmpeg log ---\n{tail(log_ff)}"
        )
        return False, err, 0, time.time() - t0, None, rc2
    if not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
        return False, "aomenc produced no output", 0, time.time() - t0, None, rc2
    got = ivf_frame_count(tmp)
    if got < 0:
        return False, (f"aomenc output is not a readable IVF file "
                       f"({os.path.getsize(tmp)} bytes)\n"
                       f"--- aomenc log ---\n{tail(log_ao)}"), 0, time.time() - t0, None, rc2
    if got != seg.frames:
        err = (
            f"aomenc wrote {got} frame(s), expected {seg.frames}"
            + (" (empty IVF: a 2-pass run cannot re-read a one-shot pipe)"
               if got == 0 and getattr(cfg, "passes", 1) > 1 else "")
            + f"\n--- aomenc log ---\n{tail(log_ao)}"
        )
        return False, err, 0, time.time() - t0, None, rc2
    os.replace(tmp, final)
    if os.path.exists(inp):
        os.remove(inp)
    size = os.path.getsize(final)
    sha = sha256_file(final)
    return True, "", seg.frames, time.time() - t0, {
        "path": final, "size": size, "sha256": sha,
    }, 0


def _encode_pipe(cfg, seg, idx, tmp, fh, ah):
    try:
        p1 = subprocess.Popen(
            build_ffmpeg_cmd(cfg, seg),
            stdout=subprocess.PIPE,
            stderr=fh,
            start_new_session=True,
        )
    except OSError as e:
        fh.write(f"cannot start ffmpeg: {e}".encode("utf-8", "replace"))
        fh.flush()
        return -1, -1
    try:
        p2 = subprocess.Popen(
            build_aomenc_cmd(cfg, tmp, idx),
            stdin=p1.stdout,
            stdout=ah,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as e:
        kill_procs([p1])
        ah.write(f"cannot start aomenc: {e}".encode("utf-8", "replace"))
        ah.flush()
        return -1, -1
    if p1.stdout:
        p1.stdout.close()
    try:
        rc1, rc2 = _wait_checked(cfg, [p1, p2])
    except JobCancelled:
        kill_procs([p1, p2])
        raise
    return rc1, rc2


def _encode_file(cfg, seg, idx, tmp, inp, fh, ah):
    try:
        p1 = subprocess.Popen(
            build_ffmpeg_cmd(cfg, seg),
            stdout=subprocess.DEVNULL,
            stderr=fh,
            start_new_session=True,
        )
    except OSError as e:
        fh.write(f"cannot start ffmpeg: {e}".encode("utf-8", "replace"))
        fh.flush()
        return -1, -1
    try:
        rc1 = _wait_checked(cfg, [p1])[0]
    except JobCancelled:
        kill_procs([p1])
        raise
    if rc1 != 0:
        return rc1, 0
    try:
        p2 = subprocess.Popen(
            build_aomenc_cmd(cfg, tmp, idx),
            stdin=subprocess.DEVNULL,
            stdout=ah,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as e:
        ah.write(f"cannot start aomenc: {e}".encode("utf-8", "replace"))
        ah.flush()
        return rc1, -1
    try:
        rc2 = _wait_checked(cfg, [p2])[0]
    except JobCancelled:
        kill_procs([p2])
        raise
    return rc1, rc2


class JobManager:
    def __init__(self, cfg, manifest, plan, progress):
        self.cfg = cfg
        self.manifest = manifest
        self.plan = plan
        self.progress = progress
        self.lock = threading.Lock()
        self.stats = {
            "done": 0,
            "failed": 0,
            "retries": {},
            "running": {},
            "frames_done": 0,
        }

    def _state(self, start):
        total = len(self.plan)
        pending = total - self.stats["done"] - self.stats["failed"] - len(self.stats["running"])
        return {
            "total": total,
            "done": self.stats["done"],
            "failed": self.stats["failed"],
            "pending": max(0, pending),
            "running": dict(self.stats["running"]),
            "frames_done": self.stats["frames_done"],
            "total_frames": sum(s.frames for s in self.plan),
            "elapsed": time.time() - start,
        }

    def _claim_pending(self, wid):
        with self.lock:
            for idx, s in enumerate(self.manifest["segments"]):
                if s["status"] == "pending":
                    s["status"] = "running"
                    s["error"] = ""
                    self.stats["running"][wid] = idx
                    self.cfg.save_manifest()
                    return idx
        return None

    def _worker(self, wid):
        while not self.cfg.stop_event.is_set():
            idx = self._claim_pending(wid)
            if idx is None:
                return
            try:
                ok, err, frames, secs, result, rc = encode_segment(self.cfg, self.plan[idx], idx)
            except JobCancelled:
                with self.lock:
                    self.manifest["segments"][idx]["status"] = "pending"
                    self.stats["running"].pop(wid, None)
                    self.cfg.save_manifest()
                return
            except Exception as e:
                with self.lock:
                    s = self.manifest["segments"][idx]
                    s["status"] = "failed"
                    s["error"] = f"internal error: {e}"
                    self.stats["running"].pop(wid, None)
                    self.stats["failed"] += 1
                    self.cfg.save_manifest()
                continue
            with self.lock:
                s = self.manifest["segments"][idx]
                self.stats["running"].pop(wid, None)
                if ok:
                    s["status"] = "done"
                    s["error"] = ""
                    s["exit_code"] = 0
                    s["encode_seconds"] = round(secs, 3)
                    s["encoded_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                    s["ivf"] = os.path.basename(result["path"])
                    s["size"] = result["size"]
                    s["sha256"] = result["sha256"]
                    self.stats["done"] += 1
                    self.stats["frames_done"] += frames
                else:
                    tries = self.stats["retries"].get(idx, 0) + 1
                    if tries <= self.cfg.max_retries:
                        self.stats["retries"][idx] = tries
                        s["status"] = "pending"
                        s["error"] = f"attempt {tries}: {err}"
                    else:
                        s["status"] = "failed"
                        s["error"] = err
                        s["exit_code"] = rc
                        self.stats["failed"] += 1
                self.cfg.save_manifest()

    def run(self):
        workers = max(1, self.cfg.workers)
        start = time.time()
        threads = [
            threading.Thread(target=self._worker, args=(w,), daemon=True)
            for w in range(workers)
        ]
        for t in threads:
            t.start()
        last = 0.0
        try:
            while any(t.is_alive() for t in threads):
                now = time.time()
                if now - last >= 0.5:
                    self.progress.render(self._state(start))
                    last = now
                time.sleep(0.2)
        except KeyboardInterrupt:
            self.cfg.stop_event.set()
            for t in threads:
                t.join(timeout=15)
            self.progress.render_final(self._state(start))
            raise
        for t in threads:
            t.join()
        self.progress.render_final(self._state(start))
        return self.stats
