-- CodeGraph schema — PostgreSQL backend.
-- Applied idempotently on PgStore.connect(). Safe to re-run.

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS nodes (
    fqn         TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    name        TEXT NOT NULL,
    repo        TEXT,
    file_path   TEXT,
    start_line  INT,
    end_line    INT,
    language    TEXT,
    props       JSONB NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_nodes_label_repo ON nodes(label, repo);
CREATE INDEX IF NOT EXISTS idx_nodes_name_trgm  ON nodes USING gin(name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_nodes_props      ON nodes USING gin(props);
CREATE INDEX IF NOT EXISTS idx_nodes_file_repo  ON nodes(file_path, repo);

CREATE TABLE IF NOT EXISTS edges (
    from_fqn  TEXT NOT NULL,
    to_fqn    TEXT NOT NULL,
    rel_type  TEXT NOT NULL,
    props     JSONB NOT NULL DEFAULT '{}',
    PRIMARY KEY (from_fqn, to_fqn, rel_type)
);

CREATE INDEX IF NOT EXISTS idx_edges_to_type   ON edges(to_fqn, rel_type);
CREATE INDEX IF NOT EXISTS idx_edges_from_type ON edges(from_fqn, rel_type);
