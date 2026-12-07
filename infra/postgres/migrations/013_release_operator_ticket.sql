BEGIN;

CREATE OR REPLACE FUNCTION public.release_operator_ticket(
    p_ticket_id BIGINT, p_operator_id BIGINT, p_reply_round INTEGER
) RETURNS BOOLEAN LANGUAGE plpgsql AS $$
DECLARE
    v_next_round INTEGER;
BEGIN
    IF p_operator_id IS NULL THEN
        RETURN FALSE;
    END IF;

    -- Синхронизируем освобождение места с назначением тикета тому же оператору.
    PERFORM pg_advisory_xact_lock(p_operator_id);
    UPDATE public.tickets
    SET status = 'waiting_operator', operator_id = NULL, close_after = NULL,
        reply_round = reply_round + 1
    WHERE id = p_ticket_id AND operator_id = p_operator_id AND reply_round = p_reply_round
        AND status IN ('operator_processing', 'waiting_client')
    RETURNING reply_round INTO v_next_round;
    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    UPDATE public.bot_outbox SET status = 'failed', last_error = 'оператор вернул тикет в очередь'
    WHERE ticket_id = p_ticket_id AND action = 'notify_operator' AND status = 'pending';

    INSERT INTO public.bot_outbox (ticket_id, reply_round, action)
    VALUES (p_ticket_id, v_next_round, 'notify_operator');
    RETURN TRUE;
END;
$$;

COMMIT;
