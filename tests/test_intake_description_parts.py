from unittest.mock import AsyncMock

import pytest
from aiogram.types import Document, PhotoSize

from bot import texts
from bot.glpi.client import GlpiError
from bot.handlers.new_ticket import NewTicket
from bot.services.attachments import MAX_TG_FILE_BYTES
from bot.texts import intake as intake_texts
from tests.test_access import REQUESTER_ID, _cb, _dm
from tests.test_intake_form import DESCRIPTION, _at_attachments, _harness
from tests.test_new_ticket import _cb_update, _text_update

pytest_plugins = ("tests.test_intake_integration",)


def _photo(bot, uid, caption=None, *, album=None, size=20, reply_to=None):
    photo = PhotoSize(
        file_id=f"file-{uid}", file_unique_id=f"photo-{uid}", width=90, height=90, file_size=size
    )
    return _dm(
        bot,
        uid,
        REQUESTER_ID,
        None,
        photo=[photo],
        caption=caption,
        media_group_id=album,
        reply_to=reply_to,
    )


async def test_all_accepted_messages_and_captions_reach_glpi_and_history(intake_env, monkeypatch):
    dp, bot, client, repo, intake, _ = intake_env
    download = AsyncMock(return_value=b"file")
    monkeypatch.setattr("bot.handlers.new_ticket.attachments.download", download)
    title = "Не могу скачать отчёт"
    first = _photo(bot, 2, title, album="screens")
    last_caption = "  В логах <timeout>\nи код 504.  "
    document = Document(file_id="logfile", file_unique_id="log", file_name="error.txt")
    updates = [
        _dm(bot, 1, REQUESTER_ID, "/new"),
        first,
        first,
        _photo(bot, 3, "второй экран", album="screens"),
        _photo(bot, 4, album="screens"),
        _dm(bot, 5, REQUESTER_ID, "Вчера работало."),
        _cb(bot, 6, REQUESTER_ID, "nt:urg:3"),
        _dm(bot, 7, REQUESTER_ID, "/var/log/report содержит ошибку."),
        _dm(bot, 8, REQUESTER_ID, None, document=document, caption=last_caption),
        _photo(bot, 9, "этот файл отклонён", size=MAX_TG_FILE_BYTES + 1),
        _dm(bot, 10, REQUESTER_ID, "готово"),
    ]
    for update in updates:
        await dp.feed_update(bot, update)
    complete = "\n\n".join(
        (title, "второй экран", "Вчера работало.", "/var/log/report содержит ошибку.", last_caption)
    )
    intake.classify.assert_awaited_once_with(complete)
    client.create_ticket.assert_awaited_once()
    assert client.create_ticket.await_args.kwargs["content"] == complete
    assert client.create_ticket.await_args.kwargs["name"] == intake.classify.return_value.title
    assert (await repo.get_ticket_intake(77))["original_description"] == complete
    assert [call.args[1] for call in download.await_args_list] == [
        "file-2",
        "file-3",
        "file-4",
        "logfile",
    ]
    assert client.attach_document_to_ticket.await_count == 4


@pytest.mark.parametrize("caption", [None, "504"])
async def test_file_can_precede_four_word_description(intake_env, monkeypatch, caption):
    dp, bot, client, repo, intake, _ = intake_env
    monkeypatch.setattr(
        "bot.handlers.new_ticket.attachments.download", AsyncMock(return_value=b"x")
    )
    await dp.feed_update(bot, _dm(bot, 1, REQUESTER_ID, "/new"))
    await dp.feed_update(bot, _photo(bot, 2, caption))
    assert bot.sent[-1][1] == "опишите проблему чуть подробнее"
    await dp.feed_update(bot, _cb(bot, 3, REQUESTER_ID, "nt:urg:3"))
    await dp.feed_update(bot, _cb(bot, 4, REQUESTER_ID, "nt:send"))
    client.create_ticket.assert_not_awaited()
    await dp.feed_update(bot, _dm(bot, 5, REQUESTER_ID, DESCRIPTION))
    await dp.feed_update(bot, _cb(bot, 6, REQUESTER_ID, "nt:urg:3"))
    await dp.feed_update(bot, _cb(bot, 7, REQUESTER_ID, "nt:send"))
    combined = caption + "\n\n" + DESCRIPTION if caption else DESCRIPTION
    intake.classify.assert_awaited_once_with(combined)
    assert (await repo.get_ticket_intake(77))["original_description"] == combined
    client.attach_document_to_ticket.assert_awaited_once()


@pytest.mark.parametrize("final_caption", [False, True])
async def test_short_caption_and_later_parts_complete_four_words(
    intake_env, monkeypatch, final_caption
):
    dp, bot, client, _, intake, _ = intake_env
    monkeypatch.setattr(
        "bot.handlers.new_ticket.attachments.download", AsyncMock(return_value=b"x")
    )
    await dp.feed_update(bot, _dm(bot, 1, REQUESTER_ID, "/new"))
    await dp.feed_update(bot, _photo(bot, 2, "Ошибка"))
    assert bot.sent[-1][1] == "опишите проблему чуть подробнее"
    await dp.feed_update(bot, _dm(bot, 3, REQUESTER_ID, intake_texts.urgency_label(2)))
    assert bot.sent[-1][1] == "опишите проблему чуть подробнее"
    await dp.feed_update(bot, _dm(bot, 4, REQUESTER_ID, "при"))
    assert bot.sent[-1][1] == "опишите проблему чуть подробнее"
    if final_caption:
        final = _photo(bot, 5, "загрузке отчёта")
    else:
        final = _dm(bot, 5, REQUESTER_ID, "загрузке отчёта")
    await dp.feed_update(bot, final)
    assert intake_texts.urgency_prompt() in bot.sent[-1][1]
    await dp.feed_update(bot, _dm(bot, 6, REQUESTER_ID, intake_texts.urgency_label(3)))
    await dp.feed_update(bot, _cb(bot, 7, REQUESTER_ID, "nt:urg:3"))
    await dp.feed_update(bot, _photo(bot, 8, texts.BTN_MY_TICKETS))
    await dp.feed_update(bot, _dm(bot, 9, REQUESTER_ID, texts.BTN_ATTACH_CANCEL_YES))
    await dp.feed_update(bot, _cb(bot, 10, REQUESTER_ID, "nt:send"))
    combined = "Ошибка\n\nпри\n\nзагрузке отчёта\n\n" + texts.BTN_MY_TICKETS
    intake.classify.assert_awaited_once_with(combined)
    assert client.create_ticket.await_args.kwargs["content"] == combined


async def test_reply_to_existing_ticket_stays_out_of_open_draft(intake_env, monkeypatch):
    dp, bot, client, _, intake, _ = intake_env
    download = AsyncMock(return_value=b"x")
    monkeypatch.setattr("bot.handlers.new_ticket.attachments.download", download)
    notification = await bot.send_message(REQUESTER_ID, "Комментарий по заявке №123")
    await dp.feed_update(bot, _dm(bot, 1, REQUESTER_ID, "/new"))
    prompt = bot.delivered[-1][0]
    await dp.feed_update(bot, _dm(bot, 2, REQUESTER_ID, DESCRIPTION, reply_to=notification))
    assert bot.sent[-1][1] == intake_texts.existing_ticket_reply()
    await dp.feed_update(bot, _dm(bot, 3, REQUESTER_ID, DESCRIPTION, reply_to=prompt))
    await dp.feed_update(bot, _photo(bot, 4, "по другой заявке", reply_to=notification))
    assert bot.sent[-1][1] == intake_texts.existing_ticket_reply()
    await dp.feed_update(bot, _cb(bot, 5, REQUESTER_ID, "nt:urg:3"))
    await dp.feed_update(bot, _dm(bot, 6, REQUESTER_ID, "готово", reply_to=notification))
    assert bot.sent[-1][1] == intake_texts.existing_ticket_reply()
    client.create_ticket.assert_not_awaited()
    await dp.feed_update(bot, _cb(bot, 7, REQUESTER_ID, "nt:send"))
    intake.classify.assert_awaited_once_with(DESCRIPTION)
    assert client.create_ticket.await_args.kwargs["content"] == DESCRIPTION
    download.assert_not_awaited()


async def test_edit_after_category_failure_reclassifies_the_complete_description():
    h = _harness()
    await _at_attachments(h)
    categories = h.client.list_categories.return_value
    h.client.list_categories.side_effect = [GlpiError("Unavailable"), categories]
    await h.dp.feed_update(h.bot, _cb_update(h.bot, 1, "nt:send"))
    assert await h.ctx.get_state() == NewTicket.attaching
    await h.dp.feed_update(h.bot, _text_update(h.bot, 2, "Additional context"))
    await h.dp.feed_update(h.bot, _cb_update(h.bot, 3, "nt:send"))
    expected = DESCRIPTION + "\n\nAdditional context"
    assert [call.args[0] for call in h.intake.classify.await_args_list] == [DESCRIPTION, expected]
    assert h.client.create_ticket.await_args.kwargs["content"] == expected
