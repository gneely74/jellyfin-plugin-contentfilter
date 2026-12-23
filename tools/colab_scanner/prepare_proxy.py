#!/usr/bin/env python3
"""Encode a lightweight 480p proxy video for fast Google Drive upload to Colab.

Shrinking a 3–20 GB 1080p/4K MKV to a ~200–400 MB 480p H.264 + 16 kHz mono AAC
proxy preserves exact PTS timestamps while making Drive upload and Colab
decoding dramatically faster without hurting Whisper, NudeNet, or VLM accuracy.
"""

from __future__ import annotations

import argparse
import platform
import subprocess
from pathlib import Path


def encode_proxy(input_path: str, output_path: str, height: int = 480, bitrate: str = "450k") -> Path:
    """Transcode a local video file into a compact proxy MP4.

    Automatically uses Apple ``h264_videotoolbox`` hardware encoding on macOS
    (typically 30–50x realtime) and falls back to ``libx264 -preset veryfast`` on
    Linux/Windows.

    Args:
        input_path: Path to the source MKV/MP4 video file.
        output_path: Destination path for the proxy MP4 (e.g. inside Google Drive).
        height: Output video height in pixels (width scales automatically).
        bitrate: Target video bitrate string (e.g. ``"450k"``).

    Returns:
        Resolved :class:`pathlib.Path` to the written proxy MP4.

    Raises:
        FileNotFoundError: If ``input_path`` does not exist.
        subprocess.CalledProcessError: If ``ffmpeg`` fails.
    """
    src = Path(input_path)
    if not src.exists():
        raise FileNotFoundError(f"Source video not found: {src}")

    dst = Path(output_path)
    dst.parent.mkdir(parents=True, exist_ok=True)

    # Prefer VideoToolbox on Apple Silicon / macOS for ~45x realtime proxy encoding.
    if platform.system() == "Darwin":
        vcodec_args = ["-c:v", "h264_videotoolbox", "-b:v", bitrate]
    else:
        vcodec_args = ["-c:v", "libx264", "-preset", "veryfast", "-b:v", bitrate]

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-vf",
        f"scale=-2:{height}",
        *vcodec_args,
        "-c:a",
        "aac",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "64k",
        "-movflags",
        "+faststart",
        str(dst),
    ]
    subprocess.run(cmd, check=True)
    return dst.resolve()


def main() -> None:
    """CLI entry point for encoding a Colab scanner proxy video."""
    parser = argparse.ArgumentParser(description="Create a lightweight 480p proxy MP4 for Colab scanning.")
    parser.add_argument("input", help="Path to source video file.")
    parser.add_argument("output", help="Destination proxy MP4 path (e.g. in Google Drive).")
    parser.add_argument("--height", type=int, default=480, help="Proxy height in pixels (default: 480).")
    parser.add_argument("--bitrate", default="450k", help="Target video bitrate (default: 450k).")
    args = parser.parse_args()

    out = encode_proxy(args.input, args.output, height=args.height, bitrate=args.bitrate)
    size_mb = out.stat().st_size / (1024 * 1024)
    print(f"Proxy ready: {out} ({size_mb:.1f} MB)")


if __name__ == "__main__":
    main()
