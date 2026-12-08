"""Обращения и история сообщений в PostgreSQL."""

import logging
from dataclasses import dataclass
from datetime import datetime

from psycopg import AsyncConnection
from psycopg.rows import class_row, dict_row
from psycopg_pool import AsyncConnectionPool

ACTIVE_OPERATOR_STATUSES = ("operator_processing", "waiting_client")
logger = logging.getLogger(__name__)


async def open_pool(database_url: str) -> AsyncConnectionPool:
    """Пул – несколько готовых соединений с базой, хендлеры берут их по очереди."""
    # open=False и отдельный open советует открывать в async по документации
    pool = AsyncConnectionPool(database_url, open=False, timeout=10)
    await pool.open()
    return pool


async def accept_client_message(
    pool: AsyncConnectionPool, update_id: int, chat_id: int, text: str, *, telegram_message_id: int | None = None,
) -> tuple[int | None, str]:
    """Возвращает номер тикета и результат приема сообщения."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT ticket_id, outcome FROM public.accept_client_message(%s, %s, %s, %s)",
            (update_id, chat_id, text, telegram_message_id),
        )
        ticket_id, outcome = await cur.fetchone()
        return ticket_id, outcome


async def client_tickets(pool: AsyncConnectionPool, chat_id: int, limit: int = 5) -> list[tuple[int, str, datetime]]:
    """Последние обращения клиента: номер, статус и время создания, новые сверху."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, status, created_at FROM tickets WHERE chat_id = %s ORDER BY id DESC LIMIT %s",
            (chat_id, limit),
        )
        return await cur.fetchall()


async def operator_tickets(pool: AsyncConnectionPool, operator_id: int) -> list[tuple[int, str]]:
    """Возвращает только активные обращения назначенного оператора."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, status FROM public.tickets WHERE operator_id = %s AND status = ANY(%s) ORDER BY id DESC",
            (operator_id, list(ACTIVE_OPERATOR_STATUSES)),
        )
        return await cur.fetchall()


@dataclass(frozen=True)
class OperatorTicket:
    chat_id: int
    reply_round: int
    status: str
    operator_id: int | None

    def can_reply(self, operator_id: int) -> bool:
        return self.status == "operator_processing" and self.operator_id == operator_id


async def _operator_ticket(conn: AsyncConnection, ticket_id: int) -> OperatorTicket | None:
    async with conn.cursor(row_factory=class_row(OperatorTicket)) as cur:
        await cur.execute(
            "SELECT chat_id, reply_round, status, operator_id FROM public.tickets WHERE id = %s",
            (ticket_id,),
        )
        return await cur.fetchone()


async def operator_ticket(pool: AsyncConnectionPool, ticket_id: int) -> OperatorTicket | None:
    """Возвращает адресата, раунд и назначение тикета перед отправкой ответа."""
    async with pool.connection() as conn:
        return await _operator_ticket(conn, ticket_id)


async def claim_operator_ticket(
    pool: AsyncConnectionPool, ticket_id: int, operator_id: int,
) -> OperatorTicket | None:
    """Пробует назначить оператора и возвращает фактическое состояние тикета."""
    async with pool.connection() as conn:
        # SQL назначает свободный тикет, а чтение показывает владельца и при повторном открытии
        cur = await conn.execute("SELECT public.claim_operator_ticket(%s, %s)", (ticket_id, operator_id))
        (claimed,) = await cur.fetchone()
        ticket = await _operator_ticket(conn, ticket_id)
    if claimed:
        logger.info("Тикет %s назначен оператору %s", ticket_id, operator_id)
    return ticket


async def release_operator_ticket(pool: AsyncConnectionPool, ticket_id: int, operator_id: int, reply_round: int) -> bool:
    """Возвращает назначенный тикет в очередь операторов."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT public.release_operator_ticket(%s, %s, %s)", (ticket_id, operator_id, reply_round),
        )
        (released,) = await cur.fetchone()
        return released


async def group_card_message_id(
    pool: AsyncConnectionPool, ticket_id: int, group_id: int, reply_round: int,
) -> int | None:
    """Возвращает ID карточки в группе до освобождения тикета."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT telegram_message_id FROM public.bot_outbox "
            "WHERE ticket_id = %s AND telegram_chat_id = %s AND reply_round <= %s "
            "AND action = 'notify_operator' AND status = 'sent' AND telegram_message_id IS NOT NULL "
            "ORDER BY reply_round DESC, id DESC LIMIT 1",
            (ticket_id, group_id, reply_round),
        )
        row = await cur.fetchone()
        return row[0] if row is not None else None


async def ticket_details(
    pool: AsyncConnectionPool, ticket_id: int, *, operator_id: int | None = None,
) -> tuple[dict, list[dict]] | None:
    """Обращение, результат Worker и пять последних сообщений для оператора."""
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT id, status, category, priority, sentiment, wants_human, "
                "decision, decision_reason, answer, operator_id "
                "FROM public.tickets WHERE id = %s AND "
                "(%s::bigint IS NULL OR (operator_id = %s AND status = ANY(%s)))",
                (ticket_id, operator_id, operator_id, list(ACTIVE_OPERATOR_STATUSES)),
            )
            ticket = await cur.fetchone()
            if ticket is None:
                return None
            await cur.execute(
                "SELECT author, left(text, 300) AS text FROM public.messages "
                "WHERE ticket_id = %s ORDER BY id DESC LIMIT 5",
                (ticket_id,),
            )
            messages = await cur.fetchall()
            return ticket, list(reversed(messages))


async def confirm_operator_reply(
    pool: AsyncConnectionPool, ticket_id: int, reply_round: int, operator_id: int, text: str,
) -> bool:
    """Сохраняет отправленный ответ и переводит текущий раунд в ожидание клиента."""
    async with pool.connection() as conn:
        # PostgreSQL обновляет статус и записывает ответ в историю в одной транзакции
        cur = await conn.execute(
            "SELECT public.confirm_operator_reply(%s, %s, %s, %s)",
            (ticket_id, reply_round, operator_id, text),
        )
        (saved,) = await cur.fetchone()
        return saved


async def close_operator_ticket(pool: AsyncConnectionPool, ticket_id: int, operator_id: int) -> int | None:
    """Закрывает операторский тикет и возвращает чат клиента для уведомления."""
    async with pool.connection() as conn:
        # SQL-функция проверяет владельца и снимает ожидающие уведомления по тикету
        cur = await conn.execute(
            "SELECT public.close_operator_ticket(id, %s), chat_id FROM public.tickets WHERE id = %s",
            (operator_id, ticket_id),
        )
        row = await cur.fetchone()
        return row[1] if row is not None and row[0] else None
