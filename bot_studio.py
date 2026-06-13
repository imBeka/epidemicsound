"""
Telegram bot front-end for the Studio browser worker.

User sends a video -> bot asks for an optional description -> we enqueue it
-> the single browser worker drives Epidemic Sound Studio -> the soundtracked
video comes back.

Run:  python login.py        # once, to sign in
      python bot_studio.py   # then start the bot (needs TELEGRAM_BOT_TOKEN)

Set TELEGRAM_BOT_API_URL=http://localhost:8081/bot to use a self-hosted local
Bot API server (removes the 20 MB cloud download cap — required for large videos).

Read the README first: automating Studio likely breaches Epidemic Sound's ToS,
and content soundtracked this way is generally NOT licensed for other users.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import uuid
from typing import Optional

from telegram import Update
from telegram.ext import (
    Application, CommandHandler, ConversationHandler,
    ContextTypes, MessageHandler, filters,
)

from studio_worker import Job, StudioSession, StudioWorker

# Load .env if present (no extra dependency needed)
_env = os.path.join(os.path.dirname(__file__), ".env")
if os.path.exists(_env):
    with open(_env) as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _, _v = _line.partition("=")
                os.environ.setdefault(_k.strip(), _v.strip())

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("bot")

# Studio limits: MP4/MOV/WebM, ≤4 min, ≤600 MB
MAX_BYTES = 600 * 1024 * 1024
HEADLESS = os.environ.get("ES_HEADLESS", "1") != "0"

# ConversationHandler state
ASKING_DESCRIPTION = 1


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

async def start(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🎬🎵 Send me a video (MP4/MOV/WebM, ≤4 min, ≤600 MB) and I'll run it "
        "through Epidemic Sound Studio and send back the soundtracked version.\n\n"
        "After you send the video I'll ask for an optional description — "
        "use /skip to proceed without one, or /cancel to abort."
    )


# ---------------------------------------------------------------------------
# Conversation: video → optional description → submit
# ---------------------------------------------------------------------------

async def receive_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    file_obj = msg.video or (
        msg.document
        if msg.document and (msg.document.mime_type or "").startswith("video")
        else None
    )
    if not file_obj:
        return ConversationHandler.END

    if file_obj.file_size and file_obj.file_size > MAX_BYTES:
        await msg.reply_text("⚠️ That's over Studio's 600 MB limit.")
        return ConversationHandler.END

    work = tempfile.mkdtemp(prefix="studio_")
    video_path = os.path.join(work, f"in_{uuid.uuid4().hex[:8]}.mp4")
    out_path = os.path.join(work, "out.mp4")

    status = await msg.reply_text("⬇️ Downloading your video…")
    tg_file = await context.bot.get_file(file_obj.file_id, read_timeout=120)
    await tg_file.download_to_drive(video_path, read_timeout=120)
    await status.delete()

    context.user_data["pending"] = {
        "chat_id": msg.chat_id,
        "video_path": video_path,
        "out_path": out_path,
        "work": work,
    }

    await msg.reply_text(
        "Got it! Add a description for the soundtrack "
        "(or /skip to proceed without one, /cancel to abort):"
    )
    return ASKING_DESCRIPTION


async def receive_description(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    description = (update.message.text or "").strip() or None
    return await _submit_pending(update, context, description=description)


async def skip_description(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await _submit_pending(update, context, description=None)


async def timeout_description(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    # Auto-submit without description so the already-downloaded video isn't lost.
    return await _submit_pending(update, context, description=None)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    pending = context.user_data.pop("pending", None)
    if pending:
        shutil.rmtree(pending["work"], ignore_errors=True)
    await update.message.reply_text("Cancelled.")
    return ConversationHandler.END


async def _submit_pending(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    description: Optional[str],
) -> int:
    pending = context.user_data.pop("pending", None)
    if not pending:
        return ConversationHandler.END

    status = await update.message.reply_text("🕒 Queuing…")
    worker: StudioWorker = context.application.bot_data["worker"]
    job = Job(
        chat_id=pending["chat_id"],
        video_path=pending["video_path"],
        out_path=pending["out_path"],
        status_chat_id=status.chat_id,
        status_message_id=status.message_id,
        description=description,
    )
    place = await worker.submit(job)
    await status.edit_text(
        f"🕒 Queued (position {place}). Soundtracking starts shortly…"
    )
    return ConversationHandler.END


# ---------------------------------------------------------------------------
# Bot lifecycle
# ---------------------------------------------------------------------------

async def _post_init(app: Application) -> None:
    session = StudioSession(headless=HEADLESS)
    worker = StudioWorker(bot=app.bot, session=session)
    try:
        await worker.start()
    except Exception as e:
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

    builder = (
        Application.builder()
        .token(token)
        # The local Bot API server downloads files from Telegram's CDN on first
        # access, which can be slow for large videos. Raise the read timeout so
        # get_file() and download_to_drive() don't time out on big files.
        .read_timeout(120)
        .write_timeout(120)
        .connect_timeout(30)
    )

    # Use self-hosted local Bot API server when configured (removes 20 MB cap).
    api_url = os.environ.get("TELEGRAM_BOT_API_URL", "").strip()
    if api_url:
        builder = builder.base_url(api_url).local_mode(True)
        log.info("Using local Bot API server: %s", api_url)

    app = builder.post_init(_post_init).post_shutdown(_post_shutdown).build()

    conv = ConversationHandler(
        entry_points=[
            MessageHandler(filters.VIDEO | filters.Document.VIDEO, receive_video),
        ],
        states={
            ASKING_DESCRIPTION: [
                CommandHandler("skip", skip_description),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_description),
            ],
            ConversationHandler.TIMEOUT: [
                MessageHandler(filters.ALL, timeout_description),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        conversation_timeout=120,   # seconds; requires apscheduler (installed via [job-queue])
        allow_reentry=True,
    )

    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(conv)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
