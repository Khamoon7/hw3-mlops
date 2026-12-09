-- База учебного HTTP-сервиса предметной области (nimbus_domain).
-- Все сущности разделены по namespace: "main" - основной стенд, остальные - изолированные
-- пространства сценариев оценки (сбрасываются к исходному service_state.json).

CREATE TABLE IF NOT EXISTS namespaces (
    namespace   text PRIMARY KEY,
    kind        text NOT NULL CHECK (kind IN ('main', 'isolated')),
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS identities (
    namespace   text NOT NULL,
    user_id     text NOT NULL,
    tenant_id   text NOT NULL,
    role        text NOT NULL CHECK (role IN ('user', 'operator')),
    PRIMARY KEY (namespace, user_id)
);

CREATE TABLE IF NOT EXISTS accounts (
    namespace          text NOT NULL,
    tenant_id          text NOT NULL,
    name               text NOT NULL,
    plan               text NOT NULL,
    region             text NOT NULL,
    storage_used_gib   numeric NOT NULL,
    storage_limit_gib  numeric NOT NULL,
    PRIMARY KEY (namespace, tenant_id)
);

CREATE TABLE IF NOT EXISTS service_statuses (
    namespace    text NOT NULL,
    service_id   text NOT NULL,
    region       text NOT NULL,
    status       text NOT NULL,
    incident_id  text,
    description  text NOT NULL,
    PRIMARY KEY (namespace, service_id, region)
);

CREATE SEQUENCE IF NOT EXISTS ticket_seq START 1000;

CREATE TABLE IF NOT EXISTS tickets (
    namespace    text NOT NULL,
    ticket_id    text NOT NULL,
    user_id      text NOT NULL,
    tenant_id    text NOT NULL,
    service_id   text NOT NULL,
    subject      text NOT NULL,
    description  text NOT NULL,
    priority     text NOT NULL,
    status       text NOT NULL,
    origin       text NOT NULL DEFAULT 'api' CHECK (origin IN ('seed', 'api')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (namespace, ticket_id)
);

-- Идемпотентность записи: ключ уникален в пределах (namespace, user_id).
CREATE TABLE IF NOT EXISTS idempotency_keys (
    namespace     text NOT NULL,
    user_id       text NOT NULL,
    key           text NOT NULL,
    request_hash  text NOT NULL,
    ticket_id     text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (namespace, user_id, key)
);

-- Управляемые сбои для тестов (только через административный токен).
CREATE TABLE IF NOT EXISTS faults (
    namespace   text NOT NULL,
    fault_type  text NOT NULL,
    remaining   integer NOT NULL,
    PRIMARY KEY (namespace, fault_type)
);
