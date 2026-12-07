PRAGMA foreign_keys = ON;

BEGIN;

CREATE TABLE sources (
    source_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('vault_markdown', 'conversation', 'attachment')),
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE source_versions (
    version_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources,
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    body BLOB NOT NULL,
    media_type TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE (source_id, sha256),
    UNIQUE (source_id, version_id)
) STRICT;

CREATE TABLE source_observations (
    observation_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources,
    version_id TEXT,
    path TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('present', 'missing')),
    CHECK ((state = 'present') = (version_id IS NOT NULL)),
    FOREIGN KEY (source_id, version_id) REFERENCES source_versions (source_id, version_id)
) STRICT;

CREATE INDEX observations_by_path ON source_observations (path, observed_at DESC);

CREATE TABLE subjects (
    subject_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('person', 'project', 'work', 'conversation', 'system')),
    label TEXT NOT NULL
) STRICT;

CREATE TABLE aliases (
    subject_id TEXT NOT NULL REFERENCES subjects,
    alias TEXT NOT NULL,
    PRIMARY KEY (subject_id, alias)
) STRICT;

CREATE TABLE claims (
    claim_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL REFERENCES subjects,
    field TEXT NOT NULL,
    detail TEXT NOT NULL CHECK (json_valid(detail)),
    status TEXT NOT NULL CHECK (status IN (
        'planned', 'reported', 'observed', 'opinion', 'unknown'
    )),
    provenance TEXT NOT NULL CHECK (provenance IN (
        'owner_statement', 'direct_test', 'external_source', 'model_inference', 'unknown'
    )),
    asserted_on TEXT,
    effective_from TEXT,
    effective_to TEXT,
    recorded_at TEXT NOT NULL,
    CHECK (effective_to IS NULL OR (effective_from IS NOT NULL AND effective_from < effective_to)),
    CHECK (provenance <> 'model_inference' OR status NOT IN ('observed', 'reported'))
) STRICT;

CREATE INDEX claims_by_subject_field ON claims (subject_id, field, asserted_on);

CREATE TABLE evidence (
    evidence_id TEXT PRIMARY KEY,
    version_id TEXT NOT NULL REFERENCES source_versions,
    start_byte INTEGER NOT NULL CHECK (start_byte >= 0),
    end_byte INTEGER NOT NULL CHECK (end_byte > start_byte),
    evidence_on TEXT,
    UNIQUE (version_id, start_byte, end_byte)
) STRICT;

CREATE TRIGGER evidence_within_source
BEFORE INSERT ON evidence
WHEN NEW.end_byte > (SELECT length(body) FROM source_versions WHERE version_id = NEW.version_id)
BEGIN
    SELECT RAISE(ABORT, 'Evidence exceeds source bytes');
END;

CREATE TABLE claim_evidence (
    claim_id TEXT NOT NULL REFERENCES claims,
    evidence_id TEXT NOT NULL REFERENCES evidence,
    PRIMARY KEY (claim_id, evidence_id)
) STRICT;

CREATE TABLE claim_relations (
    claim_id TEXT NOT NULL REFERENCES claims,
    prior_claim_id TEXT NOT NULL REFERENCES claims,
    relation TEXT NOT NULL CHECK (relation IN ('updates', 'corrects')),
    PRIMARY KEY (claim_id, prior_claim_id),
    CHECK (claim_id <> prior_claim_id)
) STRICT;

CREATE TABLE claim_reviews (
    review_id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL REFERENCES claims,
    decision TEXT NOT NULL CHECK (decision IN ('accepted', 'rejected')),
    authority TEXT NOT NULL CHECK (authority IN ('owner', 'verified_import')),
    recorded_at TEXT NOT NULL,
    reason TEXT NOT NULL
) STRICT;

CREATE INDEX reviews_by_claim ON claim_reviews (claim_id, recorded_at DESC);

PRAGMA user_version = 1;
COMMIT;
