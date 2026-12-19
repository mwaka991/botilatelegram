import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env.local")
load_dotenv(BASE_DIR / ".env")
from telegram import Bot
from telegram.error import (
    BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut,
)


BOT_TOKEN = os.getenv("BOT_TOKEN", "")


def new_bot():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not configured")
    return Bot(token=BOT_TOKEN)


async def get_chat(chat_id):
    bot = new_bot()
    initialized = False
    try:
        await bot.initialize()
        initialized = True
        chat = await bot.get_chat(chat_id)
        return {
            "id": str(chat.id),
            "title": chat.title or chat.username or str(chat.id),
            "username": chat.username,
            "chat_type": chat.type,
        }
    finally:
        if initialized:
            await bot.shutdown()


async def check_telegram_api():
    if not BOT_TOKEN:
        return "not_configured"
    bot = new_bot()
    initialized = False
    try:
        await bot.initialize()
        initialized = True
        await bot.get_me()
        return "connected"
    except Exception:
        return "unavailable"
    finally:
        if initialized:
            await bot.shutdown()


def classify_telegram_error(error):
    text = str(error).lower()
    if isinstance(error, Forbidden):
        if "kicked" in text or "removed" in text:
            return "bot_removed", "The bot was removed from the chat"
        return "no_posting_permission", "The bot lacks permission to post"
    if isinstance(error, BadRequest):
        if "chat not found" in text:
            return "chat_not_found", "Chat not found"
        return "unverified", str(error)
    if isinstance(error, (NetworkError, TimedOut, RetryAfter)):
        return "temporary_error", str(error)
    return "unverified", str(error)


async def send_broadcast(bot, channel_id, message_text, media_path=None, media_type=None, parse_mode=None):
    if media_path:
        path = Path(media_path)
        if not path.is_file():
            raise FileNotFoundError("Uploaded media file was not found")
        with path.open("rb") as stream:
            if media_type == "image":
                return await bot.send_photo(
                    chat_id=channel_id, photo=stream,
                    caption=message_text or None, parse_mode=parse_mode,
                )
            if media_type == "video":
                return await bot.send_video(
                    chat_id=channel_id, video=stream,
                    caption=message_text or None, parse_mode=parse_mode,
                )
            return await bot.send_document(
                chat_id=channel_id, document=stream,
                caption=message_text or None, parse_mode=parse_mode,
            )
    return await bot.send_message(
        chat_id=channel_id, text=message_text or "",
        parse_mode=parse_mode,
    )
