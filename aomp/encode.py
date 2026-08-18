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


def build_ffmpeg_cmd(cfg, seg):
    cmd = [cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    if not cfg.strict:
        cmd += ["-ss", format_time(seg.start_time)]
    cmd += ["-i", cfg.input]
    if cfg.strict:
        cmd += ["-ss", format_time(seg.start_time)]
    cmd += ["-frames:v", str(seg.frames), "-an", "-sn", "-dn"]
    if cfg.deinterlace:
        cmd += ["-vf", "yadif"]
    cmd += ["-pix_fmt", cfg.pix_fmt, "-strict", "-1", "-f", "yuv4mpegpipe", "-"]
    return cmd


def build_aomenc_cmd(cfg, out):
    cmd = [cfg.aomenc, "--y4m", "-", "--ivf", "-o", out]
    cmd += cfg.aomenc_args
    if not cfg.has_threads_arg and cfg.threads is not None:
        cmd.append(f"--threads={cfg.threads}")
    return cmd


def encode_segment(cfg, seg, idx):
    tmp = os.path.join(cfg.segments_dir, f"seg_{idx:06d}.ivf.part")
    final = os.path.join(cfg.segments_dir, f"seg_{idx:06d}.ivf")
    log_ff = os.path.join(cfg.logs_dir, f"seg_{idx:06d}_ffmpeg.log")
    log_ao = os.path.join(cfg.logs_dir, f"seg_{idx:06d}_aomenc.log")
    if os.path.exists(tmp):
        os.remove(tmp)
    t0 = time.time()
    try:
        fh = open(log_ff, "wb")
        ah = open(log_ao, "wb")
    except OSError as e:
        return False, f"cannot open log files: {e}", 0, 0.0, None
    p1 = p2 = None
    try:
        p1 = subprocess.Popen(
            build_ffmpeg_cmd(cfg, seg),
            stdout=subprocess.PIPE,
            stderr=fh,
            start_new_session=True,
        )
    except OSError as e:
        fh.close()
        ah.close()
        return False, f"cannot start ffmpeg: {e}", 0, time.time() - t0, None
    try:
        p2 = subprocess.Popen(
            build_aomenc_cmd(cfg, tmp),
            stdin=p1.stdout,
            stdout=ah,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as e:
        kill_procs([p1])
        fh.close()
        ah.close()
        return False, f"cannot start aomenc: {e}", 0, time.time() - t0, None
    if p1.stdout:
        p1.stdout.close()
    try:
        while True:
            if cfg.stop_event.is_set():
                raise JobCancelled()
            if p1.poll() is not None and p2.poll() is not None:
                break
            time.sleep(0.2)
        rc1 = p1.wait()
        rc2 = p2.wait()
    except JobCancelled:
        kill_procs([p1, p2])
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
        return False, err, 0, time.time() - t0, None
    if not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
        return False, "aomenc produced no output", 0, time.time() - t0, None
    os.replace(tmp, final)
    size = os.path.getsize(final)
    sha = sha256_file(final)
    return True, "", seg.frames, time.time() - t0, {"path": final, "size": size, "sha256": sha}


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
                ok, err, frames, secs, result = encode_segment(self.cfg, self.plan[idx], idx)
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
