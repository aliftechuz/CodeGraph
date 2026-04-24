# CodeGraph (PostgreSQL)

AST-based code knowledge graph for **PHP**. Parses PHP source, builds a **PostgreSQL** graph of classes, functions, Laravel endpoints, DB models, imports, and call chains — then exposes it all via MCP for Claude.

Fork of the original Neo4j-based CodeGraph, with the backend replaced by PostgreSQL and scope narrowed to PHP/Laravel (the target was the Nasiya BNPL services).

## Why PostgreSQL

- Team already knows SQL, no Cypher learning curve
- Existing Nasiya infrastructure (backup, monitoring, HA) applies out of the box
- Enterprise HA / PITR / RBAC available in open-source Community edition (unlike Neo4j)
- pgvector extension available for future semantic search over code
- Benchmark results: Postgres won 3 of 4 query types, Neo4j won 1 (5-hop path traversal) — all queries below 360ms on a 3-repo corpus

## What it extracts

**12 node labels**: Repository, Service, File, Module, Class, Function, Variable, Endpoint, DatabaseTable, Event, ExternalAPI, BusinessRule

**15 relationship types**: CONTAINS_FILE, DEFINES, CONTAINS, HAS_METHOD, HAS_FIELD, EXTENDS, IMPLEMENTS, CALLS, CALLS_EXTERNAL, EXPOSES, HANDLED_BY, READS_FROM, WRITES_TO, PUBLISHES, SUBSCRIBES_TO, IMPORTS

## Supported languages

PHP only. All other languages are skipped.

## Setup

### Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)
- Docker

### Install

```bash
cd CodeGraph-pg
uv sync
```

### Start Postgres

```bash
docker compose up -d
```

Defaults: `postgresql://codegraph:codegraph@localhost:5432/codegraph`

Override via env var:

```bash
export CODEGRAPH_PG_DSN=postgresql://user:pass@host:5432/db
```

## Usage

### Index repositories

```bash
# Single repo
uv run main.py index /path/to/your-repo

# With a custom name
uv run main.py index /path/to/your-repo --name my-service

# Multiple repos
uv run main.py index \
  /path/to/repo-one --name backend \
  /path/to/repo-two --name mobile
```

Indexing is incremental by default — only changed files get re-parsed.

### Re-index all

```bash
uv run reindex.py
```

Re-indexes every previously indexed repo (incremental).

### MCP server (Claude Desktop)

Add to `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "code-graph": {
      "command": "uv",
      "args": ["--directory", "/path/to/CodeGraph-pg", "run", "main.py"]
    }
  }
}
```

### MCP server (Claude Code)

```bash
claude mcp add --transport stdio -s user code-graph -- uv --directory /path/to/CodeGraph-pg run main.py
```

### Available MCP tools

| Tool | Description |
|---|---|
| `index_repository` | Index a local git repo into the graph |
| `query_code` | Execute raw SQL against the graph |
| `find_callers` | Find all functions that call a given function |
| `find_dependencies` | Find what a service depends on |
| `trace_endpoint` | Trace an API endpoint through the call graph |
| `list_services` | List all indexed repositories |
| `search_code` | Fuzzy search for any code entity by name |
| `graph_stats` | Node and relationship counts |

## Architecture

```
Claude Desktop / Claude Code
        │
    MCP (stdio)
        │
   main.py (FastMCP)
        │
   code_graph/
   ├── parser.py      ← tree-sitter AST parsing
   ├── languages.py   ← per-language node type mappings
   ├── schema.py      ← CodeNode / CodeRelationship
   ├── pg_store.py    ← async PostgreSQL client
   ├── schema.sql     ← idempotent DDL
   └── indexer.py     ← repo walker + orchestrator
        │
   PostgreSQL + pg_trgm (Docker)
```

## Schema

Two tables:

```sql
nodes(fqn PK, label, name, repo, file_path, start_line, end_line,
      language, props JSONB)
edges(from_fqn, to_fqn, rel_type, props JSONB)
```

Indexes on `(label, repo)`, GIN on `name` (pg_trgm) and `props`, plus edge-direction indexes. Schema is applied idempotently on `PgStore.connect()`.

## Example queries via Claude

- "What services are indexed?"
- "Who calls `processPayment`?"
- "Trace POST /api/checkout through the call graph"
- "What classes extend BaseRepository?"
- "Show me all REST endpoints in the payments service"

## Tests

```bash
uv run pytest tests/
```

Uses `testcontainers` to spin up a disposable Postgres per test module.
