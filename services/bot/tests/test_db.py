"""Тесты на настоящей базе. Запуск: uv run pytest -m integration services/bot

Все записи делаются в транзакции, которая в конце откатывается, – в общей базе ничего не остается.
"""

from contextlib import asynccontextmanager

import psycopg
import pytest
from pydantic import ValidationError

from support_bot import db
from support_bot.config import BotSettings

# Обычный uv run pytest эти тесты пропускает – нужна база
pytestmark = pytest.mark.integration

UPDATE_ID = 999_000_001


class RollbackPool:
    """Подмена пула: отдает одно и то же соединение, внутри которого открыта откатываемая транзакция."""

    def __init__(self, conn: psycopg.AsyncConnection):
        self.conn = conn

    @asynccontextmanager
    async def connection(self):
        yield self.conn


@pytest.fixture
async def pool():
    try:
        url = BotSettings().database_url
    except ValidationError:
        url = None
    if url is None:
        pytest.skip("DATABASE_URL не задан")

    # connect_timeout – если база недоступна (например, выключен Tailscale), ошибка через 5 секунд, а не зависание
    async with await psycopg.AsyncConnection.connect(url.get_secret_value(), connect_timeout=5) as conn:
        # force_rollback – в конце все отменяется, даже если тест прошел
        async with conn.transaction(force_rollback=True):
            yield RollbackPool(conn)


async def test_question_creates_new_ticket_with_message(pool):
    # Вопрос создает тикет со статусом new и сообщение клиента, привязанное к этому тикету
    ticket_id, outcome = await db.accept_client_message(pool, UPDATE_ID, 111, "Где мой заказ?")
    assert outcome == "created"

    cur = await pool.conn.execute(
        "SELECT t.status, t.chat_id, m.author, m.text "
        "FROM tickets t JOIN messages m ON m.ticket_id = t.id WHERE t.id = %s",
        (ticket_id,),
    )
    assert await cur.fetchone() == ("new", 111, "client", "Где мой заказ?")


async def test_client_sees_own_ticket_first(pool):
    # В списке клиента только что созданное обращение идет первым со статусом new
    ticket_id, _ = await db.accept_client_message(pool, UPDATE_ID, 111, "Где мой заказ?")

    tickets = await db.client_tickets(pool, 111)

    first_id, status, _created_at = tickets[0]
    assert (first_id, status) == (ticket_id, "new")


async def test_repeated_update_is_skipped(pool):
    # Первый update_id дает номер тикета, повтор того же события помечается как duplicate
    ticket_id, outcome = await db.accept_client_message(pool, UPDATE_ID, 111, "Где мой заказ?")
    duplicate = await db.accept_client_message(pool, UPDATE_ID, 111, "Где мой заказ?")

    assert ticket_id is not None and outcome == "created"
    assert duplicate == (None, "duplicate")


async def test_operator_ticket_returns_delivery_target(pool):
    # По номеру тикета получаем чат клиента, текущий раунд и назначение
    ticket_id, _ = await db.accept_client_message(pool, UPDATE_ID, 111, "Где мой заказ?")

    assert await db.operator_ticket(pool, ticket_id) == db.OperatorTicket(111, 1, "new", None)
    assert await db.operator_ticket(pool, -1) is None


async def test_operator_list_and_details_include_only_own_active_tickets(pool):
    # В личном списке есть только свои открытые тикеты, старые кнопки историю не открывают
    open_id, waiting_id, closed_id, other_id = [
        (await db.accept_client_message(pool, UPDATE_ID + index, index, "Где мой заказ?"))[0]
        for index in range(1, 5)
    ]
    for ticket_id, status, owner in (
        (open_id, "operator_processing", 123), (waiting_id, "waiting_client", 123),
        (closed_id, "closed", 123), (other_id, "operator_processing", 456),
    ):
        await pool.conn.execute(
            "UPDATE tickets SET status = %s, operator_id = %s WHERE id = %s", (status, owner, ticket_id),
        )

    assert await db.operator_tickets(pool, 123) == [(waiting_id, "waiting_client"), (open_id, "operator_processing")]
    details, messages = await db.ticket_details(pool, open_id, operator_id=123)
    assert details["id"] == open_id and messages[0]["text"] == "Где мой заказ?"
    assert await db.ticket_details(pool, other_id, operator_id=123) is None
    assert await db.ticket_details(pool, closed_id, operator_id=123) is None


async def test_operator_claim_and_confirmation_update_ticket(pool, caplog):
    # Назначение остается за первым оператором, а подтверждение меняет статус и историю
    question = "Где мой заказ?"
    reply = "Заказ '123' в пути."
    ticket_id, _ = await db.accept_client_message(pool, UPDATE_ID, 111, question)
    await pool.conn.execute("UPDATE tickets SET status = 'waiting_operator' WHERE id = %s", (ticket_id,))

    claimed = db.OperatorTicket(111, 1, "operator_processing", 123)
    with caplog.at_level("INFO", logger="support_bot.db"):
        assert await db.claim_operator_ticket(pool, ticket_id, 123) == claimed
        assert await db.claim_operator_ticket(pool, ticket_id, 456) == claimed
        assert await db.claim_operator_ticket(pool, ticket_id, 123) == claimed
    assert caplog.messages.count(f"Тикет {ticket_id} назначен оператору 123") == 1

    assert not await db.confirm_operator_reply(pool, ticket_id, 1, 456, reply)
    assert not await db.confirm_operator_reply(pool, ticket_id, 2, 123, reply)
    assert await db.confirm_operator_reply(pool, ticket_id, 1, 123, reply)
    assert not await db.confirm_operator_reply(pool, ticket_id, 1, 123, reply)
    assert await db.operator_ticket(pool, ticket_id) == db.OperatorTicket(111, 1, "waiting_client", 123)

    cur = await pool.conn.execute(
        "SELECT author, text FROM messages WHERE ticket_id = %s ORDER BY id",
        (ticket_id,),
    )
    assert await cur.fetchall() == [("client", question), ("operator", reply)]


async def test_assigned_operator_can_close_after_reply_once(pool):
    # Назначенный оператор закрывает тикет после ответа только один раз
    ticket_id, _ = await db.accept_client_message(pool, UPDATE_ID, 111, "Где мой заказ?")
    await pool.conn.execute("UPDATE tickets SET status = 'waiting_operator' WHERE id = %s", (ticket_id,))
    await db.claim_operator_ticket(pool, ticket_id, 123)
    assert await db.confirm_operator_reply(pool, ticket_id, 1, 123, "Заказ в пути.")

    assert await db.close_operator_ticket(pool, ticket_id, 456) is None
    assert await db.close_operator_ticket(pool, ticket_id, 123) == 111
    assert await db.close_operator_ticket(pool, ticket_id, 123) is None

    cur = await pool.conn.execute(
        "SELECT status, closed_by, closed_at IS NOT NULL, close_after IS NULL FROM tickets WHERE id = %s",
        (ticket_id,),
    )
    assert await cur.fetchone() == ("closed", 123, True, True)


async def test_ticket_details_returns_recent_messages(pool):
    # Получаем данные тикета и пять последних сообщений по порядку, каждое до 300 символов
    ticket_id, _ = await db.accept_client_message(pool, UPDATE_ID, 111, "Первый вопрос")
    for number in range(6):
        await pool.conn.execute(
            "INSERT INTO messages (ticket_id, author, text) VALUES (%s, 'operator', %s)",
            (ticket_id, f"Ответ {number} " + "x" * 400),
        )

    ticket, messages = await db.ticket_details(pool, ticket_id)

    assert ticket["id"] == ticket_id
    assert ticket["status"] == "new"
    assert ticket["category"] is None
    assert len(messages) == 5
    assert messages[0]["text"].startswith("Ответ 1")
    assert messages[-1]["text"].startswith("Ответ 5")
    assert all(len(message["text"]) <= 300 for message in messages)
    # Для неизвестного номера история и данные тикета отсутствуют
    assert await db.ticket_details(pool, -1) is None
