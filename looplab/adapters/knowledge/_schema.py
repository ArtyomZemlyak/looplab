"""SQLite schema shared by persistent storage and the authorized search corpus."""

TOKENIZER = "unicode61 remove_diacritics 2"

SCHEMA = f"""
-- ============================================================================
-- LOOPLAB 2.0 CROSS-DOMAIN KNOWLEDGE STORE DDL (SQLite + FTS5 + Memora)
-- ============================================================================

CREATE TABLE IF NOT EXISTS projection_watermarks (
    namespace_id        TEXT PRIMARY KEY,
    last_authority_seq  INTEGER NOT NULL,
    updated_at_utc      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS extension_projection (
    namespace_id TEXT NOT NULL, source TEXT NOT NULL, position INTEGER NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY (namespace_id, source, position)
);

CREATE TABLE IF NOT EXISTS domains (
    domain_id           TEXT NOT NULL,
    namespace_id        TEXT NOT NULL,
    name                TEXT NOT NULL,
    description         TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (namespace_id, domain_id),
    UNIQUE (namespace_id, name)
);

CREATE TABLE IF NOT EXISTS entity_types (
    type_id             TEXT PRIMARY KEY,
    schema_ref          TEXT NOT NULL,
    schema_version      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS entities (
    namespace_id        TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    type_id             TEXT NOT NULL REFERENCES entity_types(type_id),
    current_rev         INTEGER NOT NULL DEFAULT 1,
    acl_policy_id       TEXT NOT NULL,
    canonical_title     TEXT NOT NULL,
    summary_text        TEXT NOT NULL DEFAULT '',
    created_event_seq   INTEGER NOT NULL,
    updated_event_seq   INTEGER NOT NULL,
    PRIMARY KEY (namespace_id, entity_id)
);

CREATE TABLE IF NOT EXISTS entity_revisions (
    namespace_id        TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    rev                 INTEGER NOT NULL,
    payload_json        TEXT NOT NULL,
    source_event_seq    INTEGER NOT NULL,
    validity            TEXT NOT NULL,
    PRIMARY KEY (namespace_id, entity_id, rev),
    FOREIGN KEY (namespace_id, entity_id) REFERENCES entities(namespace_id, entity_id)
);

CREATE TABLE IF NOT EXISTS study_memberships (
    namespace_id        TEXT NOT NULL,
    study_id            TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    role                TEXT NOT NULL,
    PRIMARY KEY (namespace_id, study_id, entity_id, role),
    FOREIGN KEY (namespace_id, entity_id) REFERENCES entities(namespace_id, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_study_entity ON study_memberships(namespace_id, entity_id, study_id, role);

CREATE TABLE IF NOT EXISTS domain_memberships (
    namespace_id        TEXT NOT NULL,
    domain_id           TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    role                TEXT NOT NULL DEFAULT 'primary',
    PRIMARY KEY (namespace_id, domain_id, entity_id),
    FOREIGN KEY (namespace_id, domain_id) REFERENCES domains(namespace_id, domain_id),
    FOREIGN KEY (namespace_id, entity_id) REFERENCES entities(namespace_id, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_domain_entity ON domain_memberships(namespace_id, entity_id, domain_id);

-- First-Class Global Concepts & Multilingual Aliases
CREATE TABLE IF NOT EXISTS concept_aliases (
    namespace_id        TEXT NOT NULL,
    concept_id          TEXT NOT NULL,
    alias_text          TEXT NOT NULL,
    language            TEXT NOT NULL DEFAULT 'en',
    scope_ref           TEXT NOT NULL DEFAULT '*',
    validity            TEXT NOT NULL DEFAULT 'ACTIVE',
    PRIMARY KEY (namespace_id, concept_id, alias_text, language),
    FOREIGN KEY (namespace_id, concept_id) REFERENCES entities(namespace_id, entity_id)
);

-- First-Class Problem Pattern + Scoped Problem Occurrences
CREATE TABLE IF NOT EXISTS problems (
    namespace_id        TEXT NOT NULL,
    problem_id          TEXT NOT NULL,
    severity            TEXT NOT NULL,
    state               TEXT NOT NULL,
    resolution_criteria TEXT NOT NULL,
    PRIMARY KEY (namespace_id, problem_id),
    FOREIGN KEY (namespace_id, problem_id) REFERENCES entities(namespace_id, entity_id)
);

CREATE TABLE IF NOT EXISTS problem_occurrences (
    occurrence_id       TEXT NOT NULL,
    namespace_id        TEXT NOT NULL,
    problem_id          TEXT NOT NULL,
    study_id            TEXT NOT NULL,
    domain_id           TEXT NOT NULL,
    attempt_id          TEXT,
    experiment_id       TEXT,
    dataset_release     TEXT,
    evidence_ref        TEXT,
    state               TEXT NOT NULL,
    PRIMARY KEY (namespace_id, occurrence_id),
    FOREIGN KEY (namespace_id, domain_id) REFERENCES domains(namespace_id, domain_id),
    FOREIGN KEY (namespace_id, problem_id) REFERENCES problems(namespace_id, problem_id)
);

CREATE INDEX IF NOT EXISTS idx_problem_occurrence ON problem_occurrences(namespace_id, problem_id, domain_id);
CREATE INDEX IF NOT EXISTS idx_occurrence_experiment ON problem_occurrences(namespace_id, experiment_id);

-- 2-Axis Lessons (direction vs implementation — REFUTED_DESIGN_INSTANCE never poisons good directions!)
CREATE TABLE IF NOT EXISTS lessons (
    namespace_id            TEXT NOT NULL,
    lesson_id               TEXT NOT NULL,
    direction_assessment    TEXT NOT NULL,
    implementation_status   TEXT NOT NULL,
    applicability_scope     TEXT NOT NULL, -- JSON: domain, data_regime, scale
    evidence_refs_json      TEXT NOT NULL,
    PRIMARY KEY (namespace_id, lesson_id),
    FOREIGN KEY (namespace_id, lesson_id) REFERENCES entities(namespace_id, entity_id)
);

-- Dynamic Edge Registry + Typed Edges + Evidence Binding
CREATE TABLE IF NOT EXISTS edge_types (
    edge_type_id        TEXT PRIMARY KEY,
    schema_ref          TEXT NOT NULL,
    symmetry            TEXT NOT NULL,
    cycle_policy        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS edge_type_pairs (
    edge_type_id        TEXT NOT NULL REFERENCES edge_types(edge_type_id),
    source_type         TEXT NOT NULL REFERENCES entity_types(type_id),
    target_type         TEXT NOT NULL REFERENCES entity_types(type_id),
    PRIMARY KEY (edge_type_id, source_type, target_type)
);

CREATE TABLE IF NOT EXISTS edges (
    namespace_id        TEXT NOT NULL,
    edge_id             TEXT NOT NULL,
    edge_type_id        TEXT NOT NULL REFERENCES edge_types(edge_type_id),
    source_id           TEXT NOT NULL,
    source_rev          INTEGER NOT NULL,
    target_id           TEXT NOT NULL,
    target_rev          INTEGER NOT NULL,
    assertion_json      TEXT NOT NULL,
    validity            TEXT NOT NULL DEFAULT 'ACTIVE',
    PRIMARY KEY (namespace_id, edge_id),
    FOREIGN KEY (namespace_id, source_id, source_rev)
        REFERENCES entity_revisions(namespace_id, entity_id, rev),
    FOREIGN KEY (namespace_id, target_id, target_rev)
        REFERENCES entity_revisions(namespace_id, entity_id, rev)
);
CREATE INDEX IF NOT EXISTS idx_edges_fwd ON edges(namespace_id, source_id, edge_type_id, validity);
CREATE INDEX IF NOT EXISTS idx_edges_rev ON edges(namespace_id, target_id, edge_type_id, validity);

CREATE TABLE IF NOT EXISTS edge_evidence (
    namespace_id        TEXT NOT NULL,
    edge_id             TEXT NOT NULL,
    evidence_entity_id  TEXT NOT NULL,
    evidence_rev        INTEGER NOT NULL,
    PRIMARY KEY (namespace_id, edge_id, evidence_entity_id, evidence_rev),
    FOREIGN KEY (namespace_id, edge_id) REFERENCES edges(namespace_id, edge_id),
    FOREIGN KEY (namespace_id, evidence_entity_id, evidence_rev)
        REFERENCES entity_revisions(namespace_id, entity_id, rev)
);

-- Pre-retrieval ACLs + Unicode FTS5 + Memora Derived Abstractions + External KB Sync
CREATE TABLE IF NOT EXISTS acl_grants (
    acl_policy_id       TEXT NOT NULL,
    namespace_id        TEXT NOT NULL,
    principal_pattern   TEXT NOT NULL,
    permission          TEXT NOT NULL,
    PRIMARY KEY (namespace_id, acl_policy_id, permission, principal_pattern)
);

CREATE VIRTUAL TABLE IF NOT EXISTS entities_fts USING fts5(
    namespace_id UNINDEXED,
    entity_id UNINDEXED,
    acl_policy_id UNINDEXED,
    title,
    body,
    memora_cues,
    tokenize='{TOKENIZER}'
);

CREATE TABLE IF NOT EXISTS external_sync_links (
    connector_id        TEXT NOT NULL, -- obsidian, confluence_kb, wiki_git, neo4j
    connector_scope     TEXT NOT NULL,
    remote_id           TEXT NOT NULL,
    namespace_id        TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    remote_version      TEXT NOT NULL,
    base_digest         TEXT NOT NULL,
    local_digest        TEXT NOT NULL,
    sync_state          TEXT NOT NULL,
    updated_at_utc      TEXT NOT NULL,
    PRIMARY KEY (connector_scope, namespace_id, remote_id),
    FOREIGN KEY (namespace_id, entity_id) REFERENCES entities(namespace_id, entity_id)
);
"""
