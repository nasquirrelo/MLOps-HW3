
CREATE EXTENSION IF NOT EXISTS vector;

CREATE SCHEMA IF NOT EXISTS domain;

CREATE TABLE IF NOT EXISTS domain.accounts (
    tenant_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    plan TEXT NOT NULL,
    region TEXT NOT NULL,
    storage_used_gib INTEGER NOT NULL,
    storage_limit_gib INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS domain.identities (
    user_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL
        REFERENCES domain.accounts(tenant_id),
    role TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS domain.service_statuses (
    service_id TEXT NOT NULL,
    region TEXT NOT NULL,
    status TEXT NOT NULL,
    incident_id TEXT,
    description TEXT NOT NULL,
    PRIMARY KEY (service_id, region)
);

CREATE TABLE IF NOT EXISTS domain.tickets (
    ticket_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL
        REFERENCES domain.identities(user_id),
    tenant_id TEXT NOT NULL
        REFERENCES domain.accounts(tenant_id),
    service_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    description TEXT NOT NULL,
    priority TEXT NOT NULL,
    status TEXT NOT NULL,
    idempotency_key TEXT,
    UNIQUE (user_id, idempotency_key)
);


CREATE TABLE IF NOT EXISTS knowledge_chunks (
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    chunk_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    scope TEXT NOT NULL,
    status TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    embedding VECTOR(384) NOT NULL,
    PRIMARY KEY (document_id, version, chunk_id)
);

CREATE SCHEMA IF NOT EXISTS agent;


-- Диалоги пользователей
CREATE TABLE IF NOT EXISTS agent.dialogs (
    dialog_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES domain.identities(user_id),
    tenant_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- Состояние запросов
CREATE TABLE IF NOT EXISTS agent.requests (
    request_id TEXT PRIMARY KEY,
    dialog_id TEXT NOT NULL REFERENCES agent.dialogs(dialog_id),
    config_name TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    ttft_ms DOUBLE PRECISION,
    duration_ms DOUBLE PRECISION,
    error TEXT,
    trace JSONB NOT NULL DEFAULT '{}'::jsonb
);


-- История сообщений
CREATE TABLE IF NOT EXISTS agent.messages (
    message_id BIGSERIAL PRIMARY KEY,
    dialog_id TEXT NOT NULL REFERENCES agent.dialogs(dialog_id),
    request_id TEXT NOT NULL REFERENCES agent.requests(request_id),
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- Долговременная семантическая память
CREATE TABLE IF NOT EXISTS agent.memories (
    memory_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES domain.identities(user_id),
    tenant_id TEXT NOT NULL,
    content TEXT NOT NULL,
    embedding VECTOR(384) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- Предложения о создании заявок
CREATE TABLE IF NOT EXISTS agent.proposals (
    proposal_id TEXT PRIMARY KEY,
    dialog_id TEXT NOT NULL REFERENCES agent.dialogs(dialog_id),
    user_id TEXT NOT NULL REFERENCES domain.identities(user_id),
    tenant_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    ticket_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (
        NOW() + INTERVAL '30 minutes'
    )
);


CREATE INDEX IF NOT EXISTS messages_dialog_idx
ON agent.messages(dialog_id, message_id);

CREATE INDEX IF NOT EXISTS memories_owner_idx
ON agent.memories(user_id, tenant_id);