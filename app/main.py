import logging
import os
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv
from telegram.error import BadRequest, Conflict, NetworkError
from telegram.request import HTTPXRequest
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
    PersistenceInput,
    PicklePersistence,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from telegram import Update  # noqa: E402

from app.audience import (  # noqa: E402
    ANNOUNCE_PATTERN,
    announce,
    announce_callback,
    announce_phrase,
    import_known_users,
    stats,
    track_user,
)
from app.bot import (  # noqa: E402
    PICK_PATTERN,
    bulletin,
    capture_report,
    help_command,
    report,
    outline,
    outline_doc,
    pick_callback,
    refresh,
    refresh_drive_link_commands,
    set_bot_commands,
    songbook,
    start,
)
from app.ebook_flow import CALLBACK_PATTERN, ebook_callback, ebook_command  # noqa: E402
from app.metrics import tracked  # noqa: E402
from app.scheduler import heartbeat, notify_admin_of_error, schedule_auto_refresh, schedule_background_jobs  # noqa: E402
from app.utils.common import CACHE_DIR, ensure_dir  # noqa: E402

load_dotenv()

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# Telegram keeps idle connections open for minutes; httpx's default drops them after 5 s, which made
# almost every reply pay a fresh TCP+TLS handshake (~0.6-1.5 s from the Pi instead of ~0.2 s).
KEEPALIVE_SECONDS = 300.0


def _api_request() -> HTTPXRequest:
    return HTTPXRequest(
        connection_pool_size=64,
        connect_timeout=10.0,
        read_timeout=30.0,          # sending by URL waits while Telegram downloads the file
        write_timeout=20.0,
        media_write_timeout=180.0,  # uploading a 20 MB bulletin from the Pi
        httpx_kwargs={"limits": httpx.Limits(max_connections=64, keepalive_expiry=KEEPALIVE_SECONDS)},
    )


def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        logger.error("TELEGRAM_BOT_TOKEN not found in environment variables.")
        return

    ensure_dir(CACHE_DIR)
    # Only user_data is persisted: it holds each user's remembered e-reader.
    # bot_data carries live handler objects and must stay in memory.
    persistence = PicklePersistence(
        filepath=os.path.join(CACHE_DIR, "bot_state.pickle"),
        store_data=PersistenceInput(bot_data=False, chat_data=False, user_data=True, callback_data=False),
    )
    builder = ApplicationBuilder().token(token)
    api_url = os.getenv("TELEGRAM_BOT_API_URL", "").strip().rstrip("/")
    if api_url:
        # Local Bot API server (see docker-compose.yml): same API, but next door instead of in Amsterdam.
        logger.info("Using the Bot API server at %s", api_url)
        builder = builder.base_url(f"{api_url}/bot").base_file_url(f"{api_url}/file/bot")
    application = (
        builder
        .request(_api_request())
        # Handle many people at once. Before this, every update waited for the one before it, so on
        # Sunday morning one slow file held up everyone behind it.
        .concurrent_updates(True)
        .persistence(persistence)
        .post_init(post_init)
        .build()
    )

    # Group -1 runs before the command handlers and never stops them.
    application.add_handler(TypeHandler(Update, track_user), group=-1)
    application.add_handler(CommandHandler("start", tracked(start)))
    application.add_handler(CommandHandler("help", tracked(help_command)))
    application.add_handler(CommandHandler("refresh", tracked(refresh)))
    application.add_handler(CommandHandler("stats", tracked(stats)))
    application.add_handler(CommandHandler("announce", tracked(announce)))
    application.add_handler(CommandHandler("bulletin", tracked(bulletin)))
    application.add_handler(CommandHandler("songbook", tracked(songbook)))
    application.add_handler(CommandHandler("outline", tracked(outline)))
    application.add_handler(CommandHandler("outline_doc", tracked(outline_doc)))
    application.add_handler(CommandHandler("ebook", tracked(ebook_command)))
    application.add_handler(CommandHandler("report", tracked(report)))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, capture_report))
    # Its own group, so the admin's typed /announce confirmation never swallows a report reply.
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, announce_phrase), group=1)
    application.add_handler(CallbackQueryHandler(tracked(ebook_callback), pattern=CALLBACK_PATTERN))
    application.add_handler(CallbackQueryHandler(tracked(pick_callback), pattern=PICK_PATTERN))
    application.add_handler(CallbackQueryHandler(tracked(announce_callback), pattern=ANNOUNCE_PATTERN))
    application.add_error_handler(log_error)

    schedule_auto_refresh(application)
    schedule_background_jobs(application)
    application.run_polling()


async def post_init(application):
    """Build the Drive-backed commands and publish the command list to Telegram."""
    try:
        import_known_users(application)
    except Exception as exc:
        logger.error("Failed to import known users: %s", exc)
    try:
        await refresh_drive_link_commands(application, clear_cache=False)
    except Exception as exc:
        logger.error("Failed to refresh file commands during startup: %s", exc)
        await set_bot_commands(application)
    heartbeat()  # set_bot_commands above reached Telegram


async def log_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error
    if update is None and isinstance(error, (NetworkError, Conflict)):
        # Polling hiccups ("Bad Gateway", dropped connections): the library retries on its own, so one
        # line is enough. These were 150 full tracebacks in five weeks of logs.
        logger.warning("Telegram polling hiccup, retrying: %s: %s", type(error).__name__, error)
    elif isinstance(error, BadRequest) and "message is not modified" in str(error).lower():
        logger.info("Ignored a repeated button tap: %s", error)  # double-tapping a button
        return
    else:
        logger.error("Unhandled error while processing %s", update, exc_info=error)
    await notify_admin_of_error(context)


if __name__ == '__main__':
    main()
