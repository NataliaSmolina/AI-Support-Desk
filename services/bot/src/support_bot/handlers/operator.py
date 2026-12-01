"""Команды группы операторов и закрытие обращений."""

import logging
import re

import psycopg
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from psycopg_pool import AsyncConnectionPool

from support_bot import db, texts
from support_bot.config import BotSettings
from support_bot.keyboards import CLOSE_CALLBACK_PREFIX, close_keyboard

# Команды работают только в группах
GROUP_CHAT = F.chat.type.in_({"group", "supergroup"})

router = Router()
router.message.filter(GROUP_CHAT)
logger = logging.getLogger(__name__)


@router.message(Command("chat_id"))
async def chat_id(message: Message) -> None:
    """Подсказывает номера группы и темы, чтобы вписать их в .env."""
    await message.answer(texts.chat_ids(message.chat.id, message.message_thread_id))


@router.message(Command("ticket"))
async def ticket_command(
    message: Message, command: CommandObject, settings: BotSettings, pool: AsyncConnectionPool | None = None,
) -> None:
    """Показывает сведения об обращении оператору в настроенной группе."""
    if (
        settings.operator_chat_id is None
        or message.chat.id != settings.operator_chat_id
        or message.from_user is None
        or message.from_user.id not in settings.operator_ids
    ):
        return
    args = command.args or ""
    if not re.fullmatch(r"[0-9]{1,19}", args) or not 0 < int(args) <= 9_223_372_036_854_775_807:
        await message.answer(texts.TICKET_USAGE)
        return
    if pool is None:
        await message.answer(texts.TICKET_UNAVAILABLE)
        return
    ticket_id = int(args)
    try:
        details = await db.ticket_details(pool, ticket_id)
    except psycopg.Error:
        logger.exception("Не удалось получить тикет %s", ticket_id)
        await message.answer(texts.TICKET_UNAVAILABLE)
        return
    if details is None:
        await message.answer(texts.TICKET_NOT_FOUND)
        return
    ticket, messages = details
    reply_markup = None
    if ticket["status"] in {"operator_processing", "waiting_client"} and ticket.get("operator_id") == message.from_user.id:
        reply_markup = close_keyboard(ticket_id)
    await message.answer(**texts.ticket_details(ticket, messages).as_kwargs(), reply_markup=reply_markup)


@router.callback_query(F.data.startswith(CLOSE_CALLBACK_PREFIX))
async def close_ticket(
    callback: CallbackQuery, bot: Bot, settings: BotSettings, pool: AsyncConnectionPool | None = None,
) -> None:
    card = callback.message
    operator_id = callback.from_user.id
    if (
        operator_id not in settings.operator_ids
        or not isinstance(card, Message)
        or (
            card.chat.id != settings.operator_chat_id
            and not (card.chat.type == "private" and card.chat.id == operator_id)
        )
    ):
        await callback.answer(texts.NOT_OPERATOR, show_alert=True)
        return
    number = (callback.data or "").removeprefix(CLOSE_CALLBACK_PREFIX)
    if (
        not re.fullmatch(r"[1-9][0-9]{0,18}", number)
        or int(number) > 9_223_372_036_854_775_807
        or not (card.text or "").startswith(f"Обращение #{number}\n")
    ):
        await callback.answer(texts.CARD_OUTDATED, show_alert=True)
        return
    if pool is None:
        await callback.answer(texts.TICKET_UNAVAILABLE, show_alert=True)
        return

    ticket_id = int(number)
    try:
        client_id = await db.close_operator_ticket(pool, ticket_id, operator_id)
    except psycopg.Error:
        logger.exception("Не удалось закрыть обращение %s", ticket_id)
        await callback.answer(texts.TICKET_UNAVAILABLE, show_alert=True)
        return
    if client_id is None:
        await callback.answer(texts.CLOSE_TICKET_UNAVAILABLE, show_alert=True)
        return

    # Закрытие уже сохранено, ошибки Telegram не отменяют его
    try:
        await callback.answer(texts.TICKET_CLOSED)
    except TelegramAPIError:
        logger.exception("Не удалось подтвердить нажатие кнопки закрытия обращения %s", ticket_id)
    try:
        await bot.edit_message_text(
            chat_id=card.chat.id, message_id=card.message_id,
            text=f"{card.text}\n\n{texts.TICKET_CLOSED}", entities=card.entities, parse_mode=None,
        )
    except TelegramAPIError:
        logger.exception("Не удалось обновить карточку закрытого обращения %s", ticket_id)
    try:
        await bot.send_message(chat_id=client_id, text=texts.closed_notice(ticket_id))
    except TelegramAPIError:
        logger.exception("Не удалось уведомить клиента о закрытии обращения %s", ticket_id)


# Уже отправленные карточки сохраняют старые callback-кнопки.
@router.callback_query(F.data.startswith(("draft:", "ticket_draft:")))
async def outdated_card(callback: CallbackQuery) -> None:
    await callback.answer(texts.CARD_OUTDATED, show_alert=True)
