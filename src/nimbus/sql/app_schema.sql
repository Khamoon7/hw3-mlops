-- База приложения агента (nimbus_app). Источник истины для диалогов, запросов, памяти,
-- предложений обращений и журналов (инструменты, вызовы LLM, поиск).
-- Векторы лежат в Qdrant и считаются производным индексом, восстанавливаемым отсюда.

CREATE TABLE IF NOT EXISTS identities (
    token_sha256  text PRIMARY KEY,
    namespace     text NOT NULL,
    user_id       text NOT NULL,
    tenant_id     text NOT NULL,
    role          text NOT NULL CHECK (role IN ('user', 'operator')),
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS identities_ns_user ON identities(namespace, user_id);

CREATE TABLE IF NOT EXISTS conversations (
    id          uuid PRIMARY KEY,
    namespace   text NOT NULL,
    user_id     text NOT NULL,
    title       text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS conversations_owner ON conversations(namespace, user_id, updated_at DESC);

-- Пользовательский запрос (одно сообщение пользователя и его обработка).
CREATE TABLE IF NOT EXISTS requests (
    id               uuid PRIMARY KEY,
    conversation_id  uuid NOT NULL REFERENCES conversations(id),
    namespace        text NOT NULL,
    user_id          text NOT NULL,
    idempotency_key  text NOT NULL,
    attempt          integer NOT NULL DEFAULT 1,
    input_hash       text NOT NULL,
    input_text       text NOT NULL,
    status           text NOT NULL CHECK (status IN ('running', 'completed', 'cancelled', 'failed', 'limit_exceeded')),
    error_code       text,
    error_message    text,
    config_name      text NOT NULL,
    config_version   text NOT NULL,
    trace_id         text,
    started_at       timestamptz NOT NULL DEFAULT now(),
    deadline_at      timestamptz NOT NULL,
    finished_at      timestamptz,
    metrics          jsonb NOT NULL DEFAULT '{}'::jsonb
);
-- Политика параллельных сообщений: в диалоге не больше одного выполняющегося запроса
CREATE UNIQUE INDEX IF NOT EXISTS requests_one_running ON requests(conversation_id) WHERE status = 'running';
CREATE UNIQUE INDEX IF NOT EXISTS requests_idem ON requests(namespace, user_id, conversation_id, idempotency_key, attempt);
CREATE INDEX IF NOT EXISTS requests_started ON requests(started_at);

-- В историю попадают только сообщения со status='final'.
CREATE TABLE IF NOT EXISTS messages (
    id               bigserial PRIMARY KEY,
    conversation_id  uuid NOT NULL REFERENCES conversations(id),
    request_id       uuid REFERENCES requests(id),
    role             text NOT NULL CHECK (role IN ('user', 'assistant', 'event')),
    content          text NOT NULL,
    status           text NOT NULL CHECK (status IN ('final', 'partial', 'cancelled', 'failed')),
    sources          jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS messages_conv ON messages(conversation_id, id);

CREATE TABLE IF NOT EXISTS llm_calls (
    id                   bigserial PRIMARY KEY,
    request_id           uuid NOT NULL REFERENCES requests(id),
    step                 integer NOT NULL,
    attempt              integer NOT NULL,
    purpose              text NOT NULL DEFAULT 'agent',
    model                text NOT NULL,
    provider             text,
    prompt_version       text NOT NULL,
    params               jsonb NOT NULL,
    input_tokens         integer,
    output_tokens        integer,
    reasoning_tokens     integer,
    cached_tokens        integer,
    tokens_estimated     boolean NOT NULL DEFAULT false,
    cost_usd             double precision,
    cost_source          text,
    first_chunk_ms       double precision,
    first_content_ms     double precision,
    latency_ms           double precision,
    status               text NOT NULL,
    finish_reason        text,
    error                text,
    input_snapshot       jsonb,
    output_snapshot      jsonb,
    created_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS llm_calls_req ON llm_calls(request_id);

-- Журнал инструментов (включая отклоненные вызовы и подтвержденное создание обращений).
CREATE TABLE IF NOT EXISTS tool_calls (
    id           bigserial PRIMARY KEY,
    request_id   uuid REFERENCES requests(id),
    proposal_id  uuid,
    namespace    text NOT NULL,
    user_id      text NOT NULL,
    step         integer,
    name         text NOT NULL,
    args         jsonb NOT NULL DEFAULT '{}'::jsonb,
    status       text NOT NULL CHECK (status IN ('ok', 'error', 'rejected')),
    error_code   text,
    result       jsonb,
    attempts     integer NOT NULL DEFAULT 1,
    latency_ms   double precision,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS tool_calls_req ON tool_calls(request_id);

CREATE TABLE IF NOT EXISTS retrievals (
    id             bigserial PRIMARY KEY,
    request_id     uuid REFERENCES requests(id),
    kind           text NOT NULL CHECK (kind IN ('knowledge', 'memory')),
    query          text NOT NULL,
    filters        jsonb NOT NULL,
    index_version  text,
    results        jsonb NOT NULL,
    latency_ms     double precision,
    error          text,
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS retrievals_req ON retrievals(request_id);

-- Долговременная память пользователя. Источник истины; Qdrant - производный индекс.
CREATE TABLE IF NOT EXISTS memories (
    id             uuid PRIMARY KEY,
    namespace      text NOT NULL,
    owner_user_id  text NOT NULL,
    key            text NOT NULL,
    value          text NOT NULL,
    version        integer NOT NULL,
    deleted        boolean NOT NULL DEFAULT false,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (namespace, owner_user_id, key)
);
CREATE TABLE IF NOT EXISTS memory_versions (
    memory_id   uuid NOT NULL REFERENCES memories(id),
    version     integer NOT NULL,
    value       text NOT NULL,
    deleted     boolean NOT NULL,
    changed_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (memory_id, version)
);

-- Предложение обращения: создается агентом, исполняется только отдельным подтверждением.
CREATE TABLE IF NOT EXISTS proposals (
    id               uuid PRIMARY KEY,
    namespace        text NOT NULL,
    user_id          text NOT NULL,
    conversation_id  uuid NOT NULL REFERENCES conversations(id),
    request_id       uuid REFERENCES requests(id),
    content          jsonb NOT NULL,
    content_hash     text NOT NULL,
    status           text NOT NULL CHECK (status IN ('pending', 'superseded', 'confirming', 'confirmed', 'unknown_outcome')),
    idempotency_key  text,
    ticket_id        text,
    last_error       text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    confirmed_at     timestamptz
);
CREATE INDEX IF NOT EXISTS proposals_conv ON proposals(conversation_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS proposals_idem ON proposals(namespace, user_id, idempotency_key) WHERE idempotency_key IS NOT NULL;

-- Корпус базы знаний: все версии документов и их фрагменты. corpus позволяет держать
-- отдельные тестовые корпуса (эксперимент с обновлением документа), не трогая основной.
CREATE TABLE IF NOT EXISTS kb_documents (
    corpus        text NOT NULL,
    document_id   text NOT NULL,
    version       integer NOT NULL,
    title         text NOT NULL,
    text          text NOT NULL,
    scope         text NOT NULL CHECK (scope IN ('public', 'tenant', 'operator')),
    tenant_id     text,
    status        text NOT NULL CHECK (status IN ('current', 'obsolete')),
    source_kind   text NOT NULL,
    content_hash  text NOT NULL,
    active        boolean NOT NULL DEFAULT false,
    loaded_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (corpus, document_id, version)
);
CREATE TABLE IF NOT EXISTS kb_chunks (
    chunk_id       text PRIMARY KEY,
    corpus         text NOT NULL,
    document_id    text NOT NULL,
    version        integer NOT NULL,
    ord            integer NOT NULL,
    text           text NOT NULL,
    char_start     integer NOT NULL,
    char_end       integer NOT NULL,
    active         boolean NOT NULL,
    index_version  text NOT NULL,
    FOREIGN KEY (corpus, document_id, version) REFERENCES kb_documents(corpus, document_id, version)
);
CREATE TABLE IF NOT EXISTS kb_index_state (
    corpus           text PRIMARY KEY,
    index_version    text NOT NULL,
    embedding_model  text NOT NULL,
    chunker          jsonb NOT NULL,
    corpus_hash      text NOT NULL,
    documents        integer NOT NULL,
    active_chunks    integer NOT NULL,
    updated_at       timestamptz NOT NULL DEFAULT now()
);

-- Какой процесс приложения ведет запрос: при старте процесс помечает свои зависшие запросы прерванными
ALTER TABLE requests ADD COLUMN IF NOT EXISTS worker text NOT NULL DEFAULT 'app';
ALTER TABLE requests ADD COLUMN IF NOT EXISTS answer text;

-- Управляемые сбои приложения для изолированных namespace (тесты и сценарии оценки)
CREATE TABLE IF NOT EXISTS app_faults (
    namespace   text NOT NULL,
    fault_type  text NOT NULL,
    remaining   integer NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (namespace, fault_type)
);

-- Журнал переключений конфигурации агента (baseline -> candidate и откат). Последняя запись = активная.
CREATE TABLE IF NOT EXISTS config_switches (
    id           bigserial PRIMARY KEY,
    from_config  text,
    to_config    text NOT NULL,
    to_version   text NOT NULL,
    at           timestamptz NOT NULL DEFAULT now()
);
