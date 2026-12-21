"""
Telegram Channel Bot - Main Entry Point

A production-ready Telegram bot that:
- Receives content from the bot owner via private chat
- Automatically posts content to a Telegram channel
- Supports text, photos, videos, and documents
- Promotes the channel with inline buttons
- Includes anti-spam protection and logging

Author: Chombezo Bot
Version: 1.0.0
"""

import asyncio
import sys
from contextlib import ExitStack
from pathlib import Path

from telegram import InputMediaPhoto, Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ChatMemberHandler,
    filters,
    ContextTypes,
)

# Import configuration
from config import Config, Messages

# Import handlers
from handlers import (
    start_command,
    help_command,
    channel_command,
    my_id_command,
    handle_text,
    handle_photo,
    handle_video,
    handle_document,
    handle_new_chat_member,
    handle_bot_added,
    handle_callback_query,
)

# Import utilities
from utils import get_logger, log_startup, log_shutdown, log_error
from utils.logger import log_event
from utils.health import record_service_heartbeat
from utils.execution import (
    BotDisabledError, bot_is_enabled, execute_telegram_call,
    initialize_execution_control, telegram_call_if_enabled, bot_enabled_handler,
)

# Import middleware
from middleware import AntiSpamMiddleware


# ============================================
# Global Variables
# ============================================

application: Application = None
PROMO_INTERVAL_SECONDS = 9 * 60 * 60


# ============================================
# Error Handler
# ============================================

async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle errors that occur during updates.
    
    Args:
        update: Telegram update object (may be None)
        context: Bot context object with error information
    """
    user_id = update.effective_user.id if update and update.effective_user else None
    
    # Log the error
    log_error(
        f"Update '{update}' caused error: {context.error}",
        user_id,
        context.error
    )
    
    # Try to notify user if possible
    if update and update.effective_message:
        try:
            await telegram_call_if_enabled(lambda: update.effective_message.reply_text(
                Messages.ERROR,
                parse_mode='HTML'
            ))
        except Exception:
            pass  # Ignore errors in error handler


async def send_scheduled_promo(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send the scheduled promotional image album to every target chat."""
    caption = f"{Config.SCHEDULED_PROMO_TEXT.strip()}\n\n{Config.SHARE_LINK}"

    for channel_id in Config.get_target_channels():
        try:
            with ExitStack() as files:
                media = [
                    InputMediaPhoto(
                        media=files.enter_context(photo_path.open('rb')),
                        caption=caption if index == 0 else None,
                    )
                    for index, photo_path in enumerate(
                        Config.SCHEDULED_PROMO_PHOTO_PATHS
                    )
                ]
                await execute_telegram_call(lambda: context.bot.send_media_group(
                    chat_id=channel_id,
                    media=media,
                ))
            log_event(
                'scheduled_promo_sent',
                f"Promotional image album and caption sent to {channel_id}",
            )
        except BotDisabledError:
            return
        except Exception as e:
            log_error(
                f"Failed to send scheduled promotional album to {channel_id}",
                exception=e,
            )


async def update_bot_heartbeat(context: ContextTypes.DEFAULT_TYPE) -> None:
    if bot_is_enabled():
        record_service_heartbeat("bot", "running")
    else:
        record_service_heartbeat("bot", "paused", "Global bot switch is OFF")


# ============================================
# Bot Setup
# ============================================

def setup_bot() -> Application:
    """
    Set up the Telegram bot application.
    
    Returns:
        Application: Configured bot application
    """
    # Validate configuration
    if not Config.validate():
        print("❌ Configuration validation failed. Please check your .env file.")
        sys.exit(1)
    
    # Create application
    app = Application.builder().token(Config.BOT_TOKEN).build()

    job_queue = app.job_queue
    if job_queue is None:
        raise RuntimeError(
            "JobQueue is unavailable. Install python-telegram-bot with the job-queue extra."
        )
    job_queue.run_repeating(
        send_scheduled_promo,
        interval=PROMO_INTERVAL_SECONDS,
        first=PROMO_INTERVAL_SECONDS,
        name='nine_hour_channel_promo',
    )
    job_queue.run_repeating(
        update_bot_heartbeat,
        interval=15,
        first=15,
        name='bot_health_heartbeat',
    )

    # Initialize anti-spam middleware in bot data
    app.bot_data['antispam'] = AntiSpamMiddleware()
    
    # ============================================
    # Register Command Handlers
    # ============================================
    
    # /start command - Welcome message
    app.add_handler(CommandHandler('start', bot_enabled_handler(start_command)))
    
    # /help command - Help instructions
    app.add_handler(CommandHandler('help', bot_enabled_handler(help_command)))
    
    # /channel command - Channel promotion
    app.add_handler(CommandHandler('channel', bot_enabled_handler(channel_command)))

    # Diagnostic command to verify Telegram ID and owner configuration
    app.add_handler(CommandHandler('id', bot_enabled_handler(my_id_command)))
    
    # ============================================
    # Register Message Handlers (Owner Only)
    # ============================================
    
    # Text messages
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
            bot_enabled_handler(handle_text)
        )
    )
    
    # Photos
    app.add_handler(
        MessageHandler(
            filters.PHOTO & filters.ChatType.PRIVATE,
            bot_enabled_handler(handle_photo)
        )
    )
    
    # Videos
    app.add_handler(
        MessageHandler(
            filters.VIDEO & filters.ChatType.PRIVATE,
            bot_enabled_handler(handle_video)
        )
    )
    
    # Documents
    app.add_handler(
        MessageHandler(
            filters.Document.ALL & filters.ChatType.PRIVATE,
            bot_enabled_handler(handle_document)
        )
    )
    
    # ============================================
    # Register Group Handlers
    # ============================================
    
    # When bot is added to a group
    app.add_handler(
        MessageHandler(
            filters.StatusUpdate.NEW_CHAT_MEMBERS,
            bot_enabled_handler(handle_new_chat_member)
        )
    )
    
    # Track chat member updates (bot added/removed)
    app.add_handler(
        ChatMemberHandler(
            bot_enabled_handler(handle_bot_added), ChatMemberHandler.MY_CHAT_MEMBER
        )
    )
    
    # ============================================
    # Register Callback Handler
    # ============================================
    
    app.add_handler(CallbackQueryHandler(bot_enabled_handler(handle_callback_query)))
    
    # ============================================
    # Register Error Handler
    # ============================================
    
    app.add_error_handler(error_handler)
    
    return app


# ============================================
# Main Function
# ============================================

async def main() -> None:
    """
    Main entry point for the bot.
    Sets up and runs the bot application.
    """
    global application
    initialize_execution_control()
    record_service_heartbeat("bot", "starting")
    try:
        application = setup_bot()

        async with application:
            bot_info = await application.bot.get_me()
            record_service_heartbeat("bot", "running", f"@{bot_info.username}")
            log_startup(bot_info.username)

            print("\n🚀 Starting bot...")
            print("   Press Ctrl+C to stop\n")

            await application.start()
            polling = False
            if not bot_is_enabled():
                record_service_heartbeat("bot", "paused", "Global bot switch is OFF")
            try:
                while True:
                    enabled = bot_is_enabled()
                    if enabled and not polling:
                        await application.updater.start_polling(
                            drop_pending_updates=True,
                            allowed_updates=Update.ALL_TYPES
                        )
                        polling = True
                        record_service_heartbeat("bot", "running", f"@{bot_info.username}")
                    elif not enabled and polling:
                        await application.updater.stop()
                        polling = False
                        record_service_heartbeat("bot", "paused", "Global bot switch is OFF")
                    await asyncio.sleep(0.5)
            finally:
                if polling and application.updater.running:
                    await application.updater.stop()
                if application.running:
                    await application.stop()
                record_service_heartbeat("bot", "stopped")
    except Exception:
        record_service_heartbeat("bot", "error")
        raise


# ============================================
# Entry Point
# ============================================

if __name__ == '__main__':
    try:
        # Check Python version
        if sys.version_info < (3, 9):
            print("❌ Python 3.9 or higher is required!")
            sys.exit(1)
        
        # Run the bot
        asyncio.run(main())
    except KeyboardInterrupt:
        log_shutdown()
        print("\n👋 Bot stopped. Goodbye!")
    except Exception as e:
        log_error("Fatal error during bot startup", exception=e)
        print(f"\n❌ Fatal error: {e}")
        sys.exit(1)
