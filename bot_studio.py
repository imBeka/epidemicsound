"""
Telegram bot front-end for the Studio browser worker.

User sends a video -> we enqueue it -> the single browser worker drives
Epidemic Sound Studio (logged in as you) -> the soundtracked video comes back.

Run:  python login.py     # once, to sign in
      python bot_studio.py # then start the bot   (needs TELEGRAM_BOT_TOKEN)

Read the README first: automating Studio likely breaches Epidemic Sound's ToS,
and content soundtracked this way is generally NOT licensed for other users.
"""

from __future__ import annotations

import logging
import os
import tempfile
import uuid

# Load .env if present (no extra dependency needed)
_env = os.path.join(os.path.dirname(__file__), ".env")
if os.path.exists(_env):
    with open(_env) as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _, _v = _line.partition("=")
                os.environ.setdefault(_k.strip(), _v.strip())

from telegram import Update
from telegram.ext import (
    Application, CommandHandler, ContextTypes, MessageHandler, filters,
)

from studio_worker import Job, StudioSession, StudioWorker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("bot")

# Studio limits (from epidemicsound.com/tools/studio): MP4/MOV/WebM, <=4min, <=600MB
MAX_BYTES = 600 * 1024 * 1024
HEADLESS = os.environ.get("ES_HEADLESS", "1") != "0"


async def start(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🎬🎵 Send me a video (MP4/MOV/WebM, ≤4 min, ≤600 MB) and I'll run it "
        "through Epidemic Sound Studio and send back the soundtracked version.\n\n"
        "Jobs are processed one at a time."
    )


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    file_obj = msg.video or (msg.document if msg.document
                             and (msg.document.mime_type or "").startswith("video") else None)
    if not file_obj:
        return
    if file_obj.file_size and file_obj.file_size > MAX_BYTES:
        await msg.reply_text("⚠️ That's over Studio's 600 MB limit.")
        return

    work = tempfile.mkdtemp(prefix="studio_")
    video_path = os.path.join(work, f"in_{uuid.uuid4().hex[:8]}.mp4")
    out_path = os.path.join(work, "out.mp4")

    status = await msg.reply_text("⬇️ Downloading your video…")
    tg_file = await context.bot.get_file(file_obj.file_id)
    await tg_file.download_to_drive(video_path)

    worker: StudioWorker = context.application.bot_data["worker"]
    job = Job(chat_id=msg.chat_id, video_path=video_path, out_path=out_path,
              status_chat_id=status.chat_id, status_message_id=status.message_id)
    place = await worker.submit(job)
    await status.edit_text(f"🕒 Queued (position {place}). Soundtracking starts shortly…")


async def _post_init(app: Application) -> None:
    session = StudioSession(headless=HEADLESS)
    worker = StudioWorker(bot=app.bot, session=session)
    try:
        await worker.start()
    except Exception as e:  # noqa: BLE001
        log.error("Worker failed to start: %s", e)
        raise
    app.bot_data["worker"] = worker
    log.info("Studio worker ready.")


async def _post_shutdown(app: Application) -> None:
    worker = app.bot_data.get("worker")
    if worker:
        await worker.stop()


def main() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN (from @BotFather).")

    app = (Application.builder().token(token)
           .post_init(_post_init).post_shutdown(_post_shutdown).build())
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, handle_video))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
