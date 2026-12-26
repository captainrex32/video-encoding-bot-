import asyncio
import json
import os
import shlex
from collections import deque

PRESETS = {
    "fast": "-c:v libx264 -pix_fmt yuv420p -preset veryfast -crf 23 -c:a copy",
    "balanced": "-c:v libx264 -pix_fmt yuv420p -preset fast -crf 23 -c:a copy",
    "small": "-c:v libx265 -pix_fmt yuv420p -preset fast -crf 28 -tag:v hvc1 -c:a aac -b:a 96k",
    "720p": "-vf \"scale=-2:'min(720,ih)'\" -c:v libx264 -pix_fmt yuv420p -preset veryfast -crf 24 -c:a aac -b:a 128k",
}
DEFAULT_ARGS = PRESETS["fast"]


async def probe(path: str) -> dict:
    """Return duration, width and height. Missing values are 0."""
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration",
        "-of", "json", path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    try:
        data = json.loads(out)
    except ValueError:
        data = {}
    stream = (data.get("streams") or [{}])[0]
    try:
        duration = float(data.get("format", {}).get("duration", 0))
    except ValueError:
        duration = 0.0
    return {"duration": duration, "width": stream.get("width", 0), "height": stream.get("height", 0)}


async def make_thumbnail(video: str, thumb: str, duration: float):
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-v", "error", "-ss", str(duration / 10), "-i", video,
        "-frames:v", "1", "-vf", "scale=320:320:force_original_aspect_ratio=decrease", thumb,
    )
    await proc.wait()
    return thumb if os.path.exists(thumb) else None


async def encode_video(input_path, output_path, args=None, on_progress=None):
    """Encode, retrying with AAC if the source audio can't be copied into MP4."""
    args = args or DEFAULT_ARGS
    ok, error = await _run_ffmpeg(input_path, output_path, args, on_progress)
    if not ok and "-c:a copy" in args:
        args = args.replace("-c:a copy", "-c:a aac -b:a 128k")
        ok, error = await _run_ffmpeg(input_path, output_path, args, on_progress)
    return ok, error


async def _run_ffmpeg(input_path, output_path, args, on_progress):
    """Run FFmpeg without blocking the event loop. Returns (success, error_text)."""
    duration = (await probe(input_path))["duration"]
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-v", "error", "-progress", "pipe:1", "-nostats",
        "-i", input_path, *shlex.split(args),
        "-movflags", "+faststart", output_path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    errors = deque(maxlen=15)

    async def read_errors():
        async for line in proc.stderr:
            errors.append(line.decode(errors="replace").rstrip())

    async def read_progress():
        async for line in proc.stdout:
            key, _, value = line.decode().strip().partition("=")
            if key == "out_time_us" and value.isdigit() and duration and on_progress:
                await on_progress(min(int(value) / 1_000_000 / duration, 1.0))

    try:
        await asyncio.gather(read_errors(), read_progress())
        await proc.wait()
    finally:
        # Runs on /cancel too, so FFmpeg never keeps running in the background
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode == 0, "\n".join(errors)
