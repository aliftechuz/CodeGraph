# PHPStan-based PHP Call/Handler Resolver — Design

**Date:** 2026-04-24
**Status:** Approved — ready for planning
**Scope change:** CodeGraph v2 narrows to **PHP-only**. Support for Swift / Kotlin / JS / TS / Go / Dart / C# / Python is removed.

---

## 1. Goal & Scope

### Problem

After indexing 4 PHP services (core, card, scoringprocess, application):

| Edge type | Total | Unresolved | Resolved |
|-----------|------:|-----------:|---------:|
| `CALLS`     | 28 712 | 28 712 (100%) | 0 |
| `HANDLED_BY` |    815 |    815 (100%) | 0 |

Every `to_fqn` points at a placeholder string (`call::someMethod`, `handler::App\Foo@bar`) instead of a real `Function` node. Consequence: MCP tools `trace_endpoint`, `find_callers`, `find_dependencies` return strings, not a traversable graph. The product promise ("business logic from source code") is unfulfilled.

### Root cause

The tree-sitter parser works **per file**. For a call like `$this->service->store($dto)` it cannot know the type of `$this->service` without:

- reading the class declaration of the enclosing file,
- following `use` imports to the service's namespace,
- inspecting the constructor / property type hints,
- resolving any parent-class chain.

A hand-rolled resolver that replicates this in Python is weeks of work and will still miss Laravel magic (`app()->make`, facades, container binding, macros). A real PHP static analyzer already solves all of this.

### Goal

Replace the placeholder-emitting logic for PHP with a resolver built on **PHPStan + Larastan**, running inside a Docker image, exchanging results with the Python indexer via JSONL.

### In scope

- PHP AST call resolution (`CALLS` edges) using PHPStan's type inference.
- Laravel route handler resolution (`HANDLED_BY` edges) — handled entirely in Python: the existing tree-sitter extractor (`laravel_routes.py`) already produces a fully qualified `Namespace\Class::method` handler FQN via the `use`-map. The resolver verifies that a `Function` node with that FQN exists in the graph and emits a real edge if so. PHPStan is not involved in handler resolution.
- A fresh `unresolved::<name>` node label with a structured `reason` (for calls PHPStan cannot infer — e.g. dynamic dispatch on `mixed`).
- Opt-in re-index flag `resolve_types=True`.
- Per-repo truncate + full rebuild of PHP edges before loading the resolver output (no incremental merge in this iteration).
- Removing extractors, language mappings, and tests for all non-PHP languages.

### Out of scope (this iteration)

- Candidate lists (layer 2 of unresolved — suggest N possible callees when PHPStan returns a union type). Deferred to a follow-up.
- Cross-repo HTTP call detection (`service-card → service-core` via Guzzle). Separate design.
- Kafka event publish / subscribe extraction. Separate design.
- Incremental resolver updates (per-file re-resolve on hash change). Phase 2.
- Languages other than PHP.

### Success criteria

1. After running `index_repository(path, resolve_types=True)` on all 4 services:
   - `CALLS` edges resolved ≥ 80% (target 85%).
   - `HANDLED_BY` edges resolved ≥ 95% (target 99% — the 815 edges already carry a fully qualified namespace string from `use`-map extraction).
2. `trace_endpoint("/applications/{id}/hold-down-payment", "POST")` returns the real controller method node and its first-level `CALLS` targets as `Function` nodes, not strings.
3. `find_callers("CancelApplication::execute")` returns every `Function` node that calls it across all 4 repos.
4. Total indexing wall-clock time with resolver ≤ 5× current (baseline was ~13 s; budget ~65 s for the 4-repo set).
5. Zero non-PHP code paths left in the Python code base after the clean-up.

---

## 2. Architecture

### High-level flow

```
┌──────────────────┐
│  Python Indexer  │
│  (main.py CLI /  │
│  MCP index tool) │
└────────┬─────────┘
         │
         │ 1. tree-sitter pass emits:
         │    - File / Class / Function / Endpoint nodes
         │    - DEFINES / HAS_METHOD / EXTENDS / IMPORTS edges
         │    - NO CALLS / HANDLED_BY edges (skipped when resolve_types=True)
         │
         ▼
┌──────────────────┐        ┌───────────────────────────────┐
│  PgStore upsert  │        │  docker run codegraph/        │
│  (nodes + non-   │───────▶│  phpstan-runner <repo_path>   │
│  call edges)     │        │                               │
└────────┬─────────┘        │  PHPStan (level 8) loads the  │
         │                  │  repo, Larastan adds Laravel  │
         │                  │  awareness, custom Rule walks │
         │                  │  every MethodCall /           │
         │                  │  StaticCall / FuncCall /      │
         │                  │  NewExpr and writes one JSONL │
         │                  │  record per call with the     │
         │                  │  resolved FQN.                │
         │                  └──────────────┬────────────────┘
         │                                 │
         │                                 ▼
         │                  ┌───────────────────────────────┐
         │                  │  /out/edges.jsonl (mounted)   │
         │                  └──────────────┬────────────────┘
         │                                 │
         ▼                                 ▼
┌─────────────────────────────────────────────────┐
│  Resolver loader (code_graph/resolver.py)       │
│  1. Truncate existing PHP CALLS / HANDLED_BY    │
│     edges for this repo.                        │
│  2. Stream JSONL, upsert edges + unresolved     │
│     nodes in batches.                           │
│  3. Verify HANDLED_BY targets exist; otherwise  │
│     emit unresolved::handler::<fqn>.            │
└─────────────────────────────────────────────────┘
```

### Why Docker

- PHPStan needs PHP 8.2+ and the target repo's Composer dependencies. Indexing is run on many developer machines and in CI — baking PHP + Composer + PHPStan + Larastan into a reproducible image eliminates "works on my laptop".
- The runner image is pinned (`codegraph/phpstan-runner:<tag>`) and versioned alongside this repo. Upgrades happen by bumping the tag in one place.
- Each run mounts the target repo read-only at `/repo` and an output directory read-write at `/out`. No network access inside the container.

### Why JSONL exchange

- Streaming: resolver can emit records as it walks; loader can consume without loading the whole file into memory (important for repos with 30k+ calls).
- Debuggable: the file is human-readable; a bad record is pinpointed by line number.
- Language-agnostic: if we ever re-use the runner from Go or another pipeline, the contract is stable.
- No RPC / socket complexity.

---

## 3. Components

### 3.1 PHPStan Rule — `CodeGraphCallRule`

- Location in the runner image: `/app/src/Rule/CodeGraphCallRule.php`.
- Implements `PHPStan\Rules\Rule<Node>` with `getNodeType() = PhpParser\Node::class` so it visits everything, then dispatches internally on:
  - `MethodCall` — `$obj->m()` → resolve type of `$obj` via `$scope->getType($node->var)`.
  - `StaticCall` — `Foo::m()` → resolved class from `$node->class`.
  - `New_` — `new Foo()` → constructor call; emit CALL to `Foo::__construct` when the class exists.
  - `FuncCall` — global function; skip built-ins.
  - `NullsafeMethodCall` — treat like `MethodCall`.

The Rule does not process Laravel `Route::...` calls — those are emitted as `CALLS` like any other static call (useful for tracing registration code) but route→handler wiring comes from `laravel_routes.py`, not from here.
- For each visited call, emit to stdout-wrapped JSONL (collected by the runner entrypoint) one record:
  ```json
  {
    "kind": "call",
    "caller_fqn": "<repo>::<rel_path>::<ClassName>::<methodName>",
    "callee_fqn": "<FQN>::<methodName>" | null,
    "callee_name": "methodName",
    "line": 137,
    "file": "<rel_path>",
    "reason": null | "mixed_type" | "union_type" | "closure" | "dynamic_name" | "unknown_class"
  }
  ```
- When `callee_fqn` is null, `reason` is populated. The loader turns this into an `unresolved::<callee_name>` node carrying `props.reason`.
- The rule does NOT emit PHPStan error messages — it returns `[]` always. It is a side-effecting pass that reuses PHPStan's traversal and type engine.

### 3.2 Runner entrypoint — `run-resolver.php`

- Loaded inside the Docker image as `/app/bin/run-resolver.php`.
- Reads `/repo` (the mounted repository), detects `composer.json`, runs `composer install --no-dev --prefer-dist --no-interaction` once per run into a volume-cached `/repo/vendor` IF vendor is missing (composer is bundled in the image).
- Writes a `/app/phpstan.codegraph.neon` config merging:
  - Larastan extension (`include: vendor/nunomaduro/larastan/extension.neon`).
  - `parameters.level: 8`.
  - `parameters.paths: [%rootDir%/../../../repo]` pointing at the mounted repo.
  - `rules: [CodeGraphCallRule]`.
- Invokes PHPStan programmatically: `vendor/bin/phpstan analyse -c phpstan.codegraph.neon --no-progress --error-format=json`.
- Captures the JSONL stream emitted by the rule (via a custom output writer — the rule pushes to a static buffer, the entrypoint flushes it to `/out/edges.jsonl` once analysis finishes).
- Also writes `/out/meta.json` with: runner image tag, PHPStan version, total files analyzed, elapsed seconds, resolution counts.
- Exit code:
  - `0` — success; output files present.
  - `1` — runner configuration error (bad mount, composer failure).
  - `2` — PHPStan crashed (OOM, parse error on target repo). Output files may be partial.

### 3.3 Python loader — `code_graph/resolver.py`

New module with:

- `class PhpstanRunner` — shells out to `docker run ...` with the correct mounts, parses `meta.json`, returns paths to `edges.jsonl` and `meta.json`. Configurable image tag via env var `CODEGRAPH_PHPSTAN_IMAGE`; default `codegraph/phpstan-runner:latest`.
- `class ResolverLoader`:
  - `async reset_repo(repo: str)` — `DELETE FROM edges WHERE rel_type IN ('CALLS','HANDLED_BY') AND from_fqn LIKE repo || '::%'`.
  - `async load_calls(repo: str, edges_jsonl: Path)` — streams the file, batches rows by 1000, upserts CALLS edges + `Unresolved` nodes for calls whose `callee_fqn` is null.
  - `async load_handlers(repo: str, handler_intents: list[HandlerIntent])` — consumes the handler-intent list produced during the tree-sitter pass (see 3.4). For each intent, looks up the target `Function` node by FQN; emits a real `HANDLED_BY` edge on hit, an `Unresolved` `unresolved::handler::<fqn>` node + edge on miss.
- `async def resolve_repo(repo: str, repo_path: Path, store: PgStore, handler_intents: list[HandlerIntent]) -> ResolveStats` — orchestrator: calls runner, resets, loads calls, loads handlers, returns counts.

### 3.4 Indexer integration

- `Indexer.index_repository(path, repo_name, incremental, resolve_types=False)` — add kwarg.
- When `resolve_types=True`:
  1. Run the tree-sitter pass as today, but:
     - Pass `skip_calls=True` to `parse_file` — no `CALLS` edges with `call::` placeholders.
     - `laravel_routes.extract_laravel_routes` stops emitting placeholder `HANDLED_BY` edges. Instead, for every route it finds with a resolved handler FQN, it appends a `HandlerIntent(endpoint_fqn, target_class_fqn, target_method, file_path, line)` to a per-repo accumulator returned alongside the normal nodes/edges.
     - Endpoint nodes, `File`, `Class`, `Function`, `DEFINES`, `HAS_METHOD`, `EXTENDS`, `IMPORTS` edges are emitted and committed exactly as today.
  2. After tree-sitter pass completes and non-call data is committed, invoke `resolver.resolve_repo(repo_name, path, self.store, handler_intents)`.
  3. Append resolver stats to the returned dict: `{"total_files": …, "calls_resolved": …, "calls_unresolved": …, "handlers_resolved": …, "handlers_unresolved": …}`.
- Default `resolve_types=False` keeps legacy behaviour for any callers that aren't ready. The MCP tool and CLI pass `True` by default for PHP repos.

### 3.5 Schema changes

- New label `Unresolved` (in addition to the existing catch-all `Unknown`) — distinct marker for "we tried, here's why we failed":
  ```
  node.label = 'Unresolved'
  node.fqn   = 'unresolved::<callee_name>'   (shared across call sites)
  node.props = { "reason": "mixed_type" | "union_type" | "closure" | ... }
  ```
  Multiple `CALLS` edges can point at the same `Unresolved` node for the same callee_name+reason pair. The loader deduplicates.
- Existing `Unknown` nodes (8 648 in the current graph) stay — they cover the non-PHP placeholder world (`type::Foo`, `import::...`). After the clean-up (section 2 "In scope"), most of those will disappear too.
- Indexes: add `CREATE INDEX ON edges (rel_type, from_fqn)` to keep the per-repo reset fast (the pattern `from_fqn LIKE repo::%` is already covered by `idx_edges_from`).

---

## 4. Data Flow (end-to-end, single repo)

1. **User / MCP** calls `index_repository("/path/to/service-application", resolve_types=True)`.
2. **Indexer (tree-sitter pass)**:
   - Walks the repo, parses every `.php` file with tree-sitter.
   - Emits: `File`, `Class`, `Function`, `Endpoint` nodes; `DEFINES`, `HAS_METHOD`, `EXTENDS`, `IMPORTS` edges.
   - Does NOT emit `CALLS` (skipped via `skip_calls=True`).
   - Does NOT emit `HANDLED_BY` placeholders; instead collects a list of `HandlerIntent` objects.
   - `PgStore.upsert_nodes / upsert_relationships` commits this in batches.
3. **Resolver**:
   - `PhpstanRunner.run(repo_path)`:
     - `docker run --rm -v /path/to/service-application:/repo:ro -v /tmp/codegraph-out-<uuid>:/out codegraph/phpstan-runner:<tag>`
     - Container: `composer install` (if needed) → `phpstan analyse` with `CodeGraphCallRule`.
     - Rule buffers call records; entrypoint flushes to `/out/edges.jsonl`.
     - Exit code → Python.
   - `ResolverLoader.reset_repo(repo_name)` — truncate existing CALLS + HANDLED_BY rows for this repo.
   - `ResolverLoader.load_calls(repo_name, edges_jsonl)`:
     - For each JSONL record (always `kind == "call"`):
       - If `callee_fqn` present: upsert `CALLS` edge from `caller_fqn` to `callee_fqn`. `props = {line, source: "phpstan"}`. Do NOT check existence of the target node — resolver trusts PHPStan.
       - If `callee_fqn == null`: upsert `Unresolved` node `unresolved::<callee_name>` with `props.reason`; upsert `CALLS` edge to it.
   - `ResolverLoader.load_handlers(repo_name, handler_intents)`:
     - For each `HandlerIntent`: look up a `Function` node whose fqn ends with `::<target_class_fqn>::<target_method>` (matching the repo's naming scheme). If found, upsert `HANDLED_BY` from `endpoint_fqn` to the function's fqn. If not found, upsert an `Unresolved` node `unresolved::handler::<target_class_fqn>::<target_method>` with `props.reason = "handler_target_missing"` and a `HANDLED_BY` edge to it.
4. **Stats** — loader returns counts; indexer merges them into the return value.

### JSONL format

One record per line. All records are calls — handler resolution is an in-process Python step, not part of the JSONL contract. Field order fixed for grep-ability:

```jsonl
{"kind":"call","caller_fqn":"service-application::app/.../FooController::store","callee_fqn":"App\\Services\\HoldDownPaymentService::execute","callee_name":"execute","line":45,"file":"app/.../FooController.php","reason":null}
{"kind":"call","caller_fqn":"…","callee_fqn":null,"callee_name":"doSomething","line":102,"file":"…","reason":"mixed_type"}
```

### HandlerIntent (in-memory, Python)

```python
@dataclass(frozen=True)
class HandlerIntent:
    endpoint_fqn: str      # e.g. "service-application::.../routes/api-merchant.php::endpoint::POST::applications/{id}/hold-down-payment"
    target_class_fqn: str  # e.g. "App\\Http\\Controllers\\ApiMerchant\\ApplicationController"
    target_method: str     # e.g. "holdDownPayment"
    file_path: str
    line: int
```

---

## 5. Error Handling

| Failure | Behaviour |
|---|---|
| Docker daemon not running | `PhpstanRunner.run` raises `RuntimeError("docker daemon unavailable — see docs/runner.md")`. Indexer aborts the repo, returns stats with `calls_resolved=0, error="no_docker"`. No partial write: the non-call tree-sitter data is already committed (that's fine; it matches `resolve_types=False`). |
| `composer install` fails inside runner | Exit code 1. Loader records `error="composer_install_failed"` and skips edge load. Non-call data stays. User is told to run composer locally or check network. |
| PHPStan OOM / crash | Exit code 2. If `edges.jsonl` exists with any records, load them and record `partial=true, crashed_after=<n>`. Otherwise skip with `error="phpstan_crashed"`. |
| JSONL malformed | Loader skips the bad line, increments `meta.bad_records`, continues. If `bad_records > 5% of total`, loader aborts and raises — likely a format drift. |
| `reset_repo` succeeds but `load` fails mid-way | The old edges are already gone. On retry, tree-sitter pass is re-run (it's fast) and resolver re-run. Partial repo state is acceptable between runs — we don't claim transactional per-repo resolve. |
| Target repo has no `composer.json` | Runner logs warning, proceeds without `composer install`. PHPStan may fail to find classes → higher unresolved rate. This is expected for non-Laravel PHP and acceptable. |
| Repo path not mounted read-only | Entrypoint enforces `:ro`; not configurable from Python. |

---

## 6. Testing Strategy

### Unit tests (Python)

- `tests/test_resolver_loader.py`:
  - Given a synthetic `edges.jsonl` with mixed kinds, asserts correct upsert calls into a mocked `PgStore`.
  - Given bad JSONL (trailing comma, wrong schema), asserts the 5% rule.
  - Given a record pointing at a non-existent handler, asserts `Unresolved` fallback.

### Integration tests (Python + real Postgres via testcontainers)

- `tests/integration/test_resolver_integration.py` (new):
  - Given a tiny fixture PHP project in `tests/fixtures/php_resolver_sample/` (1 controller, 1 service, 1 model, 1 route file), runs the full pipeline: tree-sitter pass → runner → loader.
  - Asserts: resolved CALL count, HANDLED_BY count, specific FQN endpoints exist.
- GWT structure throughout, split concerns per test, edge cases isolated (following the existing laravel_routes test convention).

### PHPStan Rule tests (PHP)

- Inside the runner image repo: `tests/Rule/CodeGraphCallRuleTest.php` — subclasses `PHPStan\Testing\RuleTestCase`, feeds small PHP snippets, asserts JSONL buffer content.

### Golden-sample contract test

- `tests/test_resolver_golden.py`:
  - Runs the runner once against `tests/fixtures/php_resolver_sample/`.
  - Diffs `/out/edges.jsonl` against a committed `tests/fixtures/php_resolver_sample.edges.jsonl.golden`.
  - Fails loudly on any drift — the format is a public contract.

### What we don't test

- PHPStan internals. Type inference correctness is PHPStan's concern.
- Docker on developer machines beyond "can we exec docker". CI has Docker-in-Docker.

---

## 7. Rollout

### Phase 1 — Build (this plan)

1. Delete non-PHP extractors, mappings, tests, fixtures.
2. Implement `CodeGraphCallRule` and publish `codegraph/phpstan-runner:0.1.0`.
3. Implement `resolver.py` and integrate into `Indexer`.
4. Add `resolve_types=True` to CLI and MCP `index_repository`. Default `False` for safety.

### Phase 2 — Validate on real repos

5. Manually run resolver on all 4 services. Verify:
   - Resolution rates hit targets (≥80% calls, ≥95% handlers).
   - `trace_endpoint("/applications/{id}/hold-down-payment", "POST")` returns a navigable chain.
   - Wall-clock time ≤ 5× baseline.

### Phase 3 — Default on

6. Flip `resolve_types` default to `True` for PHP repos.
7. Remove the `skip_calls` tree-sitter branch and the placeholder `call::` / `handler::` emission code entirely.
8. Update README with the new Docker requirement.

### Rollback

- If Phase 2 fails targets by >10pp, revert the default to `False` and keep the runner opt-in. Document the gap in a follow-up design.
- If `codegraph/phpstan-runner` image is unreachable in CI, indexer falls back to `resolve_types=False` and records `error="runner_unreachable"` — nothing crashes.

---

## 8. Metrics

Recorded per resolver run in `meta.json` and surfaced in indexer stats:

| Metric | Target | How |
|---|---:|---|
| `calls_resolved / calls_total` | ≥ 80% | Runner emits; loader aggregates. |
| `handlers_resolved / handlers_total` | ≥ 95% | Same. |
| `runner_wall_seconds` | ≤ 60s per 1k files | Runner entrypoint records. |
| `loader_wall_seconds` | ≤ 10s per 10k edges | Loader records. |
| `unresolved_by_reason` (histogram) | informational | Loader groups `props.reason`. |
| `bad_jsonl_records` | 0 | Loader; alerts if > 0. |

Metrics are logged to stdout and stored in a new small table `resolver_runs(repo, started_at, stats jsonb)` for trend comparison across re-indexes. (Table creation is part of the implementation plan.)

---

## Appendix A — Files to delete (non-PHP clean-up)

- `code_graph/languages.py` — keep only `php` entry in `EXTENSION_TO_LANGUAGE`, `LANGUAGE_MAPPINGS`, `ENDPOINT_PATTERNS`, `DB_MODEL_PATTERNS`. Delete all others.
- `code_graph/parser.py` — remove branches guarded by non-PHP language keys; keep the tree-sitter infrastructure.
- `tests/test_parser_*.py` (if any) targeting non-PHP.
- Any fixture files under `tests/fixtures/` for non-PHP languages.
- `README.md` — update supported-languages list.

## Appendix B — Open items deferred to follow-up designs

- **Candidate lists (layer 2)** — when PHPStan returns a union `Foo|Bar`, emit one `CALLS` edge per candidate with `props.candidate_rank`. Requires deciding semantics (does `find_callers` traverse all candidates? Just the top one?). Not blocking.
- **Incremental resolve** — per-file hash-based invalidation of the resolver output. Needed once PHP repos grow large enough that full re-analysis is too slow.
- **Cross-repo call detection** — Guzzle/HTTP client calls to known endpoints in other indexed repos. Becomes easier once within-repo resolution is solid.
