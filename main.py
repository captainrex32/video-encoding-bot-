import asyncio
import logging
import os
import shlex
import shutil
import tempfile
import time

from dotenv import load_dotenv
from pyrogram import Client, filters, idle
from pyrogram.types import Message

from ffmpeg_utils import DEFAULT_ARGS, PRESETS, encode_video, make_thumbnail, probe

load_dotenv("config.env")
load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SUDO_USERS = [int(uid) for uid in os.getenv("SUDO_USERS", "").replace(",", " ").split()]
WORK_DIR = os.getenv("DOWNLOAD_DIR", "./downloads")
CODE_FILE = "ffmpeg_custom.txt"
os.makedirs(WORK_DIR, exist_ok=True)

app = Client(
    "VideoEncoderBot",
    api_id=os.getenv("API_ID"),
    api_hash=os.getenv("API_HASH"),
    bot_token=os.getenv("BOT_TOKEN"),
)

allowed = filters.private & filters.user(SUDO_USERS)
queue = None          # created in main()
current_task = None   # the job being processed, used by /cancel


def get_args():
    if os.path.exists(CODE_FILE):
        with open(CODE_FILE) as f:
            return f.read().strip() or DEFAULT_ARGS
    return DEFAULT_ARGS


def save_args(args):
    with open(CODE_FILE, "w") as f:
        f.write(args)


def progress_reporter(status, label):
    """Edit the status message at most every 5 s to avoid Telegram flood limits."""
    last = 0.0

    async def report(fraction):
        nonlocal last
        if time.monotonic() - last < 5:
            return
        last = time.monotonic()
        filled = int(fraction * 10)
        try:
            await status.edit_text(f"{label}\n{'█' * filled}{'░' * (10 - filled)} {fraction:.0%}")
        except Exception as e:
            logger.debug("Progress update skipped: %s", e)

    return report


def transfer_reporter(status, label):
    report = progress_reporter(status, label)

    async def callback(done, total):
        if total:
            await report(done / total)

    return callback


@app.on_message(filters.command(["start", "help"]) & filters.private)
async def start(client, message: Message):
    await message.reply_text(
        "Send a video (or a video file) to encode it.\n\n"
        f"/preset {' | '.join(PRESETS)}\n"
        "/setcode <ffmpeg options>\n/getcode\n/reset\n/cancel\n/queue"
    )


@app.on_message(filters.command("preset") & allowed)
async def set_preset(client, message: Message):
    name = message.command[1].lower() if len(message.command) > 1 else ""
    if name not in PRESETS:
        await message.reply_text(f"Choose one of: {', '.join(PRESETS)}")
        return
    save_args(PRESETS[name])
    await message.reply_text(f"Preset set to {name}.")


@app.on_message(filters.command("setcode") & allowed)
async def set_code(client, message: Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.reply_text("Example: /setcode -c:v libx264 -crf 23 -preset fast")
        return
    try:
        shlex.split(parts[1])
    except ValueError as e:
        await message.reply_text(f"Couldn't read that: {e}")
        return
    save_args(parts[1])
    await message.reply_text(f"FFmpeg options set: {parts[1]}")


@app.on_message(filters.command("getcode") & allowed)
async def get_code(client, message: Message):
    await message.reply_text(get_args())


@app.on_message(filters.command("reset") & allowed)
async def reset(client, message: Message):
    if os.path.exists(CODE_FILE):
        os.remove(CODE_FILE)
    await message.reply_text("Back to the default settings.")


@app.on_message(filters.command("queue") & allowed)
async def show_queue(client, message: Message):
    await message.reply_text(f"Running: {int(current_task is not None)}, waiting: {queue.qsize()}")


@app.on_message(filters.command("cancel") & allowed)
async def cancel(client, message: Message):
    if current_task and not current_task.done():
        current_task.cancel()
        await message.reply_text("Cancelling the current job.")
    else:
        await message.reply_text("Nothing is running.")


@app.on_message((filters.video | filters.document) & allowed)
async def handle_video(client, message: Message):
    media = message.video or message.document
    if message.document and not (media.mime_type or "").startswith("video/"):
        return
    status = await message.reply_text(f"Queued. Jobs ahead: {queue.qsize() + int(current_task is not None)}")
    # Settings are captured now, so later /setcode doesn't change queued jobs
    await queue.put((message, status, get_args()))


async def process(client, message, status, args):
    media = message.video or message.document
    job_dir = tempfile.mkdtemp(dir=WORK_DIR)
    try:
        ext = os.path.splitext(media.file_name or "")[1] or ".mp4"
        source = os.path.abspath(os.path.join(job_dir, "input" + ext))
        output = os.path.abspath(os.path.join(job_dir, "output.mp4"))

        if not await message.download(file_name=source, progress=transfer_reporter(status, "Downloading")):
            await status.edit_text("Download failed.")
            return

        ok, error = await encode_video(source, output, args, progress_reporter(status, "Encoding"))
        if not ok:
            await status.edit_text(f"Encoding failed:\n{error[-3500:]}")
            return

        info = await probe(output)
        thumb = await make_thumbnail(output, os.path.join(job_dir, "thumb.jpg"), info["duration"])
        old, new = os.path.getsize(source), os.path.getsize(output)
        await client.send_video(
            message.chat.id,
            output,
            caption=f"{old / 1048576:.1f} MB → {new / 1048576:.1f} MB ({(new - old) / old:+.0%})",
            duration=int(info["duration"]),
            width=info["width"],
            height=info["height"],
            thumb=thumb,
            supports_streaming=True,
            progress=transfer_reporter(status, "Uploading"),
        )
        await status.delete()
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


async def worker(client):
    """One job at a time: parallel encodes are slower and can run out of memory."""
    global current_task
    while True:
        message, status, args = await queue.get()
        current_task = asyncio.create_task(process(client, message, status, args))
        try:
            await current_task
        except asyncio.CancelledError:
            await status.edit_text("Cancelled.")
        except Exception:
            logger.exception("Job failed")
            await status.edit_text("An error occurred while processing your video.")
        finally:
            current_task = None
            queue.task_done()


async def health(reader, writer):
    await reader.read(1024)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
    await writer.drain()
    writer.close()


async def main():
    global queue
    queue = asyncio.Queue()
    # Render web services must listen on $PORT
    if os.getenv("PORT"):
        await asyncio.start_server(health, "0.0.0.0", int(os.getenv("PORT")))
    async with app:
        task = asyncio.create_task(worker(app))
        await idle()
        task.cancel()


if __name__ == "__main__":
    app.run(main())
