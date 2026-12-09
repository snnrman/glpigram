"""/new — FSM dialog that creates a GLPI ticket.

Legacy flow (CLAUDE.md features 1 & 6):
    category -> urgency -> title -> description -> attachments ->
    «📨 Отправить заявку» -> create ticket -> upload attachments.

With the opt-in intake service: description -> urgency -> attachments -> send.
The service supplies the GLPI title/category without another requester step.

Optional photos/documents are collected in the ``attaching`` step and uploaded
to the ticket (as GLPI Documents) after it is created. There is deliberately
NO separate review/confirm screen: people finished the attachments step and
walked away thinking the ticket was sent, so the last step IS the send.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from weakref import WeakValueDictionary

from aiogram import Bot, F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from .. import texts
from ..cache import TTLValue
from ..db.repo import LinkedUser, Repo
from ..glpi.client import (
    TICKET_STATUS_NEW,
    URGENCY_HIGH,
    URGENCY_LOW,
    URGENCY_MEDIUM,
    URGENCY_URGENT,
    GlpiClient,
    GlpiDocumentRejected,
    GlpiError,
)
from ..glpi.models import ITILCategory
from ..schedule import WorkSchedule
from ..services import attachments, notify
from ..services.ai_shadow import ShadowClassifier
from ..services.intake import IntakeService, category_matches, fallback_result
from ..services.intake_ui import use_single_text_mode
from ..services.workload import WorkloadService
from ..texts import intake as intake_texts

log = logging.getLogger(__name__)

MAX_TITLE_LEN = 250
_POST_CREATE_SEND_TIMEOUT = 5.0

# Ordinary levels (descending), shown below the exceptional urgent (prod) level.
_URGENCY_CHOICES = (
    (URGENCY_HIGH, texts.URGENCY_HIGH_LABEL),
    (URGENCY_MEDIUM, texts.URGENCY_MEDIUM_LABEL),
    (URGENCY_LOW, texts.URGENCY_LOW_LABEL),
)


def _has_four_words(description: str) -> bool:
    return sum(any(char.isalnum() for char in word) for word in description.split()) >= 4


class NewTicket(StatesGroup):
    choosing_category = State()
    choosing_urgency = State()
    entering_title = State()
    entering_description = State()
    attaching = State()
    submitting = State()


def _categories_keyboard(categories: list[ITILCategory]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=c.completename[:60], callback_data=f"nt:cat:{c.id}")]
        for c in categories
    ]
    rows.append([InlineKeyboardButton(text=texts.BTN_CANCEL, callback_data="nt:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _urgency_keyboard(*, unified: bool = False) -> InlineKeyboardMarkup:
    if unified:
        rows = [
            [
                InlineKeyboardButton(
                    text=intake_texts.urgency_label(value), callback_data=f"nt:urg:{value}"
                )
            ]
            for value in (URGENCY_LOW, URGENCY_MEDIUM, URGENCY_HIGH, URGENCY_URGENT)
        ]
        rows.append([InlineKeyboardButton(text=texts.BTN_CANCEL, callback_data="nt:cancel")])
        return InlineKeyboardMarkup(inline_keyboard=rows)
    # Exceptional urgent (prod) level first, on its own row — it opens a warning
    # and is the only red marker, set apart from the ordinary levels below.
    rows = [
        [
            InlineKeyboardButton(
                text=texts.URGENCY_URGENT_LABEL,
                callback_data=f"nt:urg:{URGENCY_URGENT}",
            )
        ]
    ]
    rows.extend(
        [InlineKeyboardButton(text=label, callback_data=f"nt:urg:{value}")]
        for value, label in _URGENCY_CHOICES
    )
    rows.append([InlineKeyboardButton(text=texts.BTN_CANCEL, callback_data="nt:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _urgent_confirm_keyboard(*, unified: bool = False) -> InlineKeyboardMarkup:
    """Warning gate for the urgent (prod) level: confirm or go back to the choices."""
    if unified:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=intake_texts.urgent_confirm_label(), callback_data="nt:urg_confirm"
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=intake_texts.urgent_decline_label(), callback_data="nt:urg_decline"
                    )
                ],
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=texts.BTN_URGENT_CONFIRM, callback_data="nt:urg_confirm"),
                InlineKeyboardButton(text=texts.BTN_URGENT_DECLINE, callback_data="nt:urg_decline"),
            ]
        ]
    )


def _attach_keyboard() -> InlineKeyboardMarkup:
    """Last step of /new: the send button is the only primary action, full width."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=texts.BTN_SEND_TICKET, callback_data="nt:send")],
            [InlineKeyboardButton(text=texts.BTN_CANCEL, callback_data="nt:attach_cancel")],
        ]
    )


def _attach_cancel_keyboard() -> InlineKeyboardMarkup:
    """Confirm aborting the whole ticket from the attachments step."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=texts.BTN_ATTACH_CANCEL_YES, callback_data="nt:cancel"),
                InlineKeyboardButton(
                    text=texts.BTN_ATTACH_CANCEL_NO, callback_data="nt:attach_back"
                ),
            ]
        ]
    )


def _offer_keyboard(source: Message | None = None) -> InlineKeyboardMarkup:
    """Inline prompt shown for free text sent outside a dialog."""
    suffix = f":{source.chat.id}:{source.message_id}" if source else ""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=texts.BTN_CREATE_TICKET, callback_data=f"nt:offer:yes{suffix}"
                ),
                InlineKeyboardButton(text=texts.BTN_CANCEL, callback_data=f"nt:offer:no{suffix}"),
            ]
        ]
    )


def _cancel_keyboard() -> InlineKeyboardMarkup:
    """Cancel-only row for the free-text steps (title / description)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=texts.BTN_CANCEL, callback_data="nt:cancel")]]
    )


def main_menu_keyboard(*, is_tech: bool = False, tg_id: int | None = None) -> ReplyKeyboardMarkup:
    """Persistent reply keyboard shown after /start and every finished dialog.

    The role is evaluated at render time (``link.is_tech`` is refreshed by the
    auth middleware from the GLPI group, ~5 min TTL), so a technician added to
    or removed from the group gets the right menu on their next interaction.
    """
    # Techs get «Все заявки» (the untaken queue) instead of «Мои заявки»; their
    # own requester tickets stay reachable via /tickets.
    second = texts.BTN_ALL_TICKETS if is_tech else texts.BTN_MY_TICKETS
    rows = [
        [
            KeyboardButton(text=texts.BTN_NEW_TICKET),
            KeyboardButton(text=second),
        ]
    ]
    if is_tech:
        # Tech row: two short labels so the 2-per-row layout never wraps.
        rows.append(
            [
                KeyboardButton(text=texts.BTN_TECH_TICKETS),
                KeyboardButton(text=texts.BTN_STATS),
            ]
        )
    # Access requests (lead-approved) — everyone, full-width last row.
    if not use_single_text_mode(tg_id):
        rows.append([KeyboardButton(text=texts.BTN_ACCESS)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


def build_new_ticket_router(
    client: GlpiClient,
    category_cache: TTLValue[list[ITILCategory]],
    repo: Repo,
    *,
    ticket_front_base: str | None = None,
    schedule: WorkSchedule | None = None,
    shadow: ShadowClassifier | None = None,
    intake: IntakeService | None = None,
    workload: WorkloadService | None = None,
    allowed_category_ids: set[int] | None = None,
    excluded_category_ids: set[int] | None = None,
) -> Router:
    """Wire the /new dialog with its GLPI dependencies (closure-injected).

    A legacy router can restrict category IDs during a parallel intake pilot.
    ``None`` leaves that bound unrestricted; an empty allowlist permits none.
    Exclusions always win. Restricted legacy submissions revalidate against
    fresh GLPI categories before creating a ticket, without discarding a draft
    when that lookup fails. Intake routers use their own mapped-category check.
    """
    router = Router(name="new_ticket")
    # Dialogs and menu buttons are private-chat only: in groups the bot
    # must not react to free text (callbacks are not affected).
    router.message.filter(F.chat.type == "private")
    # A weak map avoids keeping one permanent lock for every employee. The
    # local reference held by a submitter keeps its lock alive until done.
    submission_locks: WeakValueDictionary = WeakValueDictionary()
    legacy_restricted = intake is None and (
        allowed_category_ids is not None or excluded_category_ids is not None
    )
    allowed_ids = None if allowed_category_ids is None else frozenset(allowed_category_ids)
    excluded_ids = frozenset(excluded_category_ids or ())

    def _category_allowed(category_id: object) -> bool:
        return (
            type(category_id) is int
            and category_id > 0
            and (allowed_ids is None or category_id in allowed_ids)
            and category_id not in excluded_ids
        )

    def _visible_categories(categories: list[ITILCategory]) -> list[ITILCategory]:
        if not legacy_restricted:
            return categories
        return [c for c in categories if not c.is_deleted and _category_allowed(c.id)]

    def _quiet_notice(urgency: int) -> str | None:
        """Off-hours note for the requester after creation (None in work hours).

        Only the urgent (prod) level tells the requester the team was pinged
        right away; every ordinary level is deferred, so they are told when
        support will actually see the ticket.
        """
        if schedule is None:
            return None
        now = schedule.now()
        if schedule.is_working(now):
            return None
        if urgency >= URGENCY_URGENT:
            return intake_texts.quiet_urgent_notice() if intake else texts.QUIET_URGENT_NOTICE
        return texts.quiet_hours_notice(schedule.next_open(now), now)

    def _ticket_url(ticket_id: int) -> str | None:
        if not ticket_front_base:
            return None
        return f"{ticket_front_base}/front/ticket.form.php?id={ticket_id}"

    async def _open_category_step(message: Message, state: FSMContext, *, is_tech: bool) -> None:
        """Load categories and enter the choosing_category state, or report failure.

        Any ``description`` already stored in the FSM data is preserved so the
        free-text flow can pre-fill it before this step.
        """
        try:
            categories = _visible_categories(await category_cache.get())
        except GlpiError as exc:
            log.warning("new_ticket_categories_failed error=%s", exc)
            if not legacy_restricted:
                await state.clear()
            await message.answer(
                texts.NEW_NO_CATEGORIES, reply_markup=main_menu_keyboard(is_tech=is_tech)
            )
            return
        if not categories:
            if not legacy_restricted:
                await state.clear()
            await message.answer(
                texts.NEW_NO_CATEGORIES, reply_markup=main_menu_keyboard(is_tech=is_tech)
            )
            return
        await state.set_state(NewTicket.choosing_category)
        await message.answer(
            texts.NEW_CHOOSE_CATEGORY, reply_markup=_categories_keyboard(categories)
        )

    @router.message(Command("new"))
    async def cmd_new(message: Message, state: FSMContext, link: LinkedUser) -> None:
        if await state.get_state() == NewTicket.submitting:
            await message.answer(intake_texts.submitting_notice())
            return
        await state.clear()
        if intake is not None:
            await state.set_state(NewTicket.entering_description)
            await message.answer(intake_texts.description_prompt(), reply_markup=_cancel_keyboard())
            return
        await _open_category_step(message, state, is_tech=link.is_tech)

    # Persistent menu buttons work from any state (they restart / route the flow).
    @router.message(F.text == texts.BTN_NEW_TICKET)
    async def btn_new_ticket(message: Message, state: FSMContext, link: LinkedUser) -> None:
        await cmd_new(message, state, link)

    if intake is not None:
        # Old reply keyboards and /access remain usable after the menu changes.
        # Existing lead-approval callbacks stay in the access router.
        router.message.register(cmd_new, Command("access"))
        router.message.register(cmd_new, F.text.in_({texts.BTN_ACCESS, texts.BTN_ACCESS_LEGACY}))

    # /cancel must be registered BEFORE the state text handlers, or the title/
    # description steps would swallow it as content (found by the FSM tests).
    @router.message(StateFilter(NewTicket), Command("cancel"))
    async def cmd_cancel(message: Message, state: FSMContext, link: LinkedUser) -> None:
        if await state.get_state() == NewTicket.submitting:
            await message.answer(intake_texts.submitting_notice())
            return
        await state.clear()
        await message.answer(
            texts.NEW_CANCELLED, reply_markup=main_menu_keyboard(is_tech=link.is_tech)
        )

    @router.callback_query(NewTicket.choosing_category, F.data.startswith("nt:cat:"))
    async def on_category(cb: CallbackQuery, state: FSMContext) -> None:
        try:
            cat_id = int(cb.data.rsplit(":", 1)[1])
        except ValueError:
            await cb.answer(texts.USE_BUTTONS, show_alert=True)
            return
        # A callback can outlive its category or be forged. Never accept its ID
        # as proof that the category remains available to this router.
        try:
            categories = _visible_categories(await category_cache.get())
        except GlpiError as exc:
            log.warning("new_ticket_category_lookup_failed error=%s", exc)
            await cb.answer(texts.NEW_NO_CATEGORIES, show_alert=True)
            return
        selected = next(
            (c for c in categories if c.id == cat_id and c.id > 0 and not c.is_deleted), None
        )
        if selected is None:
            await cb.answer(texts.INTAKE_CATEGORY_UNAVAILABLE, show_alert=True)
            return
        await state.update_data(category_id=cat_id, category_name=selected.completename)
        await state.set_state(NewTicket.choosing_urgency)
        await cb.message.edit_text(
            intake_texts.urgency_prompt() if intake else texts.NEW_CHOOSE_URGENCY,
            reply_markup=_urgency_keyboard(unified=intake is not None),
        )
        await cb.answer()

    async def _to_title_step(cb: CallbackQuery, state: FSMContext, urgency: int) -> None:
        await state.update_data(urgency=urgency)
        if intake is not None:
            await state.update_data(intake_urgent_pending=False)
            await cb.answer()
            await _open_attach_step(cb.message, state)
            return
        await state.set_state(NewTicket.entering_title)
        await cb.message.edit_text(texts.NEW_ENTER_TITLE, reply_markup=_cancel_keyboard())
        await cb.answer()

    @router.callback_query(NewTicket.choosing_urgency, F.data.startswith("nt:urg:"))
    async def on_urgency(cb: CallbackQuery, state: FSMContext) -> None:
        try:
            urgency = int(cb.data.rsplit(":", 1)[1])
        except ValueError:
            await cb.answer(texts.USE_BUTTONS)
            return
        if urgency not in (URGENCY_LOW, URGENCY_MEDIUM, URGENCY_HIGH, URGENCY_URGENT):
            await cb.answer(texts.USE_BUTTONS)
            return
        if urgency == URGENCY_URGENT:
            # Gate the urgent (prod) level behind an explicit warning; the level
            # is NOT stored until the user confirms.
            if intake is not None:
                await state.update_data(intake_urgent_pending=True)
            await cb.message.edit_text(
                intake_texts.urgent_warning() if intake else texts.URGENT_WARNING,
                reply_markup=_urgent_confirm_keyboard(unified=intake is not None),
            )
            await cb.answer()
            return
        await _to_title_step(cb, state, urgency)

    @router.callback_query(NewTicket.choosing_urgency, F.data == "nt:urg_confirm")
    async def on_urgent_confirm(cb: CallbackQuery, state: FSMContext) -> None:
        if intake is not None and not (await state.get_data()).get("intake_urgent_pending"):
            await cb.answer(texts.USE_BUTTONS)
            return
        await _to_title_step(cb, state, URGENCY_URGENT)

    @router.callback_query(NewTicket.choosing_urgency, F.data == "nt:urg_decline")
    async def on_urgent_decline(cb: CallbackQuery, state: FSMContext) -> None:
        # Back to the urgency choices — nothing is created as urgent.
        if intake is not None:
            await state.update_data(intake_urgent_pending=False)
        await cb.message.edit_text(
            intake_texts.urgency_prompt() if intake else texts.NEW_CHOOSE_URGENCY,
            reply_markup=_urgency_keyboard(unified=intake is not None),
        )
        await cb.answer()

    @router.message(NewTicket.entering_title, F.text)
    async def on_title(message: Message, state: FSMContext) -> None:
        title = message.text.strip()
        if len(title) > MAX_TITLE_LEN:
            await message.answer(texts.NEW_TITLE_TOO_LONG)
            return
        await state.update_data(title=title)
        data = await state.get_data()
        if data.get("description"):
            # Description was pre-filled (free-text flow) -> skip to attachments.
            await _open_attach_step(message, state)
            return
        await state.set_state(NewTicket.entering_description)
        await message.answer(texts.NEW_ENTER_DESCRIPTION, reply_markup=_cancel_keyboard())

    @router.message(NewTicket.entering_title)
    async def on_title_not_text(message: Message, state: FSMContext) -> None:
        await message.answer(texts.NEW_EXPECT_TEXT)

    intake_steps = (NewTicket.entering_description, NewTicket.choosing_urgency, NewTicket.attaching)
    if intake is not None:

        @router.message(
            StateFilter(*intake_steps), F.text | F.photo | F.document, notify.replied_ticket_id
        )
        async def on_reply_to_existing_ticket(message: Message) -> None:
            await message.answer(intake_texts.existing_ticket_reply())

    @router.message(NewTicket.entering_description, F.text)
    async def on_description(message: Message, state: FSMContext) -> None:
        if intake is not None:
            if not message.text.strip() or message.text.strip().casefold() in intake_controls:
                await message.answer(intake_texts.description_too_short())
                return
            data = await state.get_data()
            changes = _description_update(data, message.text)
            if not _has_four_words(changes["description"]):
                # A saved caption can be completed in several messages. Standalone
                # short descriptions still use the original retry behavior.
                if data.get("description"):
                    await state.update_data(**changes)
                await message.answer(intake_texts.description_too_short())
                return
            await state.update_data(**changes)
            await state.set_state(NewTicket.choosing_urgency)
            await message.answer(
                intake_texts.urgency_prompt(), reply_markup=_urgency_keyboard(unified=True)
            )
            return
        if not message.text.strip():
            await message.answer(texts.NEW_EXPECT_TEXT)
            return
        await state.update_data(description=message.text.strip())
        await _open_attach_step(message, state)

    def _description_update(data: dict, fragment: str) -> dict:
        # Preserve whitespace within each original message or caption.
        original = data.get("description", "")
        combined = f"{original}\n\n{fragment}" if original else fragment
        return {"description": combined, "intake_result": None}

    intake_controls = {
        label.casefold()
        for label in (
            *texts.ATTACH_SEND_WORDS,
            texts.BTN_CANCEL,
            texts.BTN_SEND_TICKET,
            texts.BTN_ATTACH_CANCEL_YES,
            texts.BTN_ATTACH_CANCEL_NO,
            texts.BTN_CREATE_TICKET,
            intake_texts.urgent_confirm_label(),
            intake_texts.urgent_decline_label(),
            *(intake_texts.urgency_label(value) for value in (2, 3, 4, 5)),
        )
    }

    def _is_extra_text(value: str) -> bool:
        stripped = value.strip()
        return bool(
            stripped
            and not re.match(r"^/\w+(?:@\w+)?(?:\s|$)", stripped)
            and stripped.casefold() not in intake_controls
        )

    def _current_urgency_keyboard(data: dict) -> InlineKeyboardMarkup:
        if data.get("intake_urgent_pending"):
            return _urgent_confirm_keyboard(unified=True)
        return _urgency_keyboard(unified=True)

    if intake is not None:

        @router.message(NewTicket.choosing_urgency, F.text)
        async def on_extra_description(message: Message, state: FSMContext) -> None:
            data = await state.get_data()
            reply = texts.USE_BUTTONS
            if _is_extra_text(message.text):
                await state.update_data(**_description_update(data, message.text))
                reply = intake_texts.details_added()
            await message.answer(reply, reply_markup=_current_urgency_keyboard(data))

    async def _open_attach_step(message: Message, state: FSMContext) -> None:
        if intake is None:
            await state.update_data(attachments=[])
        await state.set_state(NewTicket.attaching)
        await message.answer(
            intake_texts.attachment_prompt() if intake else texts.NEW_ATTACH_PROMPT,
            reply_markup=_attach_keyboard(),
        )

    attachment_steps = intake_steps if intake is not None else (NewTicket.attaching,)

    @router.message(StateFilter(*attachment_steps), F.photo | F.document)
    async def on_attachment(message: Message, state: FSMContext, raw_state: str) -> None:
        data = await state.get_data()
        if raw_state == NewTicket.entering_description:
            keyboard = _cancel_keyboard()
        elif raw_state == NewTicket.choosing_urgency:
            keyboard = _current_urgency_keyboard(data)
        else:
            keyboard = _attach_keyboard()
        pending = attachments.extract(message)
        if pending is None:
            await message.answer(texts.ATTACH_UNSUPPORTED, reply_markup=keyboard)
            return
        if attachments.too_large(pending):
            await message.answer(texts.ATTACH_TOO_LARGE, reply_markup=keyboard)
            return
        files = list(data.get("attachments", []))
        if intake is not None and any(f.get("message_id") == message.message_id for f in files):
            return
        if len(files) >= attachments.MAX_ATTACHMENTS:
            await message.answer(texts.ATTACH_TOO_MANY, reply_markup=keyboard)
            return
        item = {"file_id": pending.file_id, "filename": pending.filename, "mime": pending.mime}
        if intake is not None:
            item["message_id"] = message.message_id
        files.append(item)
        # An album arrives as N separate messages sharing media_group_id —
        # store every photo but confirm only once per album, not N times.
        group_id = message.media_group_id
        same_album = group_id is not None and group_id == data.get("last_album")
        changes = {}
        if intake is not None and message.caption and message.caption.strip():
            changes = _description_update(data, message.caption)
        await state.update_data(attachments=files, last_album=group_id, **changes)
        receipt = (
            texts.attach_added(len(files))
            if raw_state == NewTicket.attaching
            else intake_texts.files_added(len(files))
        )
        if raw_state == NewTicket.entering_description:
            if changes and _has_four_words(changes["description"]):
                await state.set_state(NewTicket.choosing_urgency)
                await message.answer(
                    receipt + "\n\n" + intake_texts.urgency_prompt(),
                    reply_markup=_urgency_keyboard(unified=True),
                )
                return
            receipt = intake_texts.description_too_short()
        if not same_album:
            await message.answer(receipt, reply_markup=keyboard)

    @router.message(NewTicket.entering_description)
    async def on_description_not_text(message: Message) -> None:
        await message.answer(texts.NEW_EXPECT_TEXT)

    @router.message(StateFilter(NewTicket.choosing_category, NewTicket.choosing_urgency))
    async def on_button_step_message(message: Message) -> None:
        await message.answer(texts.USE_BUTTONS)

    @router.message(NewTicket.attaching, F.text)
    async def on_attaching_text(
        message: Message, state: FSMContext, link: LinkedUser, bot: Bot
    ) -> None:
        # Text fallback for when the inline keyboard is unavailable.
        if message.text.strip().casefold() in texts.ATTACH_SEND_WORDS:
            await message.answer(texts.NEW_CREATING)
            await _create_ticket(message, state, link, bot)
            return
        if intake is not None and _is_extra_text(message.text):
            await state.update_data(**_description_update(await state.get_data(), message.text))
            await message.answer(intake_texts.details_added(), reply_markup=_attach_keyboard())
            return
        await message.answer(texts.ATTACH_UNSUPPORTED, reply_markup=_attach_keyboard())

    @router.message(NewTicket.attaching)
    async def on_attaching_other(message: Message) -> None:
        await message.answer(texts.ATTACH_UNSUPPORTED, reply_markup=_attach_keyboard())

    @router.message(NewTicket.submitting)
    async def on_submitting_message(message: Message) -> None:
        await message.answer(intake_texts.submitting_notice())

    @router.callback_query(NewTicket.submitting, F.data.startswith("nt:"))
    async def on_submitting_callback(cb: CallbackQuery) -> None:
        await cb.answer(intake_texts.submitting_notice())

    @router.callback_query(NewTicket.attaching, F.data == "nt:send")
    async def on_send(cb: CallbackQuery, state: FSMContext, link: LinkedUser, bot: Bot) -> None:
        # The user's intent is explicit — create the ticket even if the prompt
        # message can't be edited anymore (deleted / >48h old).
        await notify.safe_edit(cb, texts.NEW_CREATING)
        await cb.answer()
        await _create_ticket(cb.message, state, link, bot)

    @router.callback_query(NewTicket.attaching, F.data == "nt:attach_cancel")
    async def on_attach_cancel(cb: CallbackQuery) -> None:
        # Cancelling the whole ticket is destructive -> confirm first. Files and
        # state are kept until the user actually confirms.
        await cb.message.edit_text(
            texts.ATTACH_CANCEL_CONFIRM, reply_markup=_attach_cancel_keyboard()
        )
        await cb.answer()

    @router.callback_query(NewTicket.attaching, F.data == "nt:attach_back")
    async def on_attach_back(cb: CallbackQuery) -> None:
        await cb.message.edit_text(
            intake_texts.attachment_prompt() if intake else texts.NEW_ATTACH_PROMPT,
            reply_markup=_attach_keyboard(),
        )
        await cb.answer()

    async def _create_ticket(
        message: Message, state: FSMContext, link: LinkedUser, bot: Bot
    ) -> None:
        if intake is None:
            await _create_ticket_once(message, state, link, bot)
            return
        lock = submission_locks.setdefault(state.key, asyncio.Lock())
        async with lock:
            # Concurrent callback/text submits may already have matched the old
            # FSM state. Re-check under the lock before any external work.
            if await state.get_state() != NewTicket.attaching:
                return
            data = await state.get_data()
            if not str(data.get("description", "")).strip() or data.get("urgency") not in (
                URGENCY_LOW,
                URGENCY_MEDIUM,
                URGENCY_HIGH,
                URGENCY_URGENT,
            ):
                await message.answer(intake_texts.incomplete_notice())
                return
            await state.set_state(NewTicket.submitting)
            nonce = time.monotonic_ns()
            await state.update_data(intake_submission_nonce=nonce)

            async def still_current() -> bool:
                return (
                    await state.get_state() == NewTicket.submitting
                    and (await state.get_data()).get("intake_submission_nonce") == nonce
                )

            result = data.get("intake_result")
            if result is None:
                try:
                    decision = await intake.classify(data["description"])
                    result = decision.as_dict()
                except Exception:  # noqa: BLE001 - AI must never block ticket creation
                    log.warning("ticket_intake_classifier_fallback")
                    result = fallback_result(data["description"]).as_dict()
                if not await still_current():
                    return
                await state.update_data(intake_result=result)
            try:
                category_id = intake.category_id(result["category"])
                if type(category_id) is not int or category_id <= 0:
                    raise ValueError("invalid category id")
                # Deliberately bypass the 10-minute cache: a renamed/deleted
                # category must not silently become another classifier label.
                categories = await client.list_categories()
                selected = next((c for c in categories if c.id == category_id), None)
                if selected is None or not category_matches(selected, result["category"]):
                    raise ValueError("mapped category unavailable")
            except (GlpiError, KeyError, TypeError, ValueError) as exc:
                log.warning("ticket_intake_category_unavailable error_type=%s", type(exc).__name__)
                if not await still_current():
                    return
                await state.set_state(NewTicket.attaching)
                await message.answer(
                    intake_texts.category_unavailable(), reply_markup=_attach_keyboard()
                )
                return
            if not await still_current():
                # Another router may have started a different dialog while the
                # classifier ran. Never create from that replaced FSM context.
                return
            await state.update_data(
                title=result["title"], category_id=category_id, category_name=selected.completename
            )
            await _create_ticket_once(message, state, link, bot)

    async def _send_post_creation_notice(
        message: Message,
        text: str,
        *,
        ticket_id: int | None,
        reply_markup: ReplyKeyboardMarkup | None = None,
        attempts: int = 1,
    ) -> bool:
        """Retry only a Telegram notice; the GLPI write must never be repeated here."""
        for attempt in range(1, attempts + 1):
            try:
                async with asyncio.timeout(_POST_CREATE_SEND_TIMEOUT):
                    await message.answer(text, reply_markup=reply_markup)
                return True
            except Exception as exc:  # noqa: BLE001 - delivery cannot undo a GLPI POST
                log.warning(
                    "new_ticket_notice_failed ticket_id=%s attempt=%s error_type=%s",
                    ticket_id,
                    attempt,
                    type(exc).__name__,
                )
        return False

    async def _deliver_creation_result(
        message: Message,
        bot: Bot,
        text: str,
        *,
        ticket_id: int | None,
        reply_markup: ReplyKeyboardMarkup | None = None,
    ) -> bool:
        delivered = await _send_post_creation_notice(
            message, text, ticket_id=ticket_id, reply_markup=reply_markup, attempts=2
        )
        if delivered:
            return True
        # A callback originated from our attachment prompt. Editing that prompt
        # can still work when new messages are unavailable. User-authored text
        # submissions cannot be edited by the bot.
        if message.from_user is not None and message.from_user.id == bot.id:
            try:
                async with asyncio.timeout(_POST_CREATE_SEND_TIMEOUT):
                    await message.edit_text(text, reply_markup=None)
                return True
            except Exception as exc:  # noqa: BLE001 - best effort, no generic retry advice
                log.warning(
                    "new_ticket_result_edit_failed ticket_id=%s error_type=%s",
                    ticket_id,
                    type(exc).__name__,
                )
        log.warning("new_ticket_result_undelivered ticket_id=%s", ticket_id)
        return False

    async def _create_ticket_once(
        message: Message, state: FSMContext, link: LinkedUser, bot: Bot
    ) -> None:
        """Create the ticket from the FSM data and report to ``message.chat``."""
        data = await state.get_data()
        if legacy_restricted:
            # Cache/FSM contents are not authorization. This also blocks old
            # drafts from creating tickets in a newly reserved intake category.
            try:
                category_id = data.get("category_id")
                if not _category_allowed(category_id):
                    raise ValueError("legacy category not permitted")
                categories = _visible_categories(await client.list_categories())
                if not any(c.id == category_id for c in categories):
                    raise ValueError("legacy category unavailable")
            except (GlpiError, TypeError, ValueError) as exc:
                log.warning("legacy_category_unavailable error_type=%s", type(exc).__name__)
                # No POST was attempted: keep text and attachments for retry.
                await message.answer(
                    intake_texts.category_unavailable(), reply_markup=_attach_keyboard()
                )
                return
            if await state.get_state() != NewTicket.attaching or await state.get_data() != data:
                # A cancel/new dialog may have arrived during the GLPI lookup.
                return
        try:
            ticket_id = await client.create_ticket(
                name=data["title"],
                content=data["description"],
                urgency=data["urgency"],
                itilcategories_id=data.get("category_id"),
                # Requester is the linked employee, not the service account.
                requester_users_id=link.glpi_users_id,
            )
        except GlpiError as exc:
            log.warning("new_ticket_create_failed error_type=%s", type(exc).__name__)
            # A failed Telegram reply must not leave the draft in submitting.
            # In particular an unknown POST outcome must never be retried here.
            await state.clear()
            if intake is not None and (
                exc.response is None or exc.response.status_code not in (400, 401, 403, 404, 422)
            ):
                # A timeout/5xx/malformed 201 can hide a successful POST. Never
                # retry it automatically or claim that no ticket was created.
                await _deliver_creation_result(
                    message, bot, intake_texts.creation_uncertain(), ticket_id=None
                )
            else:
                await message.answer(texts.GLPI_ERROR)
            return
        if intake is not None:
            try:
                await repo.save_ticket_intake(
                    ticket_id,
                    {
                        **data["intake_result"],
                        "category_id": data["category_id"],
                        "original_description": data["description"],
                    },
                    int(time.time()),
                )
            except Exception as exc:  # noqa: BLE001 - the ticket already exists
                log.error(
                    "ticket_intake_save_failed ticket_id=%s error_type=%s",
                    ticket_id,
                    type(exc).__name__,
                )
        # Track it so the sync loop can notify this requester of updates.
        try:
            await repo.track_ticket(
                ticket_id=ticket_id,
                requester_tg_id=message.chat.id,
                requester_glpi_id=link.glpi_users_id,
                status=TICKET_STATUS_NEW,
                now=int(time.time()),
            )
        except Exception:  # noqa: BLE001 - tracking must never fail ticket creation
            log.exception("track_ticket_failed ticket_id=%s", ticket_id)

        files = data.get("attachments", [])
        uploaded, rejected = await _upload_attachments(bot, ticket_id, files)
        await state.clear()
        confirmed = await _deliver_creation_result(
            message,
            bot,
            texts.ticket_created(ticket_id, _ticket_url(ticket_id)),
            ticket_id=ticket_id,
            reply_markup=main_menu_keyboard(is_tech=link.is_tech),
        )
        if not confirmed:
            # The ticket and tracking already exist. Do not obscure a missing
            # confirmation with optional messages or encourage another POST.
            return
        if rejected:
            # Forbidden type: the user can act on this (rename / paste as text).
            await _send_post_creation_notice(
                message, texts.attachments_rejected(rejected), ticket_id=ticket_id
            )
        if files and uploaded + len(rejected) < len(files):
            await _send_post_creation_notice(
                message,
                texts.attachments_partial_failure(uploaded, len(files)),
                ticket_id=ticket_id,
            )
        # Off-hours: tell the requester when support will actually see it.
        notice = _quiet_notice(data["urgency"])
        if notice:
            await _send_post_creation_notice(message, notice, ticket_id=ticket_id)
        if workload is not None:
            # The ticket number is already delivered. An optional queue lookup
            # or Telegram notice must never turn success into a creation error.
            try:
                async with asyncio.timeout(5):
                    workload_notice = await workload.notice_for(
                        ticket_id=ticket_id, requester_tg_id=link.tg_id
                    )
                    if workload_notice:
                        await message.answer(workload_notice)
            except Exception as exc:  # noqa: BLE001 - optional post-creation information
                log.warning("workload_notice_failed error_type=%s", type(exc).__name__)
        if shadow is not None and intake is None:
            await shadow.observe(ticket_id, "new", data["title"], data["description"])

    async def _upload_attachments(
        bot: Bot, ticket_id: int, files: list[dict]
    ) -> tuple[int, list[str]]:
        """Upload each collected file; return (succeeded, names GLPI rejected by type)."""
        uploaded, rejected = 0, []
        for att in files:
            try:
                content = await attachments.download(bot, att["file_id"])
                await client.attach_document_to_ticket(
                    ticket_id, att["filename"], content, mime=att.get("mime")
                )
                uploaded += 1
            except GlpiDocumentRejected as exc:
                log.warning(
                    "attach_rejected ticket=%s file=%s reason=%s",
                    ticket_id,
                    exc.filename,
                    exc.reason,
                )
                rejected.append(exc.filename)
            except Exception:  # noqa: BLE001 - one bad file shouldn't sink the rest
                log.warning(
                    "attach_upload_failed ticket=%s file=%s", ticket_id, att.get("filename")
                )
        return uploaded, rejected

    # Cancel from any state (inline button).
    @router.callback_query(F.data == "nt:cancel")
    async def on_cancel_cb(cb: CallbackQuery, state: FSMContext, link: LinkedUser) -> None:
        if await state.get_state() == NewTicket.submitting:
            await cb.answer(intake_texts.submitting_notice())
            return
        await state.clear()
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception as exc:  # noqa: BLE001 - the prompt may be old/deleted
            log.debug("cancel_markup_cleanup_failed error=%s", exc)
        # One message: the cancel confirmation carries the role menu back.
        await cb.message.answer(
            texts.NEW_CANCELLED, reply_markup=main_menu_keyboard(is_tech=link.is_tech)
        )
        await cb.answer()

    # --- free text outside a dialog: offer to turn it into a ticket ----------
    def _pending_offers(data: dict) -> dict[str, str]:
        if "intake_offers" in data:
            return dict(data["intake_offers"])
        # An outstanding prompt from before offers carried a source ID.
        return {"": data["description"]} if data.get("description") else {}

    @router.message(StateFilter(None), F.text, ~F.text.startswith("/"))
    async def on_free_text(message: Message, state: FSMContext) -> None:
        if not message.text.strip():
            return
        if intake is None:
            await state.update_data(description=message.text.strip())
            await message.answer(texts.FREETEXT_OFFER, reply_markup=_offer_keyboard())
            return
        offers = _pending_offers(await state.get_data())
        offers[str(message.message_id)] = message.text
        # Bound drafts for users who send messages without answering the bot.
        offers = dict(list(offers.items())[-10:])
        # The approval router checks description before opening a dialog in DM.
        await state.update_data(intake_offers=offers, description=message.text)
        await message.reply(texts.FREETEXT_OFFER, reply_markup=_offer_keyboard(message))

    def _offer_key(cb: CallbackQuery, offers: dict[str, str]) -> str | None:
        if not isinstance(cb.message, Message) or cb.message.chat.id != cb.from_user.id:
            return None
        source = cb.message.reply_to_message
        if source and (
            not source.from_user
            or source.from_user.id != cb.from_user.id
            or source.chat.id != cb.message.chat.id
        ):
            return None
        parts = cb.data.split(":")
        if len(parts) == 5:
            chat_id, source_id = parts[3:]
            if chat_id == str(cb.message.chat.id) and (
                source is None or source_id == str(source.message_id)
            ):
                return source_id
            return None
        # Untagged prompts can only identify text through an actual reply to
        # the requester's original private message.
        if source and source.text:
            for key in (str(source.message_id), ""):
                if offers.get(key) == source.text:
                    return key
        return None

    @router.callback_query(StateFilter(None), F.data.regexp(r"^nt:offer:yes(?::[0-9]+:[0-9]+)?$"))
    async def on_offer_yes(cb: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        if intake is not None:
            offers = _pending_offers(data)
            description = offers.get(_offer_key(cb, offers))
            if not description:
                await cb.answer(texts.STALE_BUTTON)
                return
            if not _has_four_words(description):
                await state.clear()
                await state.set_state(NewTicket.entering_description)
                await cb.message.edit_text(
                    intake_texts.description_too_short(), reply_markup=_cancel_keyboard()
                )
                await cb.answer()
                return
            await state.set_data({"description": description})
            await state.set_state(NewTicket.choosing_urgency)
            await cb.message.edit_text(
                intake_texts.urgency_prompt(), reply_markup=_urgency_keyboard(unified=True)
            )
            await cb.answer()
            return
        if cb.data != "nt:offer:yes" or not data.get("description"):
            await cb.answer()
            return
        try:
            categories = _visible_categories(await category_cache.get())
        except GlpiError as exc:
            log.warning("new_ticket_categories_failed error=%s", exc)
            categories = None
        if not categories:
            if legacy_restricted:
                await cb.answer(texts.NEW_NO_CATEGORIES, show_alert=True)
                return
            await state.clear()
            await cb.message.edit_text(texts.NEW_NO_CATEGORIES)
            await cb.answer()
            return
        # Keep the stashed description; continue the FSM from category selection.
        await state.set_state(NewTicket.choosing_category)
        await cb.message.edit_text(
            texts.NEW_CHOOSE_CATEGORY, reply_markup=_categories_keyboard(categories)
        )
        await cb.answer()

    @router.callback_query(StateFilter(None), F.data.regexp(r"^nt:offer:no(?::[0-9]+:[0-9]+)?$"))
    async def on_offer_no(cb: CallbackQuery, state: FSMContext) -> None:
        offers = {}
        if intake is not None:
            offers = _pending_offers(await state.get_data())
            key = _offer_key(cb, offers)
            if key not in offers:
                await cb.answer(texts.STALE_BUTTON)
                return
            del offers[key]
        elif cb.data != "nt:offer:no":
            await cb.answer(texts.STALE_BUTTON)
            return
        if offers:
            await state.update_data(
                intake_offers=offers, description=next(reversed(offers.values()))
            )
        else:
            await state.clear()
        await cb.message.edit_text(texts.NEW_CANCELLED)
        await cb.answer()

    return router
