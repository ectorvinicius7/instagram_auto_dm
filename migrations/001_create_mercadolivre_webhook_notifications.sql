CREATE TABLE IF NOT EXISTS mercadolivre_webhook_notifications (
    id BIGSERIAL PRIMARY KEY,
    notification_key TEXT NOT NULL UNIQUE,
    external_id TEXT,
    topic TEXT NOT NULL,
    resource TEXT NOT NULL,
    user_id TEXT NOT NULL,
    application_id TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1 CHECK (attempts >= 1),
    sent_at TIMESTAMPTZ,
    received_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'pendente'
        CHECK (status IN ('pendente', 'enfileirado', 'processando', 'processado', 'erro')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS mercadolivre_webhook_notifications_status_created_idx
ON mercadolivre_webhook_notifications (status, created_at)
WHERE status = 'pendente';

CREATE INDEX IF NOT EXISTS mercadolivre_webhook_notifications_topic_resource_idx
ON mercadolivre_webhook_notifications (topic, resource);
