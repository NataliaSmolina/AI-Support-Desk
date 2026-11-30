BEGIN;

ALTER TABLE public.messages ADD COLUMN IF NOT EXISTS telegram_message_id BIGINT;

CREATE INDEX IF NOT EXISTS idx_tickets_chat_active
    ON public.tickets (chat_id, id DESC)
    WHERE status IN ('new', 'processing', 'ready', 'waiting_operator', 'operator_processing', 'waiting_client');

CREATE OR REPLACE FUNCTION public.confirm_operator_reply(
    p_ticket_id BIGINT, p_reply_round INTEGER, p_operator_id BIGINT, p_text TEXT
) RETURNS BOOLEAN LANGUAGE plpgsql AS $$
DECLARE
    v_sent_at TIMESTAMPTZ := clock_timestamp();
BEGIN
    IF p_text IS NULL OR btrim(p_text) = '' THEN
        RETURN FALSE;
    END IF;

    UPDATE public.tickets
    SET status = 'waiting_client', close_after = v_sent_at + interval '24 hours'
    WHERE id = p_ticket_id AND reply_round = p_reply_round
        AND status = 'operator_processing' AND operator_id = p_operator_id;
    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    INSERT INTO public.messages (ticket_id, author, text, created_at)
    VALUES (p_ticket_id, 'operator', p_text, v_sent_at);
    RETURN TRUE;
END;
$$;

-- Бот вызывает для каждого нового сообщения клиента и получает номер тикета и результат.
CREATE OR REPLACE FUNCTION public.accept_client_message(
    p_update_id BIGINT, p_chat_id BIGINT, p_text TEXT, p_telegram_message_id BIGINT DEFAULT NULL
) RETURNS TABLE(ticket_id BIGINT, outcome TEXT) LANGUAGE plpgsql AS $$
DECLARE
    v_ticket public.tickets%ROWTYPE;
    v_outcome TEXT;
BEGIN
    IF p_update_id IS NULL OR p_chat_id IS NULL OR p_text IS NULL OR btrim(p_text) = '' THEN
        RETURN QUERY SELECT NULL::BIGINT, 'unavailable'::TEXT;
        RETURN;
    END IF;

    -- Два сообщения одного клиента не должны одновременно открывать два тикета.
    PERFORM pg_advisory_xact_lock(hashtext('supportdesk.client_ticket'), hashtext(p_chat_id::TEXT));
    IF EXISTS (SELECT 1 FROM public.tg_updates WHERE update_id = p_update_id) THEN
        RETURN QUERY SELECT NULL::BIGINT, 'duplicate'::TEXT;
        RETURN;
    END IF;

    SELECT t.* INTO v_ticket FROM public.tickets t
    WHERE t.chat_id = p_chat_id
        AND t.status IN ('new', 'processing', 'ready', 'waiting_operator', 'operator_processing', 'waiting_client')
        AND (t.status <> 'waiting_client' OR t.close_after > clock_timestamp())
    ORDER BY t.id DESC LIMIT 1 FOR UPDATE;

    IF v_ticket.status = 'waiting_client' THEN
        v_outcome := public.add_ticket_followup(v_ticket.id, p_update_id, p_chat_id, p_text);
        IF v_outcome = 'accepted' THEN
            UPDATE public.messages m SET telegram_message_id = p_telegram_message_id
            WHERE m.id = (SELECT last.id FROM public.messages last
                WHERE last.ticket_id = v_ticket.id AND last.author = 'client' ORDER BY last.id DESC LIMIT 1);
            RETURN QUERY SELECT v_ticket.id, 'continued'::TEXT;
            RETURN;
        ELSIF v_outcome = 'duplicate' THEN
            RETURN QUERY SELECT NULL::BIGINT, 'duplicate'::TEXT;
            RETURN;
        END IF;

        -- Если срок вышел, пока тикет был заблокирован, открываем новый.
        v_ticket.id := NULL;
    END IF;

    INSERT INTO public.tg_updates (update_id) VALUES (p_update_id) ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN
        RETURN QUERY SELECT NULL::BIGINT, 'duplicate'::TEXT;
        RETURN;
    END IF;

    IF v_ticket.id IS NULL THEN
        INSERT INTO public.tickets (chat_id) VALUES (p_chat_id) RETURNING id INTO v_ticket.id;
        v_outcome := 'created';
    ELSIF v_ticket.status = 'new' THEN
        v_outcome := 'continued';
    ELSE
        RETURN QUERY SELECT v_ticket.id, 'busy'::TEXT;
        RETURN;
    END IF;

    INSERT INTO public.messages (ticket_id, author, text, telegram_message_id)
    VALUES (v_ticket.id, 'client', p_text, p_telegram_message_id);
    RETURN QUERY SELECT v_ticket.id, v_outcome;
END;
$$;

COMMIT;
