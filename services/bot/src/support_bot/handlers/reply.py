"""Один ручной ответ оператора в личном чате с ботом."""

import logging
import re
from dataclasses import dataclass, replace

import psycopg
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ForceReply, Message, MessageEntity
from psycopg_pool import AsyncConnectionPool

from support_bot import db, texts
from support_bot.config import BotSettings
from support_bot.keyboards import REPLY_CALLBACK_PREFIX, REPLY_START_PREFIX, close_keyboard, reply_keyboard

router = Router()
router.message.filter(F.chat.type == "private")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReplyCard:
    ticket_id: int
    chat_id: int
    message_id: int
    text: str
    entities: list[MessageEntity] | None = None


# Один переход из группы в личку на оператора. После /start карточка хранится в FSM.
pending_cards: dict[tuple[int, int], ReplyCard] = {}


@router.callback_query(F.data.startswith(REPLY_CALLBACK_PREFIX))
async def open_reply(
    callback: CallbackQuery, bot: Bot, settings: BotSettings, state: FSMContext,
    pool: AsyncConnectionPool | None = None,
) -> None:
    operator_id = callback.from_user.id
    if operator_id not in settings.operator_ids:
        await callback.answer(texts.NOT_OPERATOR, show_alert=True)
        return
    card = callback.message
    number = (callback.data or "").removeprefix(REPLY_CALLBACK_PREFIX)
    if (
        not isinstance(card, Message)
        or (
            card.chat.id != settings.operator_chat_id
            and not (card.chat.type == "private" and card.chat.id == operator_id)
        )
        or not card.text
        or not re.fullmatch(r"[1-9][0-9]{0,18}", number)
        or int(number) > 9_223_372_036_854_775_807
        or not card.text.startswith(f"Обращение #{number}\n")
    ):
        await callback.answer(texts.REPLY_LINK_INVALID, show_alert=True)
        return
    selection = ReplyCard(int(number), card.chat.id, card.message_id, card.text, card.entities)
    if card.chat.type == "private":
        if await state.get_state() is not None:
            await callback.answer(texts.REPLY_ALREADY_OPEN, show_alert=True)
            return
        await callback.answer()
        await begin_reply(card, selection, operator_id, state, bot, pool)
        return
    username = (await bot.me()).username
    if not username:
        await callback.answer(texts.REPLY_LINK_INVALID, show_alert=True)
        return
    pending_cards[bot.id, operator_id] = selection
    await callback.answer(url=f"https://t.me/{username}?start={REPLY_START_PREFIX}{number}")


class OperatorReply(StatesGroup):
    waiting_for_text = State()


def is_operator(message: Message, settings: BotSettings) -> bool:
    return message.from_user is not None and message.from_user.id in settings.operator_ids


@router.message(CommandStart(deep_link=True, magic=F.args.startswith(REPLY_START_PREFIX)))
async def start_reply(
    message: Message, command: CommandObject, state: FSMContext, settings: BotSettings, bot: Bot,
    pool: AsyncConnectionPool | None = None,
) -> None:
    if not is_operator(message, settings):
        await message.answer(texts.NOT_OPERATOR)
        return
    number = (command.args or "").removeprefix(REPLY_START_PREFIX)
    if not re.fullmatch(r"[0-9]{1,19}", number) or not 0 < int(number) <= 9_223_372_036_854_775_807:
        await message.answer(texts.REPLY_LINK_INVALID)
        return
    if await state.get_state() is not None:
        await message.answer(texts.REPLY_ALREADY_OPEN)
        return

    ticket_id = int(number)
    key = (bot.id, message.from_user.id)
    card = pending_cards.get(key)
    if card is None or card.ticket_id != ticket_id:
        await message.answer(texts.REPLY_OPEN_FROM_CARD)
        return
    await begin_reply(message, card, message.from_user.id, state, bot, pool)


async def begin_reply(
    message: Message, card: ReplyCard, operator_id: int, state: FSMContext, bot: Bot,
    pool: AsyncConnectionPool | None,
) -> None:
    if pool is None:
        await message.answer(texts.TICKET_UNAVAILABLE)
        return
    ticket_id = card.ticket_id
    try:
        # Закрепляем тикет, когда оператор открывает ввод в личке
        ticket = await db.claim_operator_ticket(pool, ticket_id, operator_id)
    except psycopg.Error:
        logger.exception("Не удалось взять обращение %s", ticket_id)
        await message.answer(texts.TICKET_UNAVAILABLE)
        return
    if ticket is None:
        await message.answer(texts.TICKET_NOT_FOUND)
        return
    if not ticket.can_reply(operator_id):
        await message.answer(
            texts.REPLY_TICKET_TAKEN if ticket.status == "operator_processing" else texts.REPLY_TICKET_INACTIVE,
        )
        return

    active_card = card
    if card.chat_id != operator_id:
        assigned_text = texts.card_operator_status(card.text, message.from_user.full_name)
        if assigned_text != card.text:
            try:
                await bot.edit_message_text(
                    chat_id=card.chat_id, message_id=card.message_id, text=assigned_text,
                    reply_markup=reply_keyboard(ticket_id), parse_mode=None,
                )
            except TelegramAPIError:
                logger.exception("Не удалось показать назначение на карточке обращения %s", ticket_id)
            else:
                active_card = replace(card, text=assigned_text, entities=None)

    prompt = await message.answer(
        f"{texts.REPLY_PROMPT_PREFIX}{ticket_id}. Для отмены отправьте /cancel.",
        reply_markup=ForceReply(input_field_placeholder="Ответ клиенту"),
    )
    # Пока Telegram отправлял подсказку, оператор мог нажать на другую карточку
    key = (state.key.bot_id, operator_id)
    if pending_cards.get(key) is card:
        pending_cards.pop(key)
    # Запоминаем раунд, чтобы подсказка подходила только к этому этапу переписки
    await state.set_data({
        "ticket_id": ticket_id, "reply_round": ticket.reply_round, "prompt_id": prompt.message_id, "card": active_card,
    })
    await state.set_state(OperatorReply.waiting_for_text)


@router.message(Command("cancel"))
async def cancel_reply(message: Message, state: FSMContext, settings: BotSettings) -> None:
    if not is_operator(message, settings):
        await message.answer(texts.NOT_OPERATOR)
        return
    pending_cards.pop((state.key.bot_id, message.from_user.id), None)
    if await state.get_state() != OperatorReply.waiting_for_text.state:
        await message.answer(texts.REPLY_NOT_OPEN)
        return
    selection = await state.get_data()
    await state.clear()
    logger.info("Оператор %s отменил ввод ответа на тикет %s", message.from_user.id, selection.get("ticket_id"))
    await message.answer(texts.REPLY_CANCELLED)


def is_reply_to_prompt(message: Message, bot: Bot) -> bool:
    original = message.reply_to_message
    return (
        original is not None
        and original.from_user is not None
        and original.from_user.id == bot.id
        and (original.text or "").startswith(texts.REPLY_PROMPT_PREFIX)
    )


@router.message(is_reply_to_prompt)
async def send_reply(
    message: Message, bot: Bot, state: FSMContext, settings: BotSettings,
    pool: AsyncConnectionPool | None = None,
) -> None:
    if not is_operator(message, settings):
        await message.answer(texts.NOT_OPERATOR)
        return
    if await state.get_state() != OperatorReply.waiting_for_text.state:
        await message.answer(texts.REPLY_NOT_OPEN)
        return
    selection = await state.get_data()
    original = message.reply_to_message
    if original is None or original.message_id != selection["prompt_id"]:
        await message.answer(texts.REPLY_USE_PROMPT)
        return
    if not message.text or not message.text.strip() or message.text.startswith("/"):
        await message.answer(texts.REPLY_TEXT_REQUIRED)
        return
    if pool is None:
        await message.answer(texts.TICKET_UNAVAILABLE)
        return
    ticket_id = selection["ticket_id"]
    reply_round = selection["reply_round"]
    operator_id = message.from_user.id
    reply_text = message.text
    try:
        ticket = await db.operator_ticket(pool, ticket_id)
    except psycopg.Error:
        logger.exception("Не удалось получить чат обращения %s", ticket_id)
        await message.answer(texts.TICKET_UNAVAILABLE)
        return
    if ticket is None:
        await state.clear()
        await message.answer(texts.TICKET_NOT_FOUND)
        return
    # Пока оператор писал текст, назначение, статус или раунд могли измениться
    if not ticket.can_reply(operator_id) or ticket.reply_round != reply_round:
        await state.clear()
        await message.answer(texts.REPLY_TICKET_INACTIVE)
        return

    try:
        await bot.send_message(chat_id=ticket.chat_id, text=reply_text)
    except TelegramForbiddenError:
        logger.warning("Telegram запретил отправку по обращению %s", ticket_id)
        await message.answer(texts.CLIENT_BLOCKED)
        return
    except TelegramAPIError:
        logger.exception("Telegram не подтвердил отправку по обращению %s", ticket_id)
        await state.clear()
        await message.answer(texts.REPLY_SEND_UNCONFIRMED)
        return

    await state.clear()
    try:
        # Записываем ручной ответ в историю после подтверждения Telegram
        saved = await db.confirm_operator_reply(pool, ticket_id, reply_round, operator_id, reply_text)
    except psycopg.Error:
        logger.exception("Ответ отправлен, но не сохранен для обращения %s", ticket_id)
        saved = False
    else:
        if not saved:
            logger.warning("База не подтвердила ответ оператора по обращению %s, раунд %s", ticket_id, reply_round)

    card = selection["card"]
    warning = None if saved else texts.REPLY_SAVE_FAILED
    card_text = (
        texts.card_operator_status(card.text, message.from_user.full_name)
        if saved else f"{card.text}\n\nОтвет отправлен, история не сохранена."
    )
    try:
        await bot.edit_message_text(
            chat_id=card.chat_id,
            message_id=card.message_id,
            text=card_text,
            reply_markup=close_keyboard(ticket_id) if saved else None,
            entities=card.entities,
            parse_mode=None,
        )
    except TelegramAPIError:
        logger.exception("Не удалось обновить карточку обращения %s", ticket_id)
        warning = f"{warning}\n{texts.CARD_UPDATE_FAILED}" if warning else texts.CARD_UPDATE_FAILED
    await message.answer(warning or f"Ответ на обращение #{ticket_id} отправлен.")


@router.message(OperatorReply.waiting_for_text, ~F.text.startswith("/"))
async def remind_to_reply(message: Message) -> None:
    await message.answer(texts.REPLY_USE_PROMPT)
