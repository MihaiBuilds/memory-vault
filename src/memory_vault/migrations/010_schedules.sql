-- Memory Vault — schedules for the opt-in scheduler
--
-- One row per schedule. Nothing reads this table unless the user starts
-- `memory-vault scheduler`, and rows are created only by
-- `memory-vault schedule add`.
--
-- `last_*` record the outcome of the most recent run, so an unattended
-- deletion leaves a trace: when it ran, whether it worked, what it purged,
-- and (shortened, with no connection string) why it failed.

CREATE TABLE IF NOT EXISTS schedules (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name            TEXT NOT NULL UNIQUE,
    operation       TEXT NOT NULL,
    arguments       JSONB NOT NULL DEFAULT '{}'::jsonb,
    cron_expression TEXT NOT NULL,
    enabled         BOOLEAN NOT NULL DEFAULT true,
    next_run_at     TIMESTAMPTZ NOT NULL,
    last_run_at     TIMESTAMPTZ,
    last_status     TEXT,
    last_result     JSONB,
    last_error      TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The scheduler's only hot query: enabled rows that are due.
CREATE INDEX IF NOT EXISTS schedules_due_idx ON schedules (next_run_at) WHERE enabled;

-- Grants are explicit and unconditional. Migration 009's default privileges
-- only cover tables created by the role that ran 009, so a table created by
-- any other role (a separate migrator login, for example) would otherwise be
-- unreadable by the app role without anyone noticing.
GRANT SELECT, INSERT, UPDATE, DELETE ON schedules TO memory_vault_app;
GRANT SELECT ON schedules TO memory_vault_readonly;
GRANT ALL PRIVILEGES ON schedules TO memory_vault_migrator;
