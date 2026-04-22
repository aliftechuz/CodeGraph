# Demo Questions Catalog

Ready-to-paste questions for Claude Desktop + the CodeGraph MCP. Grouped
by persona. Each question has a **hint Cypher** — not the answer, but
the shape of the query the MCP should run. Paste the question verbatim;
if the MCP misfires, paste the hint Cypher as a follow-up.

Last validated against the graph: scoringprocess, core, credit, application.

---

## For Product Managers

### Q1. "How are clients checked during scoring today?"

Traces the flow from the scoring service to any endpoint it calls on
other repos. Shows what data scoring pulls.

```cypher
MATCH (c:Class)-[:CALLS_HTTP]->(e:Endpoint)
WHERE c.fqn STARTS WITH 'scoringprocess::'
  AND coalesce(e.placeholder, false) = false
RETURN c.fqn AS caller, e.repo AS target_repo, e.http_method AS method,
       e.path AS endpoint, e.controller_class AS handler
ORDER BY target_repo, endpoint;
```

### Q2. "What happens if a client applies for a second loan before closing the first?"

Finds the endpoint that handles new applications and traces outbound
calls. Follow with: "show me the handler class and its methods."

```cypher
MATCH (e:Endpoint {repo: 'application', http_method: 'POST'})
WHERE e.path CONTAINS 'applications' OR e.path CONTAINS 'new'
RETURN e.path, e.controller_class, e.controller_method, e.middleware;
```

### Q3. "Which fields are validated when creating an application?"

Currently requires following controller class → request DTO. The graph
points at the handler, then read the Request file directly.

```cypher
MATCH (e:Endpoint {repo: 'application'})
WHERE e.http_method = 'POST'
  AND (e.path CONTAINS 'applications' OR e.path CONTAINS 'credits')
RETURN e.path, e.controller_class, e.controller_method;
// Then open the Request class named in `controller_method` argument.
```

*Gap:* S3.3 will surface DTO + validation rules as graph nodes.

### Q4. "How does 'client with card' flow differ from 'without card'?"

Two endpoints, different middleware/controllers — surface them side by side.

```cypher
MATCH (e:Endpoint)
WHERE e.path CONTAINS 'card' OR e.path CONTAINS 'without-card'
RETURN e.repo, e.http_method, e.path, e.controller_class, e.middleware
ORDER BY e.repo, e.path;
```

### Q5. "Which services react when a new application is approved?"

Kafka subscribers of the approval event.

```cypher
MATCH (e:Event)
WHERE e.topic CONTAINS 'application'
OPTIONAL MATCH (pub)-[:PUBLISHES]->(e)
OPTIONAL MATCH (sub)-[:SUBSCRIBES_TO]->(e)
RETURN e.topic, collect(DISTINCT pub.fqn)[..5] AS publishers,
       collect(DISTINCT sub.fqn)[..5] AS subscribers;
```

---

## For Project Managers

### Q6. "Which services depend on Scoring? If we freeze it for 2 days, what breaks?"

Reverse dependency map: who calls scoringprocess and how much.

```cypher
MATCH (c:Class)-[:CALLS_HTTP]->(e:Endpoint {repo: 'scoringprocess'})
WHERE coalesce(e.placeholder,false) = false
RETURN c.fqn AS caller,
       count(DISTINCT e) AS distinct_endpoints,
       collect(DISTINCT e.path)[..5] AS sample_paths
ORDER BY distinct_endpoints DESC;
// Also check Kafka:
MATCH (c)-[:SUBSCRIBES_TO]->(e:Event)<-[:PUBLISHES]-(pub)
WHERE pub.fqn STARTS WITH 'scoringprocess::'
RETURN DISTINCT c.fqn AS consumer, e.topic AS topic;
```

### Q7. "Where are interest rates hardcoded? What changes if we raise them?"

Grep for rate-like constants. Graph doesn't store literal values yet —
use `search_code` MCP tool for class names, then inspect files.

```cypher
// Find classes with 'Rate' or 'Percent' in name — start points.
MATCH (c:Class)
WHERE c.name =~ '(?i).*(rate|percent|interest).*'
RETURN c.fqn, c.file_path;
```

### Q8. "Which Kafka topics does service-application emit?"

Dependency contract: topics the application owns.

```cypher
MATCH (source)-[:PUBLISHES]->(e:Event)
WHERE source.fqn STARTS WITH 'application::'
RETURN e.topic AS topic, count(DISTINCT source) AS producers;
```

### Q9. "How many endpoints does each repo expose? Who's the biggest?"

Surface area per repo — useful for sprint scoping.

```cypher
MATCH (e:Endpoint)
WHERE coalesce(e.placeholder,false) = false
RETURN e.repo AS repo, count(e) AS endpoints
ORDER BY endpoints DESC;
```

### Q10. "If I'm adding a new field to Client, who reads it?"

Classes that call the core `/clients/*` endpoints.

```cypher
MATCH (caller)-[:CALLS_HTTP]->(e:Endpoint {repo: 'core'})
WHERE e.path STARTS WITH 'service-client/clients' OR e.path STARTS WITH 'clients'
RETURN caller.fqn, e.http_method, e.path
ORDER BY caller.fqn;
```

---

## For CEO / Top Management

### Q11. "Walk me through how a credit application is approved — application to disbursement."

Flow narrative: list endpoints along the happy path. Model does the
narrative from the hit list.

```cypher
// Step 1 — application created in service-application
MATCH (e:Endpoint {repo: 'application', http_method: 'POST'})
WHERE e.path CONTAINS 'applications' AND NOT e.path CONTAINS 'admin'
RETURN e.path, e.controller_class LIMIT 3;

// Step 2 — scoring called from application
MATCH (c)-[:CALLS_HTTP]->(e:Endpoint {repo: 'scoringprocess'})
WHERE c.fqn STARTS WITH 'application::'
RETURN e.path, e.controller_class LIMIT 5;

// Step 3 — disbursement event
MATCH ()-[:PUBLISHES]->(e:Event)
WHERE e.topic CONTAINS 'approv' OR e.topic CONTAINS 'disburs'
RETURN e.topic;
```

### Q12. "How many integration points exist between our services?"

High-level density: total cross-repo edges across HTTP and Kafka.

```cypher
MATCH ()-[r:CALLS_HTTP]->(e:Endpoint)
WHERE coalesce(e.placeholder,false)=false
WITH count(r) AS http_edges
MATCH ()-[p:PUBLISHES]->(e:Event)<-[s:SUBSCRIBES_TO]-()
RETURN http_edges, count(DISTINCT e) AS shared_topics;
```

### Q13. "Which part of the system would hurt the most if it went down?"

Fan-in ranking — what has the most callers.

```cypher
MATCH (caller)-[:CALLS_HTTP]->(e:Endpoint)
WHERE coalesce(e.placeholder,false) = false
RETURN e.repo AS service, count(DISTINCT caller) AS distinct_callers
ORDER BY distinct_callers DESC;
```

### Q14. "Are we truly microservices, or a distributed monolith?"

Synchronous coupling (HTTP) vs asynchronous (Kafka). Ratio tells the
story. Aim: Kafka-heavy for decoupling.

```cypher
MATCH ()-[r:CALLS_HTTP]->(e:Endpoint)
WHERE coalesce(e.placeholder,false)=false
WITH count(r) AS sync_calls
MATCH ()-[p:PUBLISHES]->()
WITH sync_calls, count(p) AS async_publishes
RETURN sync_calls, async_publishes,
       toFloat(async_publishes) / (sync_calls + async_publishes) AS async_ratio;
```

### Q15. "Show me the map of cross-service calls — one picture, all repos."

Full adjacency view — Claude draws it as a table or Mermaid diagram.

```cypher
MATCH (c)-[:CALLS_HTTP]->(e:Endpoint)
WHERE coalesce(e.placeholder,false) = false
  AND c.fqn CONTAINS '::'
WITH split(c.fqn, '::')[0] AS from_repo, e.repo AS to_repo, count(*) AS n
RETURN from_repo, to_repo, n
ORDER BY n DESC;
```

---

## When the answer looks wrong

1. Run **Data Quality Checks** in [README.md](../README.md#data-quality-checks). If coverage is low for the repo in question, re-index.
2. Check reindex log for `no_target` (missing target repo) or `ambiguous` (suffix collision).
3. If `unrecognized helper` appears for your HttpRepository class — add the alias to `HTTP_HELPER_NAMES` in `code_graph/php_http.py`.
4. If the endpoint is missing entirely — the Laravel route extractor may need a new pattern. File an issue with the route source.
