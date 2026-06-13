"""
Telegram bot: send a video, get it back soundtracked with an Epidemic Sound
track matched to the video's content (Soundmatch), or with a sound effect.

Flow:
    video in
      -> extract a representative frame (ffmpeg)
      -> Soundmatch: upload frame, get matching tracks (Epidemic Partner API)
      -> show the suggestions as buttons
      -> on tap: download the track + mux it onto the video (ffmpeg)
      -> send the soundtracked video back

Run:  python bot.py     (set TELEGRAM_BOT_TOKEN, optionally EPIDEMIC_API_KEY)
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters,
)

import media
from epidemic import AudioSourceError, Track, get_audio_source

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger("epidemic-bot")

AUDIO = get_audio_source()

# Per-user job store: maps a short job id -> {video_path, frame_path, tracks, mix}
JOBS: dict[str, dict] = {}


def _anon_user_id(update: Update) -> str:
    """Stable anonymised id for Epidemic's x-partner-user-id (no name/email)."""
    raw = str(update.effective_user.id).encode()
    return "tg_" + hashlib.sha256(raw).hexdigest()[:24]


async def start(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    mode = ("⚠️ Running WITHOUT Epidemic credentials — using synthesized stub "
            "audio so you can test the pipeline. Set EPIDEMIC_API_KEY for real "
            "tracks." if not AUDIO.requires_credentials else
            "✅ Connected to Epidemic Sound Partner API.")
    await update.message.reply_text(
        "🎬🎵 *Soundtrack Bot*\n\n"
        "Send me a video and I'll match an Epidemic Sound track to it and send "
        "it back soundtracked.\n\n"
        "Commands:\n"
        "• Just send a video to get music suggestions\n"
        "• /sfx <keyword> (reply to a video) to add a sound effect\n"
        "• /privacy to delete your uploaded frames\n\n"
        f"{mode}",
        parse_mode="Markdown",
    )


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    file_obj = msg.video or msg.video_note or (
        msg.document if msg.document and (msg.document.mime_type or "").startswith("video") else None)
    if not file_obj:
        return

    user_id = _anon_user_id(update)
    work = tempfile.mkdtemp(prefix="sndtrk_")
    video_path = os.path.join(work, "input.mp4")

    status = await msg.reply_text("⬇️ Downloading video…")
    tg_file = await context.bot.get_file(file_obj.file_id)
    await tg_file.download_to_drive(video_path)

    try:
        await status.edit_text("🖼️ Extracting a frame…")
        frame_path = os.path.join(work, "frame.jpg")
        media.extract_frame(video_path, frame_path)

        await status.edit_text("🎧 Asking Epidemic Sound to match music…")
        tracks = AUDIO.match_by_frame(frame_path, user_id=user_id, limit=4)
    except (media.MediaError, AudioSourceError) as e:
        log.exception("processing failed")
        await status.edit_text(f"❌ Couldn't process that: {e}")
        return

    if not tracks:
        await status.edit_text("🤷 No track suggestions came back for that frame.")
        return

    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"video": video_path, "frame": frame_path,
                    "tracks": {t.id: t for t in tracks}, "user_id": user_id,
                    "mix": False}

    buttons = [[InlineKeyboardButton(t.label[:60], callback_data=f"pick:{job_id}:{t.id}")]
               for t in tracks]
    buttons.append([InlineKeyboardButton(
        "🔀 Keep original audio under the music", callback_data=f"mix:{job_id}")])
    await status.edit_text("Pick a track to apply:",
                           reply_markup=InlineKeyboardMarkup(buttons))


async def on_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    _, job_id, track_id = query.data.split(":", 2)
    job = JOBS.get(job_id)
    if not job:
        await query.edit_message_text("⌛ That job expired. Send the video again.")
        return

    track: Track = job["tracks"][track_id]
    await query.edit_message_text(f"⬇️ Downloading “{track.title}”…")
    work = os.path.dirname(job["video"])
    audio_path = os.path.join(work, "track.mp3")
    out_path = os.path.join(work, "out.mp4")

    try:
        AUDIO.download(track, audio_path, user_id=job["user_id"])
        await query.edit_message_text("🎬 Applying audio to your video…")
        media.apply_music(job["video"], audio_path, out_path,
                          mode="mix" if job["mix"] else "replace")
    except (media.MediaError, AudioSourceError) as e:
        log.exception("apply failed")
        await query.edit_message_text(f"❌ Failed to apply audio: {e}")
        return

    with open(out_path, "rb") as fh:
        await context.bot.send_video(
            chat_id=query.message.chat_id, video=fh,
            caption=f"🎵 {track.label}", supports_streaming=True)
    await query.edit_message_text("✅ Done.")
    JOBS.pop(job_id, None)


async def on_mix(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    job_id = query.data.split(":", 1)[1]
    job = JOBS.get(job_id)
    if job:
        job["mix"] = not job["mix"]
        await query.answer("Original audio will be kept under the music"
                           if job["mix"] else "Original audio will be replaced")
    else:
        await query.answer("Job expired.")


async def sfx(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/sfx <keyword> as a reply to a video — overlay a sound effect."""
    msg = update.message
    if not (msg.reply_to_message and (msg.reply_to_message.video or msg.reply_to_message.document)):
        await msg.reply_text("Reply to a video with /sfx <keyword>, e.g. /sfx whoosh")
        return
    query_text = " ".join(context.args) if context.args else "whoosh"
    user_id = _anon_user_id(update)

    work = tempfile.mkdtemp(prefix="sfx_")
    video_path = os.path.join(work, "input.mp4")
    status = await msg.reply_text(f"🔊 Finding “{query_text}” SFX…")
    src = msg.reply_to_message.video or msg.reply_to_message.document
    tg_file = await context.bot.get_file(src.file_id)
    await tg_file.download_to_drive(video_path)

    try:
        results = AUDIO.search_sfx(query_text, user_id=user_id, limit=1)
        if not results:
            await status.edit_text("🤷 No SFX found for that keyword.")
            return
        sfx_path = os.path.join(work, "sfx.mp3")
        AUDIO.download(results[0], sfx_path, user_id=user_id)
        out_path = os.path.join(work, "out.mp4")
        media.overlay_sfx(video_path, sfx_path, out_path, at=0.0)
    except (media.MediaError, AudioSourceError) as e:
        await status.edit_text(f"❌ {e}")
        return

    with open(out_path, "rb") as fh:
        await context.bot.send_video(chat_id=msg.chat_id, video=fh,
                                     caption=f"🔊 {results[0].label}")
    await status.edit_text("✅ Done.")


async def privacy(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    """Epidemic's Search-by-video terms require letting users delete frames."""
    AUDIO.delete_user_frames(_anon_user_id(update))
    await update.message.reply_text("🧹 Deleted all frames you uploaded.")


def main() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN (get one from @BotFather).")

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("sfx", sfx))
    app.add_handler(CommandHandler("privacy", privacy))
    app.add_handler(MessageHandler(
        filters.VIDEO | filters.VIDEO_NOTE | filters.Document.VIDEO, handle_video))
    app.add_handler(CallbackQueryHandler(on_pick, pattern=r"^pick:"))
    app.add_handler(CallbackQueryHandler(on_mix, pattern=r"^mix:"))

    log.info("Bot starting (credentials=%s)…", AUDIO.requires_credentials)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
