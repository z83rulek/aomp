"""Manifest handling for resume support."""

from __future__ import annotations

import hashlib
import json
import os
import time

from .util import atomic_write

MANIFEST_VERSION = 1


def input_signature(path):
    st = os.stat(path)
    return {
        "path": os.path.abspath(path),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
    }


def args_hash(encode_cfg):
    payload = json.dumps(
        {
            "aomenc_args": encode_cfg.get("aomenc_args", []),
            "threads": encode_cfg.get("threads"),
            "pix_fmt": encode_cfg.get("pix_fmt"),
            "strict": encode_cfg.get("strict"),
            "deinterlace": encode_cfg.get("deinterlace"),
            "y4m": encode_cfg.get("y4m"),
            "passes": encode_cfg.get("passes"),
            "seek": "keyframe" if encode_cfg.get("keyframes") else "plain",
            "plan": encode_cfg.get("plan"),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load(path):
    with open(path, "r", encoding="utf-8") as f:
        m = json.load(f)
    if m.get("version") != MANIFEST_VERSION:
        raise ValueError("manifest version mismatch; start over with --fresh")
    return m


def save(path, manifest):
    atomic_write(path, json.dumps(manifest, indent=2, ensure_ascii=False))


def new(input_path):
    return {
        "version": MANIFEST_VERSION,
        "tool": "aomp",
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "input": input_signature(input_path),
        "media": {},
        "encode": {},
        "plan": {"segment_duration": None, "segment_frames": None, "segments": []},
        "segments": [],
        "final": {"status": "pending", "output": "", "error": ""},
    }


def compatible(existing, input_path, encode_hash, plan):
    if existing.get("input") != input_signature(input_path):
        return False
    if existing.get("encode", {}).get("args_hash") != encode_hash:
        return False
    cur = existing.get("plan", {}).get("segments", [])
    want = [(s.start_frame, s.end_frame) for s in plan]
    have = [(s.get("start_frame"), s.get("end_frame")) for s in cur]
    return have == want
