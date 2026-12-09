"""Message rendering + sending for the sync loop (feature 4).

Kept separate from :mod:`bot.services.sync` so the polling logic stays free of
Telegram formatting. Every send is best-effort: a blocked user or a transient
Telegram error is logged, never raised, so one bad recipient can't stall the
loop.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re

from aiogram import Bot
from aiogram.exceptions import TelegramMigrateToChat, TelegramRetryAfter
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)

from .. import texts
from ..glpi.models import Followup, Ticket

log = logging.getLogger(__name__)

# Never sleep longer than this on a Telegram flood wait; give up instead so the
# caller can keep the item queued and retry on its own schedule.
_MAX_RETRY_AFTER = 60


def replied_ticket_id(message: Message) -> int | None:
    """Ticket number on the bot notification to which the sender replied."""
    parent = message.reply_to_message
    if parent is None or parent.from_user is None or not parent.from_user.is_bot:
        return None
    match = re.search(texts.TICKET_REF_RE, parent.text or parent.caption or "")
    return int(match.group(1)) if match else None


def tech_ticket_keyboard(ticket_id: int) -> InlineKeyboardMarkup:
    """Action buttons on the tech-group card.

    Secondary actions share the top row; the primary action ("Take") sits alone
    on the bottom row, full-width — the biggest, most tappable button.
    """
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.BTN_TECH_COMMENT, callback_data=f"ta:comment:{ticket_id}"
                ),
                InlineKeyboardButton(
                    text=texts.BTN_TECH_CLOSE, callback_data=f"ta:close:{ticket_id}"
                ),
            ],
            [InlineKeyboardButton(text=texts.BTN_TECH_TAKE, callback_data=f"ta:take:{ticket_id}")],
            [
                InlineKeyboardButton(
                    text=texts.BTN_TECH_APPROVAL, callback_data=f"ta:approval:{ticket_id}"
                )
            ],
        ]
    )


def intake_ticket_keyboard(
    ticket_id: int,
    intake: dict,
    *,
    status: int = 1,
    base: InlineKeyboardMarkup | None = None,
) -> InlineKeyboardMarkup | None:
    """Versioned technician review actions on every new single-text ticket."""
    if status == 6:
        return base
    if status == 5:
        return base or tech_ticket_keyboard_solved(ticket_id)
    if base is None:
        base = (
            tech_ticket_keyboard(ticket_id)
            if status == 1
            else tech_ticket_keyboard_taken(ticket_id)
        )
    rows = [
        [b for b in row if b.callback_data != f"ta:approval:{ticket_id}"]
        for row in base.inline_keyboard
    ]
    rows = [row for row in rows if row]
    if intake.get("review_state", "pending") == "pending":
        # First-phase review is explicit: taking/closing must not silently mean
        # "routine". The action handlers enforce the same rule server-side.
        rows = [
            [
                b
                for b in row
                if not (b.callback_data or "").startswith(("ta:take:", "ta:close:", "ta:handoff:"))
            ]
            for row in rows
        ]
        rows = [row for row in rows if row]
    version = intake["version"]
    if intake.get("review_state", "pending") != "approval":
        row = [
            InlineKeyboardButton(
                text=texts.INTAKE_APPROVAL_BUTTON,
                callback_data=f"ir:approval:{ticket_id}:{version}",
            )
        ]
        if intake.get("review_state", "pending") == "pending":
            row.append(
                InlineKeyboardButton(
                    text=texts.INTAKE_ROUTINE_BUTTON,
                    callback_data=f"ir:routine:{ticket_id}:{version}",
                )
            )
        rows.append(row)
    rows.append(
        [
            InlineKeyboardButton(
                text=texts.INTAKE_CATEGORY_BUTTON,
                callback_data=f"ir:category:{ticket_id}:{version}",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _send(bot: Bot, chat_id: int, text: str, **kwargs) -> Message | None:
    """Best-effort send. Honours one Telegram flood-wait.

    Returns the sent Message (truthy) so callers can remember its id for the
    living card; None (falsy) on failure — callers that must not lose messages
    (the quiet-hours flush) keep the item queued then.
    """
    if not chat_id:  # Existing GLPI requester without a Telegram account.
        return None
    for attempt in (1, 2):
        try:
            return await bot.send_message(chat_id, text, **kwargs)
        except TelegramRetryAfter as exc:
            # Flood limit. Wait it out once if reasonable, otherwise report
            # failure so the caller can retry later instead of dropping data.
            if attempt == 1 and exc.retry_after <= _MAX_RETRY_AFTER:
                log.warning("notify_flood_wait chat=%s seconds=%s", chat_id, exc.retry_after)
                await asyncio.sleep(exc.retry_after)
                continue
            log.warning("notify_flood_giveup chat=%s seconds=%s", chat_id, exc.retry_after)
            return None
        except TelegramMigrateToChat as exc:
            # Group upgraded to a supergroup: the configured id is dead. Loud —
            # every group notification is lost until the operator fixes .env.
            log.critical(
                "chat_migrated old=%s new=%s — update TECH_GROUP_CHAT_ID in the .env!",
                chat_id,
                exc.migrate_to_chat_id,
            )
            return None
        except Exception as exc:  # noqa: BLE001 - aiogram raises many send errors
            log.warning("notify_send_failed chat=%s error=%s", chat_id, exc)
            return None
    return None  # pragma: no cover - loop always returns


async def send_text(
    bot: Bot, chat_id: int, text: str, *, reply_markup: InlineKeyboardMarkup | None = None
) -> Message | None:
    """Best-effort plain message (e.g. the deferred-batch header)."""
    return await _send(bot, chat_id, text, reply_markup=reply_markup)


async def safe_edit(cb: CallbackQuery, text: str, reply_markup=None) -> bool:
    """Edit the callback's message, tolerating Telegram edge cases.

    Returns False (never raises) when the message is inaccessible (older
    callback), deleted, or past Telegram's 48-hour edit limit — callers use it
    after the action already happened, so the edit must stay cosmetic.
    """
    msg = cb.message
    if not isinstance(msg, Message):  # None or InaccessibleMessage
        return False
    try:
        await msg.edit_text(text, reply_markup=reply_markup)
        return True
    except Exception as exc:  # noqa: BLE001 - deleted / >48h / not modified
        log.warning("edit_failed chat=%s msg=%s error=%s", msg.chat.id, msg.message_id, exc)
        return False


async def notify_new_ticket(
    bot: Bot,
    chat_id: int,
    ticket: Ticket,
    url: str | None,
    *,
    requester_name: str | None = None,
    requester_tg_id: int | None = None,
    requester_glpi_id: int | None = None,
    attachments_count: int = 0,
    history: list[str] | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    approval_label: str | None = None,
    intake: dict | None = None,
) -> Message | None:
    if intake is not None:
        reply_markup = intake_ticket_keyboard(
            ticket.id, intake, status=ticket.status, base=reply_markup
        )
    return await _send(
        bot,
        chat_id,
        texts.notify_new_ticket(
            ticket_id=ticket.id,
            title=ticket.name,
            description=ticket.content or None,
            status=ticket.status,
            url=url,
            urgency=ticket.urgency or None,  # 0 = not provided by GLPI
            requester_name=requester_name,
            requester_tg_id=requester_tg_id,
            requester_glpi_id=requester_glpi_id,
            attachments_count=attachments_count,
            history=history,
            awaiting_approval=(ticket.global_validation == 2 and approval_label is None),
            approval_label=approval_label,
            intake=intake,
        ),
        reply_markup=reply_markup if reply_markup is not None else tech_ticket_keyboard(ticket.id),
    )


async def send_photos(bot: Bot, chat_id: int, photos: list[tuple[str, bytes]]) -> bool:
    """Best-effort image delivery under a card: one photo or a media group."""
    if not photos:
        return True
    try:
        if len(photos) == 1:
            name, data = photos[0]
            await bot.send_photo(chat_id, BufferedInputFile(data, filename=name))
        else:
            media = [
                InputMediaPhoto(media=BufferedInputFile(data, filename=name))
                for name, data in photos[:10]  # Telegram media-group limit
            ]
            await bot.send_media_group(chat_id, media)
        return True
    except Exception as exc:  # noqa: BLE001 - images are auxiliary to the card
        log.warning("notify_photos_failed chat=%s count=%s error=%s", chat_id, len(photos), exc)
        return False


# Telegram bot-API upload caps: sendPhoto tops out ~10 MB, sendDocument ~50 MB.
PHOTO_MAX_BYTES = 10 * 1024 * 1024
UPLOAD_MAX_BYTES = 50 * 1024 * 1024


async def send_document(bot: Bot, chat_id: int, filename: str, content: bytes) -> bool:
    """Best-effort single document (non-image / oversized image)."""
    try:
        await bot.send_document(chat_id, BufferedInputFile(content, filename=filename))
        return True
    except Exception as exc:  # noqa: BLE001 - attachments are auxiliary to the text
        log.warning("notify_document_failed chat=%s file=%s error=%s", chat_id, filename, exc)
        return False


async def send_attachments(
    bot: Bot,
    chat_id: int,
    items: list[tuple[str, str, bytes]],
    *,
    link_url: str | None = None,
    extra_oversized: list[str] | None = None,
) -> None:
    """Forward already-downloaded attachments to a chat (best-effort, never raises).

    Images that fit the photo cap ride as a photo / media group; other files (and
    oversized images) go as documents; anything above the upload cap — plus any
    ``extra_oversized`` names the caller skipped downloading — is surfaced as a
    single link line pointing at the GLPI ticket.

    ``items`` are ``(filename, mime, content)`` tuples.
    """
    images: list[tuple[str, bytes]] = []
    documents: list[tuple[str, bytes]] = []
    oversized: list[str] = list(extra_oversized or [])
    for filename, mime, content in items:
        size = len(content)
        if size <= PHOTO_MAX_BYTES and (mime or "").startswith("image/"):
            images.append((filename, content))
        elif size <= UPLOAD_MAX_BYTES:
            documents.append((filename, content))
        else:
            oversized.append(filename)
    if images:
        await send_photos(bot, chat_id, images)
    for filename, content in documents:
        await send_document(bot, chat_id, filename, content)
    if oversized and link_url:
        await send_text(bot, chat_id, texts.attachments_via_link(oversized, link_url))


async def notify_taken(
    bot: Bot, tg_id: int, *, ticket_id: int, tech_name: str, url: str | None
) -> None:
    """Tell the requester work has started, naming the technician."""
    await _send(bot, tg_id, texts.notify_taken(ticket_id=ticket_id, tech_name=tech_name, url=url))


def _reminder_keyboard_without(
    markup: InlineKeyboardMarkup | None, ticket_id: int
) -> InlineKeyboardMarkup | None:
    """The reminder's keyboard minus the Take button for ``ticket_id`` (None if empty)."""
    target = f"ta:take:{ticket_id}"
    rows = [
        row
        for row in (markup.inline_keyboard if markup else [])
        if not any(b.callback_data == target for b in row)
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def telegram_message_url(chat_id: int, message_id: int) -> str | None:
    """Link to a saved supergroup/channel message using its Bot API IDs."""
    # https://core.telegram.org/api/bots/ids#supergroup-channel-ids
    # Basic groups and private chats do not support t.me/c message links.
    if not -1997852516352 <= chat_id <= -1000000000001 or message_id <= 0:
        return None
    channel_id = -chat_id - 1000000000000
    return f"https://t.me/c/{channel_id}/{message_id}"


async def mark_unassigned_taken(message: Message, ticket_id: int, tech_name: str) -> None:
    """Edit an unassigned-tickets reminder to show ``ticket_id`` was just taken.

    Marks the ticket's line with the taker's name and drops its Take button, so
    the group sees who took it and it can't be taken twice. Best-effort.
    """
    prefix = texts.unassigned_line_prefix(ticket_id)
    lines = message.html_text.split("\n")
    # Match the visible number, then edit the corresponding HTML line so a
    # text_link around the ticket number/title survives the status update.
    for i, line in enumerate((message.text or "").split("\n")):
        if line.startswith(prefix) and texts.unassigned_taken_suffix("") not in line:
            lines[i] += texts.unassigned_taken_suffix(tech_name)
            break
    keyboard = _reminder_keyboard_without(message.reply_markup, ticket_id)
    try:
        await message.edit_text("\n".join(lines), reply_markup=keyboard)
    except Exception as exc:  # noqa: BLE001 - the reminder edit is best-effort
        log.warning("reminder_mark_taken_failed ticket=%s error=%s", ticket_id, exc)


def requester_reply_keyboard(ticket_id: int) -> InlineKeyboardMarkup:
    """«💬 Ответить» under a requester notification — opens the comment dialog.

    Without it people typed their reply as plain text and got the «create a
    ticket with this text?» offer instead (real complaint).
    """
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.BTN_MYT_REPLY, callback_data=f"mt:comment:{ticket_id}"
                )
            ]
        ]
    )


async def notify_status_change(bot: Bot, tg_id: int, ticket: Ticket, url: str | None) -> None:
    await _send(
        bot,
        tg_id,
        texts.notify_status_change(
            ticket_id=ticket.id, title=ticket.name, status=ticket.status, url=url
        ),
        reply_markup=requester_reply_keyboard(ticket.id),
    )


async def notify_followup(
    bot: Bot, tg_id: int, ticket: Ticket, followup: Followup, url: str | None
) -> None:
    await _send(
        bot,
        tg_id,
        texts.notify_followup(
            ticket_id=ticket.id, title=ticket.name, body=followup.content, url=url
        ),
        reply_markup=requester_reply_keyboard(ticket.id),
    )


async def notify_closed_by_requester(
    bot: Bot, chat_id: int, ticket_id: int, reason: str | None, assignees: list[str]
) -> None:
    """Tell the tech group a requester closed their own ticket (feature 3)."""
    await _send(
        bot,
        chat_id,
        texts.notify_closed_by_requester(ticket_id=ticket_id, reason=reason, assignees=assignees),
    )


def dialog_cancel_keyboard() -> InlineKeyboardMarkup:
    """Single ❌ Отмена button under every text-awaiting FSM prompt."""
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=texts.BTN_CANCEL, callback_data="dlg:cancel")]]
    )


def tech_ticket_keyboard_taken(ticket_id: int) -> InlineKeyboardMarkup:
    """Card buttons once taken: Take is gone; Reply/Close plus Reassign."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.BTN_TECH_COMMENT, callback_data=f"ta:comment:{ticket_id}"
                ),
                InlineKeyboardButton(
                    text=texts.BTN_TECH_CLOSE, callback_data=f"ta:close:{ticket_id}"
                ),
            ],
            [InlineKeyboardButton(text=texts.BTN_HANDOFF, callback_data=f"ta:handoff:{ticket_id}")],
            [
                InlineKeyboardButton(
                    text=texts.BTN_TECH_APPROVAL, callback_data=f"ta:approval:{ticket_id}"
                )
            ],
        ]
    )


def tech_ticket_keyboard_solved(ticket_id: int) -> InlineKeyboardMarkup:
    """Solved card: Reply stays; Close becomes a passive "awaiting confirmation"."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.BTN_TECH_COMMENT, callback_data=f"ta:comment:{ticket_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text=texts.BTN_TECH_WAITING, callback_data=f"ta:wait:{ticket_id}"
                )
            ],
        ]
    )


def unassigned_take_keyboard(ticket_ids: list[int]) -> InlineKeyboardMarkup:
    """One full-width Take button per unattended ticket in the summary."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=texts.btn_take_ticket(tid), callback_data=f"ta:take:{tid}")]
            for tid in ticket_ids
        ]
    )


def rating_keyboard(ticket_id: int) -> InlineKeyboardMarkup:
    """One-tap solution rating: a single row of four mood buttons (no neutral)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.rate_emoji(r), callback_data=f"rate:{ticket_id}:{r}"
                )
                for r in (1, 2, 3, 4)
            ]
        ]
    )


def solution_token(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def solution_confirm_keyboard(
    ticket_id: int, *, solution_key: str | None = None
) -> InlineKeyboardMarkup:
    """Requester's prompt under a proposed solution: confirm or return to work."""
    suffix = f":{solution_token(solution_key)}" if solution_key is not None else ""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.BTN_CONFIRM_SOLUTION, callback_data=f"rs:ok:{ticket_id}{suffix}"
                )
            ],
            [
                InlineKeyboardButton(
                    text=texts.BTN_RETURN_TO_WORK, callback_data=f"rs:back:{ticket_id}{suffix}"
                )
            ],
        ]
    )


async def notify_reminder(
    bot: Bot, chat_id: int, ticket_id: int, title: str, hours_ago: int | None
) -> Message | None:
    """Requester nudge to the tech group, with the standard action buttons."""
    return await _send(
        bot,
        chat_id,
        texts.notify_reminder(ticket_id=ticket_id, title=title, hours_ago=hours_ago),
        reply_markup=tech_ticket_keyboard(ticket_id),
    )
