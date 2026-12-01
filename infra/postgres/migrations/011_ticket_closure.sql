BEGIN;

-- Уточнение оператора привязано к сообщению, а не к раунду ответа.
ALTER TABLE public.bot_outbox
    ALTER COLUMN reply_round DROP NOT NULL,
    ADD COLUMN IF NOT EXISTS client_message_id BIGINT REFERENCES public.messages(id) ON DELETE CASCADE,
    DROP CONSTRAINT IF EXISTS bot_outbox_message_or_round,
    ADD CONSTRAINT bot_outbox_message_or_round CHECK (
        (action = 'notify_operator_followup' AND reply_round IS NULL AND client_message_id IS NOT NULL)
        OR (action <> 'notify_operator_followup' AND reply_round IS NOT NULL AND client_message_id IS NULL)
    );

CREATE UNIQUE INDEX IF NOT EXISTS idx_bot_outbox_operator_message
    ON public.bot_outbox (client_message_id) WHERE action = 'notify_operator_followup';

DROP INDEX IF EXISTS public.idx_tickets_chat_active;
DROP INDEX IF EXISTS public.idx_tickets_close_after;
CREATE INDEX IF NOT EXISTS idx_tickets_chat_operator
    ON public.tickets (chat_id, id DESC)
    WHERE status IN ('waiting_operator', 'operator_processing', 'waiting_client');

-- Уже отправленные автоответы закрываем, у операторских тикетов убираем срок.
UPDATE public.tickets t
SET status = 'closed', close_after = NULL,
    closed_at = COALESCE((SELECT max(m.created_at) FROM public.messages m
                          WHERE m.ticket_id = t.id AND m.author = 'bot'), clock_timestamp())
WHERE t.status = 'waiting_client' AND t.decision = 'auto' AND t.operator_id IS NULL;

UPDATE public.tickets SET close_after = NULL WHERE close_after IS NOT NULL;

CREATE OR REPLACE FUNCTION public.confirm_auto_reply(
    p_outbox_id BIGINT, p_chat_id BIGINT, p_message_id BIGINT
) RETURNS BOOLEAN LANGUAGE plpgsql AS $$
DECLARE
    v_ticket public.tickets%ROWTYPE;
    v_sent_at TIMESTAMPTZ;
BEGIN
    SELECT t.* INTO v_ticket
    FROM public.tickets t JOIN public.bot_outbox o ON o.ticket_id = t.id
    WHERE o.id = p_outbox_id FOR UPDATE OF t;
    IF NOT FOUND OR v_ticket.status <> 'ready' OR v_ticket.decision IS DISTINCT FROM 'auto'
        OR v_ticket.chat_id IS DISTINCT FROM p_chat_id OR p_message_id IS NULL THEN
        RETURN FALSE;
    END IF;

    v_sent_at := clock_timestamp();
    UPDATE public.bot_outbox
    SET status = 'sent', sent_at = v_sent_at, locked_at = NULL, last_error = NULL,
        telegram_chat_id = p_chat_id, telegram_message_id = p_message_id
    WHERE id = p_outbox_id AND reply_round = v_ticket.reply_round
        AND action = 'send_client_reply' AND status IN ('sending', 'unknown');
    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    INSERT INTO public.messages (ticket_id, author, text, created_at)
    VALUES (v_ticket.id, 'bot', v_ticket.answer, v_sent_at);
    UPDATE public.tickets SET status = 'closed', closed_at = v_sent_at, close_after = NULL
    WHERE id = v_ticket.id;
    RETURN TRUE;
END;
$$;

CREATE OR REPLACE FUNCTION public.confirm_operator_reply(
    p_ticket_id BIGINT, p_reply_round INTEGER, p_operator_id BIGINT, p_text TEXT
) RETURNS BOOLEAN LANGUAGE plpgsql AS $$
BEGIN
    IF p_text IS NULL OR btrim(p_text) = '' THEN
        RETURN FALSE;
    END IF;

    UPDATE public.tickets SET status = 'waiting_client', close_after = NULL
    WHERE id = p_ticket_id AND reply_round = p_reply_round
        AND status = 'operator_processing' AND operator_id = p_operator_id;
    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    INSERT INTO public.messages (ticket_id, author, text)
    VALUES (p_ticket_id, 'operator', p_text);
    RETURN TRUE;
END;
$$;

CREATE OR REPLACE FUNCTION public.accept_client_message(
    p_update_id BIGINT, p_chat_id BIGINT, p_text TEXT, p_telegram_message_id BIGINT DEFAULT NULL
) RETURNS TABLE(ticket_id BIGINT, outcome TEXT) LANGUAGE plpgsql AS $$
DECLARE
    v_ticket public.tickets%ROWTYPE;
    v_message_id BIGINT;
    v_outcome TEXT;
BEGIN
    IF p_update_id IS NULL OR p_chat_id IS NULL OR p_text IS NULL OR btrim(p_text) = '' THEN
        RETURN QUERY SELECT NULL::BIGINT, 'unavailable'::TEXT;
        RETURN;
    END IF;

    INSERT INTO public.tg_updates (update_id) VALUES (p_update_id) ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN
        RETURN QUERY SELECT NULL::BIGINT, 'duplicate'::TEXT;
        RETURN;
    END IF;

    SELECT t.* INTO v_ticket FROM public.tickets t
    WHERE t.chat_id = p_chat_id AND (
        t.status = 'waiting_operator' OR
        (t.status IN ('operator_processing', 'waiting_client') AND t.operator_id IS NOT NULL)
    )
    ORDER BY (t.operator_id IS NOT NULL) DESC, t.id DESC LIMIT 1 FOR UPDATE;

    IF v_ticket.id IS NULL THEN
        INSERT INTO public.tickets (chat_id) VALUES (p_chat_id) RETURNING id INTO v_ticket.id;
        v_outcome := 'created';
    ELSE
        v_outcome := 'continued';
        IF v_ticket.status = 'waiting_client' THEN
            UPDATE public.tickets SET status = 'operator_processing', reply_round = reply_round + 1
            WHERE id = v_ticket.id;
        END IF;
    END IF;

    INSERT INTO public.messages (ticket_id, author, text, telegram_message_id)
    VALUES (v_ticket.id, 'client', p_text, p_telegram_message_id) RETURNING id INTO v_message_id;
    IF v_outcome = 'continued' THEN
        INSERT INTO public.bot_outbox (ticket_id, reply_round, action, client_message_id)
        VALUES (v_ticket.id, NULL, 'notify_operator_followup', v_message_id);
    END IF;

    RETURN QUERY SELECT v_ticket.id, v_outcome;
END;
$$;

CREATE OR REPLACE FUNCTION public.close_operator_ticket(p_ticket_id BIGINT, p_operator_id BIGINT)
RETURNS BOOLEAN LANGUAGE plpgsql AS $$
BEGIN
    UPDATE public.tickets
    SET status = 'closed', closed_at = clock_timestamp(), closed_by = p_operator_id, close_after = NULL
    WHERE id = p_ticket_id AND operator_id = p_operator_id
        AND status IN ('operator_processing', 'waiting_client');
    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    UPDATE public.bot_outbox SET status = 'failed', last_error = 'тикет закрыт оператором'
    WHERE ticket_id = p_ticket_id AND status = 'pending'
        AND action IN ('notify_operator', 'notify_operator_followup');
    RETURN TRUE;
END;
$$;

COMMIT;
