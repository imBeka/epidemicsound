"""
ffmpeg helpers: the part that actually *applies* audio to the video.

Epidemic Sound only gives you a track + a license. The muxing is done here,
locally, with ffmpeg. Nothing in this file needs Epidemic credentials.
"""

from __future__ import annotations

import json
import os
import subprocess


class MediaError(RuntimeError):
    pass


def _run(cmd: list) -> None:
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise MediaError(proc.stderr.decode("utf-8", "ignore")[-800:])


def probe_duration(video_path: str) -> float:
    """Return video duration in seconds."""
    out = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json",
         "-show_format", video_path],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if out.returncode != 0:
        raise MediaError("ffprobe failed: " + out.stderr.decode("utf-8", "ignore"))
    return float(json.loads(out.stdout)["format"]["duration"])


def has_audio_stream(video_path: str) -> bool:
    out = subprocess.run(
        ["ffprobe", "-v", "quiet", "-select_streams", "a",
         "-show_entries", "stream=index", "-of", "csv=p=0", video_path],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    return bool(out.stdout.strip())


def extract_frame(video_path: str, out_jpg: str, at: float | None = None,
                  max_bytes: int = 2_000_000) -> str:
    """
    Extract one representative JPEG frame (default: video midpoint).

    Epidemic's image-upload endpoint accepts JPEG only, max 2MB, so we scale
    down and step quality until the file fits.
    """
    if at is None:
        try:
            at = max(probe_duration(video_path) / 2.0, 0.0)
        except MediaError:
            at = 0.0

    for scale, q in [(1280, 3), (1024, 5), (720, 7), (480, 9)]:
        _run([
            "ffmpeg", "-y", "-ss", f"{at:.3f}", "-i", video_path,
            "-frames:v", "1",
            "-vf", f"scale='min({scale},iw)':-2",
            "-q:v", str(q), out_jpg,
        ])
        if os.path.getsize(out_jpg) <= max_bytes:
            return out_jpg
    return out_jpg  # best effort; caller may still try


def apply_music(video_path: str, audio_path: str, out_path: str,
                mode: str = "replace", music_volume: float = 1.0,
                original_volume: float = 0.3) -> str:
    """
    Put `audio_path` onto `video_path`, looping the audio if it's shorter than
    the video and trimming to the video's length. Video is stream-copied (fast).

    mode="replace"  -> drop original audio, use only the new track.
    mode="mix"      -> keep original audio (ducked) under the new track.
    """
    if mode == "mix" and has_audio_stream(video_path):
        flt = (
            f"[1:a]volume={music_volume}[m];"
            f"[0:a]volume={original_volume}[o];"
            f"[o][m]amix=inputs=2:duration=first:dropout_transition=0[a]"
        )
        cmd = [
            "ffmpeg", "-y", "-i", video_path,
            "-stream_loop", "-1", "-i", audio_path,
            "-filter_complex", flt,
            "-map", "0:v", "-map", "[a]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-shortest", out_path,
        ]
    else:
        cmd = [
            "ffmpeg", "-y", "-i", video_path,
            "-stream_loop", "-1", "-i", audio_path,
            "-filter_complex", f"[1:a]volume={music_volume}[a]",
            "-map", "0:v", "-map", "[a]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-shortest", out_path,
        ]
    _run(cmd)
    return out_path


def overlay_sfx(video_path: str, sfx_path: str, out_path: str,
                at: float = 0.0, sfx_volume: float = 1.0) -> str:
    """Layer a short SFX over the existing audio at offset `at` seconds."""
    delay_ms = int(at * 1000)
    if has_audio_stream(video_path):
        flt = (
            f"[1:a]volume={sfx_volume},adelay={delay_ms}|{delay_ms}[s];"
            f"[0:a][s]amix=inputs=2:duration=first:dropout_transition=0[a]"
        )
        amap = "[a]"
    else:
        flt = f"[1:a]volume={sfx_volume},adelay={delay_ms}|{delay_ms}[a]"
        amap = "[a]"
    _run([
        "ffmpeg", "-y", "-i", video_path, "-i", sfx_path,
        "-filter_complex", flt,
        "-map", "0:v", "-map", amap,
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-shortest", out_path,
    ])
    return out_path
