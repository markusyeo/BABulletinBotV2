"""Times every command and button tap, and notes which files reached whom.

Each handler is wrapped with `tracked`. While it runs, `failed()` and `delivered()` attach to the
request in progress, so handlers that catch their own errors still count as failures.
"""

import functools
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from telegram import Update

from app.services.users import get_store

LOGGER = logging.getLogger(__name__)

# Button taps carry callback data such as "eb|f|d:bulletin|clara|kepub"; the first two parts say what it was.
BUTTON_NAMES = {
    "eb|s": "e-reader: file",
    "eb|d": "e-reader: device",
    "eb|f": "e-reader: format",
    "eb|x": "e-reader: cancel",
    "pk|b": "bulletin: gathering",
    "pk|pdf": "outline: gathering",
    "pk|doc": "outline_doc: gathering",
}
ADMIN_ACTIONS = {"/stats", "/refresh", "/announce", "announce: button"}


@dataclass
class _Request:
    user_id: Optional[int]
    action: str
    ok: bool = True


_current: ContextVar[Optional[_Request]] = ContextVar("current_request", default=None)


def action_name(update: Update) -> str:
    message = update.message
    if message is not None and message.text and message.text.startswith("/"):
        return "/" + message.text.split()[0].split("@")[0].lstrip("/").lower()[:32]
    query = update.callback_query
    if query is not None and query.data:
        prefix = "|".join(query.data.split("|")[:2])
        if prefix.startswith("an|"):
            return "announce: button"
        return BUTTON_NAMES.get(prefix, f"button {prefix}")
    return "message"


def tracked(callback):
    @functools.wraps(callback)
    async def wrapper(update: Update, context):
        user = update.effective_user
        request = _Request(user.id if user else None, action_name(update))
        token = _current.set(request)
        start = time.perf_counter()
        try:
            return await callback(update, context)
        except Exception:
            request.ok = False
            raise
        finally:
            ms = int((time.perf_counter() - start) * 1000)
            _current.reset(token)
            LOGGER.info("%s for user %s took %d ms%s%s", request.action, request.user_id, ms,
                        _queue_note(update), "" if request.ok else " (failed)")
            try:
                get_store().log_request(request.user_id, request.action, ms, request.ok)
            except Exception as exc:
                LOGGER.warning("Could not record request timing: %s", exc)
    return wrapper


def _queue_note(update: Update) -> str:
    """How long a message sat before the bot picked it up; Telegram dates are whole seconds."""
    message = update.message
    if message is None or message.date is None:
        return ""
    waited = (datetime.now(timezone.utc) - message.date).total_seconds()
    return f", after waiting {waited:.0f} s" if waited >= 3 else ""


def failed() -> None:
    """The request in progress told the user something went wrong."""
    request = _current.get()
    if request is not None:
        request.ok = False


def delivered(file: str, variant: str | None = None, how: str | None = None) -> None:
    """A file reached the user of the request in progress. Outside a request (warm-up sends) it's ignored."""
    request = _current.get()
    if request is None:
        return
    try:
        get_store().log_delivery(request.user_id, file, variant, how)
    except Exception as exc:
        LOGGER.warning("Could not record delivery: %s", exc)
