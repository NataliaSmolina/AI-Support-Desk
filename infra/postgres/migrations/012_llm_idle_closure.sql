BEGIN;

ALTER TABLE public.bot_outbox DROP CONSTRAINT bot_outbox_message_or_round;
ALTER TABLE public.bot_outbox ADD CONSTRAINT bot_outbox_message_or_round CHECK (
    (action = 'notify_operator_followup' AND reply_round IS NULL AND client_message_id IS NOT NULL)
    OR (reply_round IS NOT NULL AND action <> 'notify_operator_followup'
        AND (client_message_id IS NULL OR action IN ('send_client_reply', 'notify_operator')))
);

-- Привязываем уже готовые автоответы к вопросу до включения приёма уточнений.
UPDATE public.bot_outbox o SET client_message_id = (
    SELECT m.id FROM public.messages m WHERE m.ticket_id = o.ticket_id AND m.author = 'client'
    ORDER BY m.id DESC LIMIT 1
)
FROM public.tickets t
WHERE t.id = o.ticket_id AND t.status = 'ready' AND o.reply_round = t.reply_round
    AND o.action = 'send_client_reply' AND o.client_message_id IS NULL;

CREATE INDEX IF NOT EXISTS idx_tickets_llm_close_after ON public.tickets (close_after, id)
    WHERE status = 'waiting_client' AND decision = 'auto' AND operator_id IS NULL;

CREATE INDEX IF NOT EXISTS idx_tickets_chat_llm ON public.tickets (chat_id, id DESC)
    WHERE status IN ('new', 'processing', 'ready') OR (status = 'waiting_client' AND decision = 'auto');

CREATE OR REPLACE FUNCTION public.confirm_auto_reply(
    p_outbox_id BIGINT, p_chat_id BIGINT, p_message_id BIGINT
) RETURNS BOOLEAN LANGUAGE plpgsql AS $$
DECLARE
    v_ticket public.tickets%ROWTYPE;
    v_sent_at TIMESTAMPTZ;
    v_question_id BIGINT;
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
        AND action = 'send_client_reply' AND status IN ('sending', 'unknown')
    RETURNING client_message_id INTO v_question_id;
    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    INSERT INTO public.messages (ticket_id, author, text, created_at)
    VALUES (v_ticket.id, 'bot', v_ticket.answer, v_sent_at);

    IF EXISTS (SELECT 1 FROM public.messages m WHERE m.ticket_id = v_ticket.id
               AND m.author = 'client' AND m.id > v_question_id) THEN
        UPDATE public.tickets SET status = 'new', close_after = NULL,
            attempts = 0, next_attempt_at = v_sent_at, reply_round = reply_round + 1
        WHERE id = v_ticket.id;
    ELSE
        UPDATE public.tickets SET status = 'waiting_client', close_after = v_sent_at + interval '1 hour'
        WHERE id = v_ticket.id;
    END IF;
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
    v_operator BOOLEAN;
BEGIN
    IF p_update_id IS NULL OR p_chat_id IS NULL OR p_text IS NULL OR btrim(p_text) = '' THEN
        RETURN QUERY SELECT NULL::BIGINT, 'unavailable'::TEXT;
        RETURN;
    END IF;

    PERFORM pg_advisory_xact_lock(hashtext('supportdesk.client_ticket'), hashtext(p_chat_id::TEXT));
    INSERT INTO public.tg_updates (update_id) VALUES (p_update_id) ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN
        RETURN QUERY SELECT NULL::BIGINT, 'duplicate'::TEXT;
        RETURN;
    END IF;

    SELECT t.* INTO v_ticket FROM public.tickets t
    WHERE t.chat_id = p_chat_id AND (
        t.status IN ('new', 'processing', 'ready', 'waiting_operator') OR
        (t.status IN ('operator_processing', 'waiting_client') AND t.operator_id IS NOT NULL) OR
        (t.status = 'waiting_client' AND t.decision = 'auto' AND t.close_after > clock_timestamp())
    )
    ORDER BY (t.operator_id IS NOT NULL) DESC, (t.status = 'waiting_operator') DESC, t.id DESC
    LIMIT 1 FOR UPDATE;

    v_operator := v_ticket.operator_id IS NOT NULL OR v_ticket.status = 'waiting_operator';
    IF v_ticket.id IS NULL OR (v_ticket.status = 'waiting_client' AND NOT v_operator
                               AND v_ticket.close_after <= clock_timestamp()) THEN
        INSERT INTO public.tickets (chat_id) VALUES (p_chat_id) RETURNING id INTO v_ticket.id;
        v_outcome := 'created';
    ELSE
        v_outcome := 'continued';
        IF v_ticket.status = 'waiting_client' THEN
            UPDATE public.tickets SET
                status = CASE WHEN v_operator THEN 'operator_processing' ELSE 'new' END,
                close_after = NULL, reply_round = reply_round + 1,
                attempts = CASE WHEN v_operator THEN attempts ELSE 0 END,
                next_attempt_at = clock_timestamp()
            WHERE id = v_ticket.id;
        END IF;
    END IF;

    INSERT INTO public.messages (ticket_id, author, text, telegram_message_id)
    VALUES (v_ticket.id, 'client', p_text, p_telegram_message_id) RETURNING id INTO v_message_id;
    IF v_outcome = 'continued' AND v_operator THEN
        INSERT INTO public.bot_outbox (ticket_id, reply_round, action, client_message_id)
        VALUES (v_ticket.id, NULL, 'notify_operator_followup', v_message_id);
    END IF;

    RETURN QUERY SELECT v_ticket.id, v_outcome;
END;
$$;

COMMIT;
