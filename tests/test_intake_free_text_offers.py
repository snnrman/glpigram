"""Each private-chat intake offer refers to its own original message."""

import pytest

from bot import texts
from bot.handlers.new_ticket import NewTicket
from tests.test_access import _cb, _dm
from tests.test_intake_form import _harness
from tests.test_new_ticket import CHAT, _cb_update, _last_text, _text_update

FIRST = "  Не открывается\nофисная почта  "
SECOND = "  На компьютере пропал звук!  "


async def _offer(h, message_id, text):
    await h.dp.feed_update(h.bot, _text_update(h.bot, message_id, text))
    confirm, cancel = h.bot.sent[-1][1].inline_keyboard[0]
    return confirm.callback_data, cancel.callback_data


@pytest.mark.parametrize("selected", [0, 1])
async def test_selected_offer_sends_exact_original_text_and_expires_the_other(selected):
    h = _harness()
    first, _ = await _offer(h, 10, FIRST)
    second, _ = await _offer(h, 12, SECOND)
    buttons = [first, second]
    expected = [FIRST, SECOND][selected]
    await h.dp.feed_update(h.bot, _cb_update(h.bot, 20, buttons[selected]))
    assert await h.ctx.get_state() == NewTicket.choosing_urgency
    await h.dp.feed_update(h.bot, _cb_update(h.bot, 21, "nt:urg:3"))
    await h.dp.feed_update(h.bot, _cb_update(h.bot, 22, "nt:send"))
    h.intake.classify.assert_awaited_once_with(expected)
    assert h.client.create_ticket.await_args.kwargs["content"] == expected

    await _offer(h, 24, "Третий независимый запрос про монитор")
    await h.dp.feed_update(h.bot, _cb_update(h.bot, 25, buttons[1 - selected]))
    assert _last_text(h.bot) == texts.STALE_BUTTON
    assert await h.ctx.get_state() is None


async def test_ambiguous_untagged_callback_and_cancel_cannot_select_another_offer():
    h = _harness()
    first, cancel_first = await _offer(h, 10, FIRST)
    second, _ = await _offer(h, 12, SECOND)
    for action in ("yes", "no"):
        await h.dp.feed_update(h.bot, _cb_update(h.bot, 11, f"nt:offer:{action}"))
        assert _last_text(h.bot) == texts.STALE_BUTTON
        assert await h.ctx.get_state() is None
    await h.dp.feed_update(h.bot, _cb_update(h.bot, 13, cancel_first))
    assert _last_text(h.bot) == texts.NEW_CANCELLED
    await h.dp.feed_update(h.bot, _cb_update(h.bot, 14, first))
    assert _last_text(h.bot) == texts.STALE_BUTTON
    await h.dp.feed_update(h.bot, _cb_update(h.bot, 15, second))
    assert await h.ctx.get_data() == {"description": SECOND}


async def test_preexisting_offer_needs_the_original_reply_after_a_new_message():
    h = _harness()
    await h.ctx.set_data({"description": FIRST})
    await _offer(h, 12, SECOND)
    await h.dp.feed_update(h.bot, _cb_update(h.bot, 11, "nt:offer:yes"))
    assert _last_text(h.bot) == texts.STALE_BUTTON
    assert await h.ctx.get_state() is None

    original = _dm(h.bot, 10, CHAT, FIRST).message
    prompt = _dm(h.bot, 11, CHAT, texts.FREETEXT_OFFER, reply_to=original).message
    await h.dp.feed_update(h.bot, _cb(h.bot, 21, CHAT, "nt:offer:yes", message=prompt))
    assert await h.ctx.get_state() == NewTicket.choosing_urgency
    assert await h.ctx.get_data() == {"description": FIRST}


async def test_single_offer_needs_its_own_chat_and_source():
    h = _harness()
    confirm, _ = await _offer(h, 10, FIRST)
    for data in ("nt:offer:yes", f"nt:offer:yes:{CHAT + 1}:10"):
        await h.dp.feed_update(h.bot, _cb_update(h.bot, 11, data))
        assert _last_text(h.bot) == texts.STALE_BUTTON
        assert await h.ctx.get_state() is None
    unrelated = _dm(h.bot, 9, CHAT, SECOND).message
    prompt = _dm(h.bot, 11, CHAT, texts.FREETEXT_OFFER, reply_to=unrelated).message
    await h.dp.feed_update(h.bot, _cb(h.bot, 15, CHAT, confirm, message=prompt))
    assert _last_text(h.bot) == texts.STALE_BUTTON
    assert await h.ctx.get_state() is None
    await h.dp.feed_update(h.bot, _cb_update(h.bot, 20, confirm))
    assert await h.ctx.get_data() == {"description": FIRST}


async def test_short_offer_cannot_borrow_words_from_another_offer():
    h = _harness()
    short, _ = await _offer(h, 10, "Нет сети")
    await _offer(h, 12, SECOND)
    await h.dp.feed_update(h.bot, _cb_update(h.bot, 13, short))
    assert await h.ctx.get_state() == NewTicket.entering_description
    assert not (await h.ctx.get_data()).get("description")
    h.intake.classify.assert_not_awaited()
