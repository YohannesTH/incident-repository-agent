-- Initial schema and seed data for the target incident-response app.

CREATE TABLE IF NOT EXISTS items (
    id          BIGSERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT items_name_nonempty CHECK (length(btrim(name)) > 0)
);

CREATE TABLE IF NOT EXISTS jobs (
    id            BIGSERIAL PRIMARY KEY,
    job_type      TEXT NOT NULL,
    payload       JSONB NOT NULL DEFAULT '{}'::jsonb,
    status        TEXT NOT NULL DEFAULT 'pending',
    attempts      INTEGER NOT NULL DEFAULT 0,
    max_retries   INTEGER NOT NULL DEFAULT 3,
    result        JSONB,
    error_message TEXT,
    locked_at     TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT jobs_status_valid CHECK (status IN ('pending', 'processing', 'completed', 'failed')),
    CONSTRAINT jobs_attempts_nonneg CHECK (attempts >= 0),
    CONSTRAINT jobs_max_retries_nonneg CHECK (max_retries >= 0)
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_created_at
    ON jobs (status, created_at);

CREATE TABLE IF NOT EXISTS app_config (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Operational defaults (idempotent)
INSERT INTO app_config (key, value) VALUES
    ('maintenance_mode', 'false'),
    ('worker_enabled', 'true'),
    ('max_job_batch_size', '5'),
    ('job_timeout_s', '15')
ON CONFLICT (key) DO NOTHING;

-- Seed baseline records only when tables are empty
INSERT INTO items (name, payload)
SELECT seed.name, seed.payload
FROM (VALUES
    ('sensor-alpha', '{"region": "us-east", "active": true}'::jsonb),
    ('sensor-beta', '{"region": "eu-west", "active": true}'::jsonb),
    ('sensor-gamma', '{"region": "ap-south", "active": false}'::jsonb)
) AS seed(name, payload)
WHERE NOT EXISTS (SELECT 1 FROM items);

INSERT INTO jobs (job_type, payload, status, attempts, result)
SELECT seed.job_type, seed.payload, seed.status, seed.attempts, seed.result
FROM (VALUES
    ('uppercase', '{"text": "bootstrap ok"}'::jsonb, 'completed', 1, '{"text": "BOOTSTRAP OK"}'::jsonb),
    ('sum', '{"numbers": [1, 2, 3, 4]}'::jsonb, 'completed', 1, '{"total": 10}'::jsonb)
) AS seed(job_type, payload, status, attempts, result)
WHERE NOT EXISTS (SELECT 1 FROM jobs);
