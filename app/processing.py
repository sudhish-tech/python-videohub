"""FFmpeg pipeline: probe -> transcode to an HLS bitrate ladder -> thumbnail -> upload to storage.

Output layout in storage (key prefix ``videos/<id>/``):
    master.m3u8          adaptive playlist listing every rendition
    r720/index.m3u8      one media playlist per rendition (+ seg_000.ts, seg_001.ts, ...)
    thumb.jpg
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import db

log = logging.getLogger("videohub.processing")

# (height, video kbit/s). Only rungs not taller than the source are used, at most three.
LADDER = [(1080, 5000), (720, 2800), (480, 1400), (360, 800)]
AUDIO_KBPS = 128
SEGMENT_SECONDS = 6


class ProcessingError(Exception):
    pass


def probe(path: Path) -> dict:
    """Return duration/size info, or raise ValueError if the file has no decodable video stream."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
            capture_output=True, text=True, timeout=60, check=True).stdout
        data = json.loads(out)
    except (subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise ValueError("not a readable media file") from exc
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"
                  and s.get("width") and s.get("height")), None)
    if video is None:
        raise ValueError("file contains no video stream")
    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    if duration <= 0:
        raise ValueError("could not determine video duration")
    return {"duration": duration, "width": int(video["width"]), "height": int(video["height"])}


def pick_ladder(source_height: int) -> list[tuple[int, int]]:
    rungs = [r for r in LADDER if r[0] <= source_height][:3]
    return rungs or [(max(2, source_height - source_height % 2), LADDER[-1][1])]


def _run(cmd: list[str], timeout: int) -> None:
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=True)
    except subprocess.CalledProcessError as exc:
        raise ProcessingError(f"ffmpeg failed: {exc.stderr.strip()[-300:]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProcessingError("ffmpeg timed out") from exc


def transcode_hls(src: Path, out_dir: Path, info: dict, preset: str, timeout: int) -> list[tuple[int, int, int]]:
    """Create HLS renditions + master playlist. Returns [(height, width, kbps)]."""
    made = []
    for height, kbps in pick_ladder(info["height"]):
        rdir = out_dir / f"r{height}"
        rdir.mkdir(parents=True)
        _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
              "-map", "0:v:0", "-map", "0:a:0?",
              "-c:v", "libx264", "-preset", preset, "-profile:v", "main", "-pix_fmt", "yuv420p",
              "-vf", f"scale=-2:{height}", "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.1)}k",
              "-bufsize", f"{kbps * 2}k", "-sc_threshold", "0",
              "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})",
              "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-ac", "2",
              "-f", "hls", "-hls_time", str(SEGMENT_SECONDS), "-hls_playlist_type", "vod",
              "-hls_segment_filename", str(rdir / "seg_%03d.ts"), str(rdir / "index.m3u8")], timeout)
        width = round(info["width"] * height / info["height"] / 2) * 2
        made.append((height, width, kbps))
    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
    for height, width, kbps in made:
        lines += [f"#EXT-X-STREAM-INF:BANDWIDTH={(kbps + AUDIO_KBPS) * 1000},RESOLUTION={width}x{height}",
                  f"r{height}/index.m3u8"]
    (out_dir / "master.m3u8").write_text("\n".join(lines) + "\n")
    return made


def make_thumbnail(src: Path, dest: Path, duration: float, timeout: int) -> None:
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{min(1.0, duration / 2):.2f}",
          "-i", str(src), "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "4", str(dest)], timeout)


def upload_path(app, video_id: str) -> Path | None:
    matches = sorted((Path(app.config["DATA_DIR"]) / "uploads").glob(f"{video_id}.*"))
    return matches[0] if matches else None


def process_video(app, video_id: str) -> None:
    """Run the whole pipeline for one video and record the result in the database."""
    storage = app.extensions["storage"]
    conn = db.connect(app.config["DATABASE"])
    src = upload_path(app, video_id)
    work = Path(tempfile.mkdtemp(prefix=f"vh_{video_id}_"))
    prefix = f"videos/{video_id}/"
    try:
        if src is None:
            raise ProcessingError("uploaded file is missing")
        timeout = int(app.config["TRANSCODE_TIMEOUT"])
        info = probe(src)
        made = transcode_hls(src, work, info, app.config["FFMPEG_PRESET"], timeout)
        make_thumbnail(src, work / "thumb.jpg", info["duration"], timeout)

        total = 0
        for f in sorted(work.rglob("*")):
            if f.is_file():
                storage.put_file(f, prefix + f.relative_to(work).as_posix())
                total += f.stat().st_size

        cur = conn.execute(
            "UPDATE videos SET status='ready', error=NULL, duration=?, width=?, height=?, renditions=?, "
            "size_bytes=? WHERE id=?",
            (info["duration"], info["width"], info["height"], ",".join(str(h) for h, _, _ in made), total, video_id))
        conn.commit()
        if cur.rowcount == 0:  # deleted while we were working
            storage.delete_prefix(prefix)
        log.info("video %s ready (%s)", video_id, [h for h, _, _ in made])
    except Exception as exc:  # noqa: BLE001 - any failure must end up in the DB, not kill the worker
        log.exception("processing %s failed", video_id)
        msg = str(exc) if isinstance(exc, (ProcessingError, ValueError)) else f"{type(exc).__name__}: {exc}"
        conn.execute("UPDATE videos SET status='failed', error=? WHERE id=?", (msg[:300], video_id))
        conn.commit()
        try:
            storage.delete_prefix(prefix)
        except Exception:  # noqa: BLE001
            log.warning("cleanup of %s failed", prefix)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if src is not None:
            src.unlink(missing_ok=True)
        conn.close()


def submit(app, video_id: str) -> None:
    """Queue a video for processing (inline when PROCESS_SYNC is set, e.g. in tests)."""
    if app.config["PROCESS_SYNC"]:
        process_video(app, video_id)
    else:
        app.extensions["executor"].submit(process_video, app, video_id)


def requeue_unfinished(app) -> int:
    """After a restart, resume videos left in 'processing'; fail those whose upload is gone."""
    conn = db.connect(app.config["DATABASE"])
    ids = [r["id"] for r in conn.execute("SELECT id FROM videos WHERE status='processing'")]
    resumed = 0
    for vid in ids:
        if upload_path(app, vid):
            submit(app, vid)
            resumed += 1
        else:
            conn.execute("UPDATE videos SET status='failed', error='interrupted before processing' WHERE id=?", (vid,))
    conn.commit()
    conn.close()
    return resumed
