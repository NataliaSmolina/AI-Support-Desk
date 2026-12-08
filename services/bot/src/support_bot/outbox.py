"""Отправка ответов, карточек и уведомлений из очереди Worker в Telegram."""

import asyncio
import logging
from dataclasses import dataclass
from typing import Literal

import psycopg
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import Message, ReplyParameters
from psycopg.rows import class_row
from psycopg_pool import AsyncConnectionPool

from support_bot import texts
from support_bot.config import BotSettings
from support_bot.keyboards import reply_keyboard

logger = logging.getLogger(__name__)

# Пауза перед следующей проверкой пустой очереди или после ошибки БД
POLL_INTERVAL_S = 2
# Как часто проверяем прерванные отправки
RECOVERY_INTERVAL_S = 30
# Сколько задача может оставаться в sending до перевода в unknown
# Даем запросу к Telegram время завершиться с запасом
STALE_SEND_AFTER_S = 120


@dataclass(frozen=True)
class OutboxTask:
    id: int
    ticket_id: int
    reply_round: int | None
    attempts: int
    action: str
    chat_id: int
    operator_id: int | None
    current_round: int
    ticket_status: str
    decision: str | None
    decision_reason: str | None
    priority: str | None
    answer: str | None
    question: str | None
    question_message_id: int | None


async def claim_next(pool: AsyncConnectionPool) -> OutboxTask | None:
    """Забирает одну готовую задачу и фиксирует попытку до запроса к Telegram."""
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=class_row(OutboxTask)) as cur:
            await cur.execute("""
                WITH picked AS (
                    SELECT id FROM public.bot_outbox
                    WHERE status = 'pending' AND next_attempt_at <= statement_timestamp()
                    ORDER BY next_attempt_at, id
                    LIMIT 1 FOR UPDATE SKIP LOCKED
                ), claimed AS (
                    UPDATE public.bot_outbox AS o
                    SET status = 'sending', attempts = o.attempts + 1, locked_at = clock_timestamp()
                    FROM picked WHERE o.id = picked.id
                    RETURNING o.id, o.ticket_id, o.reply_round, o.attempts, o.action, o.client_message_id
                )
                SELECT c.id, c.ticket_id, c.reply_round, c.attempts, c.action,
                       t.chat_id, t.operator_id, t.reply_round AS current_round, t.status AS ticket_status,
                       t.decision, t.decision_reason, t.priority, t.answer,
                       question.text AS question, question.telegram_message_id AS question_message_id
                FROM claimed AS c JOIN public.tickets AS t ON t.id = c.ticket_id
                LEFT JOIN LATERAL (
                    SELECT m.text, m.telegram_message_id FROM public.messages AS m
                    WHERE m.ticket_id = t.id AND m.author = 'client'
                        AND (c.client_message_id IS NULL OR m.id = c.client_message_id)
                    -- Первая карточка показывает исходный вопрос, даже если уточнение уже в очереди
                    ORDER BY CASE WHEN c.action = 'notify_operator' AND c.reply_round = 1 THEN m.id END,
                             m.id DESC LIMIT 1
                ) AS question ON TRUE
                """)
            return await cur.fetchone()


async def mark_stale_unknown(pool: AsyncConnectionPool, timeout_s: float) -> int:
    """Помечает зависшие отправки для проверки перед повтором."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "UPDATE public.bot_outbox SET status = 'unknown', locked_at = NULL, "
            "last_error = 'отправка прервалась' WHERE status = 'sending' "
            "AND locked_at <= statement_timestamp() - make_interval(secs => %s)",
            (timeout_s,),
        )
        return cur.rowcount


async def _finish(
    pool: AsyncConnectionPool,
    task: OutboxTask,
    status: Literal['pending', 'sent', 'unknown', 'failed'],
    *,
    error: str | None = None,
    retry_after: int | None = None,
    receipt: Message | None = None,
) -> None:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "UPDATE public.bot_outbox SET status = %s, locked_at = NULL, last_error = %s, "
            "next_attempt_at = COALESCE(clock_timestamp() + make_interval(secs => %s), next_attempt_at), "
            "telegram_chat_id = %s, telegram_message_id = %s, "
            "sent_at = CASE WHEN %s = 'sent' THEN clock_timestamp() END "
            "WHERE id = %s AND attempts = %s AND status IN ('sending', 'unknown')",
            (status, error, retry_after, receipt.chat.id if receipt else None,
             receipt.message_id if receipt else None, status, task.id, task.attempts),
        )
        if cur.rowcount == 0:
            logger.warning("Не записан результат %s задачи %s, попытка %s", status, task.id, task.attempts)


async def _confirm_auto_reply(pool: AsyncConnectionPool, task: OutboxTask, receipt: Message) -> bool:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT public.confirm_auto_reply(id, %s, %s) FROM public.bot_outbox "
            "WHERE id = %s AND attempts = %s",
            (receipt.chat.id, receipt.message_id, task.id, task.attempts),
        )
        row = await cur.fetchone()
        return row is not None and row[0]


def _delivery_error(task: OutboxTask, settings: BotSettings) -> str | None:
    followup = task.action == 'notify_operator_followup'
    if not followup and task.reply_round != task.current_round:
        return "устаревший раунд обращения"
    if task.action == 'send_client_reply':
        if task.ticket_status != 'ready' or task.decision != 'auto' or not (task.answer or '').strip():
            return "автоответ для этого обращения недоступен"
    elif task.action == 'notify_client_closed':
        if task.ticket_status != 'closed':
            return "обращение еще не закрыто"
    elif task.action == 'notify_operator' or followup:
        available_statuses = {'waiting_operator', 'operator_processing'}
        if followup:
            available_statuses.add('waiting_client')
        if task.ticket_status not in available_statuses or not task.question:
            return "уведомление для этого обращения недоступно"
        if task.operator_id is None and settings.operator_chat_id is None:
            return "не настроен чат операторов"
    else:
        return "неизвестное действие очереди"
    return None


async def process_next(bot: Bot, pool: AsyncConnectionPool, settings: BotSettings) -> bool:
    """Выполняет одну задачу. False означает, что готовых задач нет."""
    task = await claim_next(pool)
    if task is None:
        return False

    error = _delivery_error(task, settings)
    if error:
        await _finish(pool, task, 'failed', error=error)
        logger.warning("Задача %s не отправлена: %s", task.id, error)
        return True

    try:
        if task.action == 'send_client_reply':
            # Для старых тикетов без ID или удаленного вопроса Telegram отправит обычное сообщение
            reply = None
            if task.question_message_id is not None:
                reply = ReplyParameters(message_id=task.question_message_id, allow_sending_without_reply=True)
            receipt = await bot.send_message(chat_id=task.chat_id, text=task.answer, reply_parameters=reply)
        elif task.action == 'notify_client_closed':
            receipt = await bot.send_message(chat_id=task.chat_id, text=texts.closed_notice(task.ticket_id))
        else:
            receipt = await bot.send_message(
                chat_id=task.operator_id if task.operator_id is not None else settings.operator_chat_id,
                message_thread_id=settings.operator_thread_id if task.operator_id is None else None,
                text=texts.card(
                    task.question, task.ticket_id, reason=task.decision_reason, priority=task.priority,
                    followup=task.action == 'notify_operator_followup',
                ),
                reply_markup=reply_keyboard(task.ticket_id, take=task.operator_id is None),
            )
    except TelegramRetryAfter as exc:
        await _finish(pool, task, 'pending', error=type(exc).__name__, retry_after=exc.retry_after)
        logger.info("Задача %s отложена на %s с", task.id, exc.retry_after)
    except (TelegramNetworkError, TelegramServerError) as exc:
        await _finish(pool, task, 'unknown', error=type(exc).__name__)
        logger.warning("Нет подтверждения Telegram для задачи %s", task.id)
    except TelegramAPIError as exc:
        await _finish(pool, task, 'failed', error=type(exc).__name__)
        logger.warning("Telegram отклонил задачу %s: %s", task.id, type(exc).__name__)
    else:
        try:
            if task.action != 'send_client_reply':
                await _finish(pool, task, 'sent', receipt=receipt)
            elif not await _confirm_auto_reply(pool, task, receipt):
                await _finish(pool, task, 'unknown', error="база не подтвердила автоответ", receipt=receipt)
                logger.warning("База не приняла подтверждение автоответа для задачи %s", task.id)
        except psycopg.Error:
            logger.exception("Не удалось записать доставку задачи %s, сообщение %s", task.id, receipt.message_id)
            raise
    return True


async def run(bot: Bot, pool: AsyncConnectionPool, settings: BotSettings, stop: asyncio.Event) -> None:
    """Обрабатывает очередь до остановки бота и завершает начатую отправку."""
    loop = asyncio.get_running_loop()
    # Первую проверку зависших задач делаем при запуске бота
    next_recovery = loop.time()
    while not stop.is_set():
        try:
            if loop.time() >= next_recovery:
                stale = await mark_stale_unknown(pool, STALE_SEND_AFTER_S)
                next_recovery = loop.time() + RECOVERY_INTERVAL_S
                if stale:
                    logger.warning("Зависших отправок для проверки: %s", stale)
            if not stop.is_set() and await process_next(bot, pool, settings):
                # Пока есть готовые задачи, берем следующую без паузы
                continue
        except psycopg.Error:
            logger.exception("Не удалось обработать очередь бота")

        try:
            # При остановке прерываем ожидание сразу, без задержки на весь интервал
            await asyncio.wait_for(stop.wait(), timeout=POLL_INTERVAL_S)
        except TimeoutError:
            pass
