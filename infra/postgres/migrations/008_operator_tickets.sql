BEGIN;

CREATE INDEX IF NOT EXISTS idx_tickets_operator_active
    ON public.tickets (operator_id)
    WHERE status IN ('operator_processing', 'waiting_client');

CREATE OR REPLACE FUNCTION public.claim_operator_ticket(p_ticket_id BIGINT, p_operator_id BIGINT)
RETURNS BOOLEAN LANGUAGE plpgsql AS $$
BEGIN
    IF p_operator_id IS NULL THEN
        RETURN FALSE;
    END IF;

    -- Два нажатия одного оператора не должны одновременно занять последнее место
    PERFORM pg_advisory_xact_lock(p_operator_id);

    IF (
        SELECT count(*) FROM public.tickets
        WHERE operator_id = p_operator_id
            AND status IN ('operator_processing', 'waiting_client')
    ) >= 2 THEN
        RETURN FALSE;
    END IF;

    UPDATE public.tickets
    SET status = 'operator_processing', operator_id = p_operator_id
    WHERE id = p_ticket_id AND status = 'waiting_operator';
    RETURN FOUND;
END;
$$;

CREATE OR REPLACE FUNCTION public.close_operator_ticket(p_ticket_id BIGINT, p_operator_id BIGINT)
RETURNS BOOLEAN LANGUAGE plpgsql AS $$
BEGIN
    UPDATE public.tickets
    SET status = 'closed', closed_at = clock_timestamp(),
        closed_by = p_operator_id, close_after = NULL
    WHERE id = p_ticket_id AND operator_id = p_operator_id
        AND status IN ('operator_processing', 'waiting_client');
    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    -- Уже отправленные карточки остаются в истории, задачи в очереди отменяем
    UPDATE public.bot_outbox
    SET status = 'failed', last_error = 'тикет закрыт оператором'
    WHERE ticket_id = p_ticket_id AND action = 'notify_operator' AND status = 'pending';
    RETURN TRUE;
END;
$$;

COMMIT;
