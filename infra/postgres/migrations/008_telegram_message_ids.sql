ALTER TABLE public.messages
    ADD COLUMN IF NOT EXISTS telegram_message_id BIGINT;
