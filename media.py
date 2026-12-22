"""ffmpeg / ffprobe helpers: probe, make Telegram-friendly MP4, split by size, thumbnails."""
import glob
import json
import logging
import math
import os
from dataclasses import dataclass

from utils import run_cmd

log = logging.getLogger("media")


@dataclass
class Info:
    duration: int = 0
    width: int = 0
    height: int = 0
    vcodec: str = ""
    acodecs: tuple = ()


def _rotation(stream: dict) -> int:
    rot = (stream.get("tags") or {}).get("rotate")
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            rot = sd["rotation"]
    try:
        return int(float(rot)) % 360 if rot is not None else 0
    except (TypeError, ValueError):
        return 0


async def probe(cfg, path: str) -> Info:
    rc, out, err = await run_cmd(
        cfg.ffprobe_bin, "-v", "error", "-show_streams", "-show_format", "-of", "json", path, timeout=180
    )
    if rc != 0:
        raise RuntimeError(f"ffprobe failed: {err.strip()[:200]}")
    data = json.loads(out)
    info = Info()
    audio = []
    for s in data.get("streams", []):
        kind = s.get("codec_type")
        if kind == "video" and not (s.get("disposition") or {}).get("attached_pic") and not info.vcodec:
            info.vcodec = s.get("codec_name", "")
            info.width = int(s.get("width") or 0)
            info.height = int(s.get("height") or 0)
            if _rotation(s) in (90, 270):
                info.width, info.height = info.height, info.width
        elif kind == "audio":
            audio.append(s.get("codec_name", ""))
    info.acodecs = tuple(audio)
    dur = (data.get("format") or {}).get("duration")
    try:
        info.duration = int(float(dur)) if dur else 0
    except ValueError:
        info.duration = 0
    return info


async def prepare(cfg, path: str) -> str:
    """Return a path to an MP4 that Telegram can stream. Copies streams whenever possible (fast)."""
    info = await probe(cfg, path)
    ok_video = {"h264"} | ({"hevc"} if cfg.allow_hevc else set())
    v_ok = info.vcodec in ok_video
    a_ok = all(a in ("aac", "mp3") for a in info.acodecs)
    if path.lower().endswith(".mp4") and v_ok and a_ok:
        return path

    out = os.path.splitext(path)[0] + ".tg.mp4"
    cmd = [cfg.ffmpeg_bin, "-y", "-v", "error", "-i", path, "-map", "0:v:0", "-map", "0:a?", "-sn", "-dn"]
    if v_ok:
        cmd += ["-c:v", "copy"]
        if info.vcodec == "hevc":
            cmd += ["-tag:v", "hvc1"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"]
    cmd += ["-c:a", "copy"] if a_ok else ["-c:a", "aac", "-b:a", "160k"]
    cmd += ["-movflags", "+faststart", out]

    rc, _, err = await run_cmd(*cmd)
    if rc != 0 or not os.path.exists(out) or os.path.getsize(out) == 0:
        log.warning("remux/convert failed for %s: %s", os.path.basename(path), err.strip()[:300])
        if os.path.exists(out):
            os.remove(out)
        return path
    os.remove(path)
    return out


async def split(cfg, path: str, limit: int) -> list[str]:
    """Split into playable MP4 parts that are each <= limit bytes."""
    size = os.path.getsize(path)
    if size <= limit:
        return [path]
    info = await probe(cfg, path)
    if not info.duration:
        raise RuntimeError("file is larger than the Telegram limit and its duration is unknown, cannot split")

    base = os.path.splitext(path)[0]
    pattern = f"{base}.part%03d.mp4"
    found = glob.escape(base) + ".part*.mp4"
    seg = info.duration / math.ceil(size / (limit * 0.92))
    for _ in range(5):
        for old in glob.glob(found):
            os.remove(old)
        cmd = [
            cfg.ffmpeg_bin, "-y", "-v", "error", "-i", path,
            "-map", "0:v:0", "-map", "0:a?", "-sn", "-dn", "-c", "copy",
            "-f", "segment", "-segment_time", f"{seg:.2f}", "-reset_timestamps", "1",
            "-segment_format", "mp4", "-segment_format_options", "movflags=+faststart",
            pattern,
        ]
        rc, _, err = await run_cmd(*cmd)
        parts = sorted(glob.glob(found))
        if rc == 0 and parts and max(os.path.getsize(p) for p in parts) <= limit:
            os.remove(path)
            return parts
        log.info("split attempt too large or failed (%s), shrinking segments", err.strip()[:120])
        seg *= 0.8
    raise RuntimeError("could not split the video under the size limit")


async def make_thumb(cfg, path: str, out: str, duration: int):
    """Create a small JPEG thumbnail (<=320px). Returns the path or None."""
    vf = "scale='if(gt(iw,ih),320,-2)':'if(gt(iw,ih),-2,320)'"
    first = max(1.0, min(duration * 0.1, 30.0)) if duration else 1.0
    for ts in (first, 0.0):
        try:
            rc, _, _ = await run_cmd(
                cfg.ffmpeg_bin, "-y", "-v", "error", "-ss", f"{ts:.2f}", "-i", path,
                "-frames:v", "1", "-vf", vf, "-q:v", "5", out, timeout=180,
            )
        except Exception:
            rc = 1
        if rc == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
            return out
    return None
