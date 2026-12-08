"""Кнопки под сообщениями бота."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from support_bot import texts

REPLY_START_PREFIX = "reply_"
REPLY_CALLBACK_PREFIX = "reply:"
CLOSE_CALLBACK_PREFIX = "close:"
MY_TICKET_CALLBACK_PREFIX = "my_ticket:"


def reply_keyboard(ticket_id: int, *, take: bool = False) -> InlineKeyboardMarkup:
    """Передает боту номер обращения и сообщение с карточкой."""
    button = InlineKeyboardButton(
        text=texts.BUTTON_TAKE_TICKET if take else texts.BUTTON_REPLY,
        callback_data=f"{REPLY_CALLBACK_PREFIX}{ticket_id}",
    )
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


def close_keyboard(ticket_id: int) -> InlineKeyboardMarkup:
    button = InlineKeyboardButton(
        text=texts.BUTTON_CLOSE, callback_data=f"{CLOSE_CALLBACK_PREFIX}{ticket_id}",
    )
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


def my_tickets_keyboard(tickets: list[tuple[int, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"#{ticket_id} – {texts.STATUS_NAMES[status]}",
            callback_data=f"{MY_TICKET_CALLBACK_PREFIX}{ticket_id}",
        )]
        for ticket_id, status in tickets
    ])


def my_ticket_actions(ticket_id: int, *, can_reply: bool) -> InlineKeyboardMarkup:
    close = close_keyboard(ticket_id)
    if not can_reply:
        return close
    row = reply_keyboard(ticket_id).inline_keyboard[0] + close.inline_keyboard[0]
    return InlineKeyboardMarkup(inline_keyboard=[row])
