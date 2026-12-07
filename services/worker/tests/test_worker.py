import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import psycopg
import pytest
from types import SimpleNamespace
from ai_clients.llm import (
    Category, Classification, ClassificationError, Priority, Sentiment,
)
from support_worker.config import Settings
from support_worker.main import backoff_s, handle_ticket
from support_worker.tickets import claim_ticket, close_idle_llm_tickets, finish_processing, recover_stuck

TEST_DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DSN, reason="TEST_DATABASE_URL не задан"),
]

MIGRATIONS = Path(__file__).resolve().parents[3] / "infra" / "postgres" / "migrations"
SETTINGS = Settings(dsn=TEST_DSN or "", max_attempts=3, lock_timeout_s=30,
                    heartbeat_s=1, backoff_base_s=5)
OK = Classification(category=Category.DELIVERY, priority=Priority.NORMAL,
                    sentiment=Sentiment.CALM, wants_human=False)

class FakeRag:
    def __init__(self, source_file="kb/faq/delivery.md"):
        self.source_file = source_file
        self.question = None

    async def answer_question(self, question: str):
        self.question = question
        return SimpleNamespace(
            answer="Ваш заказ уже отправлен.",
            source_ids=["delivery_policy.pdf"],
            needs_escalation=False,
            retrieved_chunks=[SimpleNamespace(source_file=self.source_file)],
        )

class FakeClassifier:
    def __init__(self, result=OK, error=None, hook=None):
        self.result, self.error, self.hook = result, error, hook

    async def classify(self, question: str):
        if self.hook:
            await self.hook()
        if self.error:
            raise self.error
        return self.result


@pytest.fixture(scope="session")
def migrated_db():
    with psycopg.connect(TEST_DSN, autocommit=True) as ac:
        assert ac.info.dbname.endswith("_test"), "тесты очищают таблицы: нужна БД *_test"
        for f in sorted(MIGRATIONS.glob("*.sql")):
            ac.execute(f.read_text(encoding="utf-8"))


@pytest.fixture
def conn(migrated_db):
    with psycopg.connect(TEST_DSN) as c:
        c.execute("TRUNCATE public.tickets, public.tg_updates RESTART IDENTITY CASCADE")
        c.commit()
        yield c


def add_ticket(conn, text="Где мой заказ?", **cols):
    names = ["chat_id", *cols]
    values = [1, *cols.values()]
    marks = ", ".join(["%s"] * len(values))
    tid = conn.execute(
        f"INSERT INTO public.tickets ({', '.join(names)}) VALUES ({marks}) RETURNING id", values
    ).fetchone()[0]
    if text is not None:
        conn.execute(
            "INSERT INTO public.messages (ticket_id, author, text) VALUES (%s, 'client', %s)",
            (tid, text),
        )
    conn.commit()
    return tid


def state(conn, tid=None):
    conn.commit()
    where, args = ("WHERE id = %s", (tid,)) if tid else ("", ())
    return conn.execute(
        "SELECT status, attempts, last_error, locked_by, category, decision, "
        "decision_reason, answer, source_ids "
        f"FROM public.tickets {where} ORDER BY id", args
    ).fetchone()


async def run_once(conn, classifier, rag=None):
    ticket = claim_ticket(conn, "w1")
    return await handle_ticket(
        conn, ticket, "w1", SETTINGS, classifier, rag if rag is not None else FakeRag()
    )


def outbox(conn):
    return conn.execute(
        "SELECT ticket_id, action, status FROM public.bot_outbox ORDER BY id"
    ).fetchall()


def test_backoff_grows_and_is_capped():
    assert [backoff_s(n, SETTINGS) for n in (1, 2, 3)] == [5, 10, 20]
    assert backoff_s(20, SETTINGS) == SETTINGS.backoff_cap_s


def test_claim_returns_oldest_ticket_with_message_once(conn):
    add_ticket(conn, "первый")
    add_ticket(conn, "второй")
    first, second = claim_ticket(conn, "w1"), claim_ticket(conn, "w1")
    assert (first["message"], second["message"]) == ("первый", "второй")
    assert first["attempts"] == 1
    assert claim_ticket(conn, "w1") is None


def test_claim_skips_ticket_without_client_message_and_backoff(conn):
    add_ticket(conn, text=None)
    add_ticket(conn, next_attempt_at="2999-01-01")
    assert claim_ticket(conn, "w1") is None


async def test_success_saves_classification(conn):
    tid = add_ticket(conn)

    assert await run_once(conn, FakeClassifier()) == "done"

    (
        status,
        attempts,
        err,
        locked_by,
        category,
        decision,
        decision_reason,
        answer,
        source_ids,
    ) = state(conn)

    assert status == "ready"
    assert locked_by is None
    assert category == "delivery"
    assert decision == "auto"
    assert decision_reason is not None
    assert answer == "Ваш заказ уже отправлен."
    assert source_ids == ["delivery_policy.pdf"]
    assert err is None
    assert outbox(conn) == [(tid, "send_client_reply", "pending")]


async def test_transient_error_returns_ticket_to_queue_with_backoff(conn):
    add_ticket(conn)
    assert await run_once(conn, FakeClassifier(error=ClassificationError("таймаут"))) == "retry"
    status, attempts, err, locked_by, *_ = state(conn)
    assert (status, attempts, locked_by) == ("new", 1, None)
    assert "ClassificationError" in err
    assert claim_ticket(conn, "w2") is None  # задержка перед повтором ещё не прошла
    assert outbox(conn) == []


async def test_request_for_human_is_saved_without_rag(conn):
    class UnavailableRag:
        async def answer_question(self, question: str):
            pytest.fail("RAG must not run when the client asks for an operator")

    tid = add_ticket(conn)
    classifier = FakeClassifier(result=OK.model_copy(update={"wants_human": True}))
    assert await run_once(conn, classifier, UnavailableRag()) == "done"
    status, attempts, error, _, _, decision, _, answer, sources = state(conn)
    assert (status, attempts, error, decision, answer, sources) == (
        "waiting_operator", 1, None, "escalate", None, [],
    )
    assert outbox(conn) == [(tid, "notify_operator", "pending")]


async def test_ticket_fails_after_last_attempt(conn):
    tid = add_ticket(conn, attempts=2)
    assert await run_once(conn, FakeClassifier(error=RuntimeError("снова"))) == "failed"

    result = state(conn)
    assert result[0] == "waiting_operator"
    assert result[5] == "escalate"
    assert outbox(conn) == [(tid, "notify_operator", "pending")]


async def test_permanent_error_fails_immediately(conn):
    add_ticket(conn)
    assert await run_once(conn, FakeClassifier(error=ValueError("пустой вопрос"))) == "failed"
    assert state(conn)[1] == 1


async def test_result_discarded_if_ticket_was_taken_over(conn):
    add_ticket(conn)

    async def steal():
        with psycopg.connect(TEST_DSN) as other:
            other.execute("UPDATE public.tickets SET locked_by = 'w2'")

    assert await run_once(conn, FakeClassifier(hook=steal)) == "lost"

    result = state(conn)
    assert result[0] == "processing"
    assert result[3] == "w2"
    assert result[4] is None
    assert outbox(conn) == []


async def test_heartbeat_refreshes_lock_during_long_processing(conn):
    add_ticket(conn)
    seen = []

    async def slow():
        with psycopg.connect(TEST_DSN) as o:
            o.execute("UPDATE public.tickets SET locked_at = NOW() - interval '1 hour'")
        await asyncio.sleep(1.6)
        with psycopg.connect(TEST_DSN) as o:
            seen.append(o.execute(
                "SELECT NOW() - locked_at < interval '10 seconds' FROM public.tickets"
            ).fetchone()[0])

    assert await run_once(conn, FakeClassifier(hook=slow)) == "done"
    assert seen == [True]


def test_recover_requeues_stale_and_fails_exhausted(conn):
    retry = add_ticket(conn, status="processing", attempts=1, locked_by="dead")
    exhausted = add_ticket(conn, status="processing", attempts=3, locked_by="dead")
    alive = add_ticket(conn, status="processing", attempts=1, locked_by="live")
    conn.execute(
        "UPDATE public.tickets SET locked_at = NOW() - interval '10 minutes' WHERE id IN (%s, %s)",
        (retry, exhausted),
    )
    conn.execute("UPDATE public.tickets SET locked_at = NOW() WHERE id = %s", (alive,))
    conn.commit()

    assert recover_stuck(conn, max_attempts=3, lock_timeout_s=300) == ([retry], [exhausted])
    assert state(conn, retry)[0] == "new"
    assert state(conn, exhausted)[0] == "waiting_operator" and state(conn, exhausted)[5] == "escalate"
    assert state(conn, alive)[0] == "processing"
    assert outbox(conn) == [(exhausted, "notify_operator", "pending")]


async def test_reprocessing_does_not_enqueue_duplicate_card(conn):
    tid = add_ticket(conn)
    assert await run_once(conn, FakeClassifier()) == "done"
    conn.execute("UPDATE public.bot_outbox SET status = 'sent' WHERE ticket_id = %s", (tid,))
    conn.execute("UPDATE public.tickets SET status = 'new' WHERE id = %s", (tid,))
    conn.commit()

    assert await run_once(conn, FakeClassifier()) == "done"
    assert outbox(conn) == [(tid, "send_client_reply", "sent")]


def test_outbox_error_rolls_back_ticket_result(conn):
    tid = add_ticket(conn)
    claim_ticket(conn, "w1")
    # Имитируем ошибку записи в очередь и проверяем, что результат тикета тоже откатился.
    conn.execute("ALTER TABLE public.bot_outbox ADD CHECK (action <> 'send_client_reply')")
    with pytest.raises(psycopg.errors.CheckViolation):
        finish_processing(
            conn, tid, "w1", category="delivery", priority="normal", sentiment="calm",
            wants_human=False, decision="auto", decision_reason="есть источники",
            answer="Ответ", source_ids=["delivery_policy.pdf"],
        )
    conn.rollback()

    assert state(conn, tid)[0] == "processing"
    assert state(conn, tid)[5] is None
    assert outbox(conn) == []


async def test_internal_context_goes_to_operator(conn):
    tid = add_ticket(conn)
    assert await run_once(conn, FakeClassifier(), FakeRag("kb/policies/internal/templates.md")) == "done"
    assert state(conn, tid)[0] == "waiting_operator"
    assert state(conn, tid)[7] is None
    assert outbox(conn) == [(tid, "notify_operator", "pending")]


def confirm_auto(conn, tid):
    outbox_id = conn.execute(
        "UPDATE public.bot_outbox SET status = 'sending' "
        "WHERE ticket_id = %s AND status = 'pending' RETURNING id", (tid,),
    ).fetchone()[0]
    assert conn.execute("SELECT public.confirm_auto_reply(%s, 1, 100)", (outbox_id,)).fetchone()[0]
    assert not conn.execute("SELECT public.confirm_auto_reply(%s, 1, 100)", (outbox_id,)).fetchone()[0]


def accept_message(conn, update_id, text):
    result = conn.execute(
        "SELECT * FROM public.accept_client_message(%s, 1, %s, %s)", (update_id, text, update_id + 100),
    ).fetchone()
    conn.commit()
    return result


async def test_llm_conversation_closes_after_last_delivered_answer(conn):
    tid, outcome = accept_message(conn, 1, "Как вернуть заказ?")
    assert outcome == "created"
    for update_id in range(1, 3):
        rag = FakeRag()
        assert await run_once(conn, FakeClassifier(), rag) == "done"
        assert state(conn, tid)[0] == "ready"
        assert close_idle_llm_tickets(conn) == []
        confirm_auto(conn, tid)
        assert conn.execute(
            "SELECT t.status, t.close_after - o.sent_at = interval '1 hour' FROM public.tickets t "
            "JOIN public.bot_outbox o ON o.ticket_id=t.id AND o.reply_round=t.reply_round WHERE t.id=%s", (tid,),
        ).fetchone() == ("waiting_client", True)
        if update_id == 1:
            assert accept_message(conn, 2, "А если вскрыл упаковку?") == (tid, "continued")
        else:
            assert "Как вернуть заказ?" in rag.question
            assert rag.question.endswith("А если вскрыл упаковку?")

    assert close_idle_llm_tickets(conn) == []
    conn.execute("UPDATE public.tickets SET close_after = NOW() - interval '1 second' WHERE id = %s", (tid,))
    assert accept_message(conn, 3, "Новый вопрос") == (tid + 1, "created")
    assert close_idle_llm_tickets(conn) == [tid]
    assert close_idle_llm_tickets(conn) == []
    assert state(conn, tid)[0] == "closed"
    assert outbox(conn) == [(tid, "send_client_reply", "sent")] * 2 + [(tid, "notify_client_closed", "pending")]


async def test_followup_received_before_delivery_returns_same_ticket_to_worker(conn):
    tid, _ = accept_message(conn, 1, "Первый вопрос")
    assert await run_once(conn, FakeClassifier()) == "done"
    assert accept_message(conn, 2, "Уточнение до доставки") == (tid, "continued")
    assert conn.execute("SELECT client_message_id FROM public.bot_outbox WHERE ticket_id = %s", (tid,)).fetchone() == (1,)
    confirm_auto(conn, tid)
    ticket = claim_ticket(conn, "w1")
    assert ticket["id"] == tid and ticket["message"] == "Уточнение до доставки"
    assert any(message["author"] == "bot" for message in ticket["history"])


async def test_llm_ticket_passed_to_operator_loses_idle_deadline(conn):
    tid, _ = accept_message(conn, 1, "Как вернуть заказ?")
    assert await run_once(conn, FakeClassifier()) == "done"
    confirm_auto(conn, tid)
    assert accept_message(conn, 2, "Позовите оператора") == (tid, "continued")
    classifier = FakeClassifier(result=OK.model_copy(update={"wants_human": True}))
    assert await run_once(conn, classifier) == "done"
    assert conn.execute("SELECT public.claim_operator_ticket(%s, 7)", (tid,)).fetchone()[0]
    assert conn.execute("SELECT public.confirm_operator_reply(%s, 2, 7, 'Ответ')", (tid,)).fetchone()[0]
    assert conn.execute(
        "SELECT status, close_after FROM public.tickets WHERE id = %s", (tid,),
    ).fetchone() == ("waiting_client", None)
    assert close_idle_llm_tickets(conn) == []
    assert not conn.execute("SELECT public.close_operator_ticket(%s, 8)", (tid,)).fetchone()[0]
    assert conn.execute("SELECT public.close_operator_ticket(%s, 7)", (tid,)).fetchone()[0]
    assert accept_message(conn, 3, "Новый вопрос") == (tid + 1, "created")


async def test_operator_ticket_collects_messages_before_and_after_assignment(conn):
    tid, outcome = accept_message(conn, 5, "Позовите оператора")
    assert outcome == "created"
    assert accept_message(conn, 5, "Позовите оператора") == (None, "duplicate")
    classifier = FakeClassifier(result=OK.model_copy(update={"wants_human": True}))
    assert await run_once(conn, classifier) == "done"
    assert state(conn, tid)[0] == "waiting_operator"
    assert accept_message(conn, 6, "До назначения") == (tid, "continued")
    assert conn.execute("SELECT public.claim_operator_ticket(%s, 7)", (tid,)).fetchone()[0]
    assert accept_message(conn, 7, "Пока оператор пишет") == (tid, "continued")
    assert conn.execute("SELECT public.confirm_operator_reply(%s, 1, 7, 'Ответ')", (tid,)).fetchone()[0]
    assert accept_message(conn, 8, "После ответа") == (tid, "continued")
    assert claim_ticket(conn, "w1") is None
    assert conn.execute(
        "SELECT status, operator_id, reply_round, close_after FROM public.tickets WHERE id = %s", (tid,),
    ).fetchone() == ("operator_processing", 7, 2, None)
    assert conn.execute(
        "SELECT m.text, m.telegram_message_id FROM public.bot_outbox o "
        "JOIN public.messages m ON m.id = o.client_message_id "
        "WHERE o.ticket_id = %s AND o.action = 'notify_operator_followup' ORDER BY o.id", (tid,),
    ).fetchall() == [("До назначения", 106), ("Пока оператор пишет", 107), ("После ответа", 108)]
    assert conn.execute("SELECT count(*) FROM public.tickets").fetchone()[0] == 1


def test_parallel_client_messages_share_llm_ticket(conn):
    ready = Barrier(2, timeout=20)

    def accept(update_id):
        with psycopg.connect(TEST_DSN, connect_timeout=10) as other:
            ready.wait()
            return accept_message(other, update_id, "Вопрос клиента")

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(accept, [1, 2]))
    assert sorted(replies) == [(1, "continued"), (1, "created")]
    assert conn.execute("SELECT count(*) FROM public.messages").fetchone()[0] == 2


def test_operator_ticket_waits_for_manual_close(conn):
    tid = add_ticket(conn, status="waiting_operator", decision="escalate")
    assert conn.execute("SELECT public.claim_operator_ticket(%s, 7)", (tid,)).fetchone()[0]
    assert not conn.execute("SELECT public.claim_operator_ticket(%s, 8)", (tid,)).fetchone()[0]
    assert not conn.execute("SELECT public.confirm_operator_reply(%s, 1, 8, 'Ответ')", (tid,)).fetchone()[0]
    assert conn.execute("SELECT public.confirm_operator_reply(%s, 1, 7, 'Ответ')", (tid,)).fetchone()[0]
    assert conn.execute(
        "SELECT status, closed_at, close_after FROM public.tickets WHERE id = %s", (tid,),
    ).fetchone() == ("waiting_client", None, None)
    assert close_idle_llm_tickets(conn) == []
    assert not conn.execute("SELECT public.close_operator_ticket(%s, 8)", (tid,)).fetchone()[0]
    assert accept_message(conn, 12, "Уточнение") == (tid, "continued")
    assert conn.execute("SELECT public.close_operator_ticket(%s, 7)", (tid,)).fetchone()[0]
    assert outbox(conn) == [(tid, "notify_operator_followup", "failed")]
    assert accept_message(conn, 13, "Следующий вопрос") == (tid + 1, "created")


def test_operator_limit_and_manual_close(conn):
    first, second, third, fourth = [
        add_ticket(conn, status="waiting_operator", decision="escalate") for _ in range(4)
    ]
    assert conn.execute("SELECT public.claim_operator_ticket(%s, 7)", (first,)).fetchone()[0]
    assert conn.execute(
        "SELECT public.confirm_operator_reply(%s, 1, 7, 'Ответ')", (first,),
    ).fetchone()[0]
    assert conn.execute("SELECT public.claim_operator_ticket(%s, 7)", (second,)).fetchone()[0]
    assert not conn.execute("SELECT public.claim_operator_ticket(%s, 7)", (third,)).fetchone()[0]
    assert conn.execute("SELECT public.claim_operator_ticket(%s, 8)", (fourth,)).fetchone()[0]

    conn.execute("INSERT INTO public.bot_outbox (ticket_id, action) VALUES (%s, 'notify_operator')", (first,))
    assert not conn.execute("SELECT public.close_operator_ticket(%s, 8)", (first,)).fetchone()[0]
    assert conn.execute("SELECT public.close_operator_ticket(%s, 7)", (first,)).fetchone()[0]
    assert not conn.execute("SELECT public.close_operator_ticket(%s, 7)", (first,)).fetchone()[0]
    assert conn.execute(
        "SELECT status, closed_by, closed_at IS NOT NULL, close_after FROM public.tickets WHERE id = %s",
        (first,),
    ).fetchone() == ("closed", 7, True, None)
    assert outbox(conn) == [(first, "notify_operator", "failed")]
    assert conn.execute("SELECT public.claim_operator_ticket(%s, 7)", (third,)).fetchone()[0]
    assert conn.execute("SELECT public.close_operator_ticket(%s, 7)", (second,)).fetchone()[0]


@pytest.mark.parametrize("status", ["operator_processing", "waiting_client"])
def test_operator_can_release_owned_ticket_once(conn, status):
    tid = add_ticket(conn, status=status, operator_id=7, decision="escalate")
    add_ticket(conn, status="operator_processing", operator_id=7, decision="escalate")
    other = add_ticket(conn, status="waiting_operator", decision="escalate")
    conn.execute("UPDATE public.tickets SET chat_id = id + 100 WHERE id <> %s", (tid,))
    conn.execute("INSERT INTO public.bot_outbox (ticket_id, action) VALUES (%s, 'notify_operator')", (tid,))

    assert not conn.execute("SELECT public.claim_operator_ticket(%s, 7)", (other,)).fetchone()[0]
    assert not conn.execute("SELECT public.release_operator_ticket(%s, 8, 1)", (tid,)).fetchone()[0]
    assert conn.execute("SELECT public.release_operator_ticket(%s, 7, 1)", (tid,)).fetchone()[0]
    assert not conn.execute("SELECT public.release_operator_ticket(%s, 7, 1)", (tid,)).fetchone()[0]
    assert conn.execute(
        "SELECT status, operator_id, reply_round, close_after FROM public.tickets WHERE id = %s", (tid,),
    ).fetchone() == ("waiting_operator", None, 2, None)
    assert outbox(conn) == [(tid, "notify_operator", "failed"), (tid, "notify_operator", "pending")]
    assert accept_message(conn, 1, "Новое уточнение") == (tid, "continued")
    assert conn.execute("SELECT public.claim_operator_ticket(%s, 7)", (other,)).fetchone()[0]
    assert conn.execute("SELECT public.claim_operator_ticket(%s, 8)", (tid,)).fetchone()[0]
    assert not conn.execute("SELECT public.confirm_operator_reply(%s, 1, 7, 'Ответ')", (tid,)).fetchone()[0]
    assert conn.execute("SELECT public.confirm_operator_reply(%s, 2, 8, 'Ответ')", (tid,)).fetchone()[0]


def test_parallel_operator_claims_share_last_slot(conn):
    add_ticket(conn, status="operator_processing", decision="escalate", operator_id=7)
    first, second = [add_ticket(conn, status="waiting_operator") for _ in range(2)]
    ready = Barrier(2, timeout=20)

    def claim(tid):
        with psycopg.connect(TEST_DSN, connect_timeout=10) as other:
            ready.wait()
            return other.execute("SELECT public.claim_operator_ticket(%s, 7)", (tid,)).fetchone()[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, [first, second])) == [False, True]
