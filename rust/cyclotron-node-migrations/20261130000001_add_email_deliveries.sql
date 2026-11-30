CREATE TABLE IF NOT EXISTS cyclotron_email_deliveries (
    message_id UUID PRIMARY KEY,
    team_id INT NOT NULL,
    job_id UUID NOT NULL,
    attempt_token UUID NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('attempt_started', 'sent', 'not_sent', 'failed', 'unknown')),
    unknown_by TEXT CHECK (unknown_by IN ('observer')),
    failed_reason TEXT,
    attempts SMALLINT NOT NULL,
    attempt_started_at TIMESTAMPTZ NOT NULL,
    deadline_at TIMESTAMPTZ NOT NULL,
    settled_at TIMESTAMPTZ,
    provider_message_id TEXT,
    expires_at TIMESTAMPTZ NOT NULL
) WITH (fillfactor = 90);

CREATE INDEX IF NOT EXISTS idx_cyclotron_email_deliveries_expires_at
    ON cyclotron_email_deliveries (expires_at);
