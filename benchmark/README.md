# Benchmark — Neo4j vs Postgres

Минимальный бенч для решения по стеку CodeGraph v2. 1 репо, 4 запроса, обе БД.

## Запуск

```bash
cd /Users/marufsaidov/NasiyaWorkspace/tools/CodeGraph-bench

# 1. Поднять обе БД (Neo4j на :17687, Postgres на :15432 — не конфликтуют с боевыми)
docker compose -f benchmark/docker-compose.yml up -d

# 2. Установить deps
uv sync

# 3. Прогнать на одном репо (service-application — достаточно репрезентативный)
uv run benchmark/bench.py ~/NasiyaWorkspace/Domains/CoreSubspace/alifnasiya.backend.service-application

# 4. Повторно прогнать только запросы (без reload)
uv run benchmark/bench.py <any-path> --skip-load

# 5. Сырые замеры → benchmark/results.json
# 6. Погасить БД
docker compose -f benchmark/docker-compose.yml down -v
```

## Что замеряется

1. **Load time** — parse + заливка в каждую БД. Postgres через `COPY`, Neo4j через UNWIND MERGE с `:Node` super-label + fqn index.
2. **4 запроса × 100 прогонов × 2 backend**:
   - Q1 агрегация вызовов по репо
   - Q2 аггрегация endpoints по HTTP методу
   - Q3 path 1..5 hops по `CALLS` — традиционный sweet spot Neo4j
   - Q4 fuzzy search по имени — типичная dev-навигация

Метрики: p50/p95/p99/min/max по каждому запросу.

## Чего НЕТ (осознанно)

- **Semantic search / embeddings** — у Neo4j нет pgvector-аналога, ответ известен без замера. Argument by existence.
- **Incremental test** — экстраполируется линейно из full load.
- **3 репо** — 1 большого репо достаточно для характера нагрузки. Расширяем только если close call.
- **separate `questions.md`** — вопросы как константы в `bench.py`.
- **CLI подкоманды** — `bench.py` читается сверху вниз, без диспатча.

## Файлы

```
benchmark/
├── README.md              ← вот этот файл
├── docker-compose.yml     ← neo4j:17687 + postgres:15432
├── bench.py               ← parse → load обе → 4 query × 100 runs → print
└── results.json           ← генерируется после прогона
```

Плюс `results/RESULTS.md` — **артефакт**, пишется руками по итогам из `results.json`.

## Интерпретация

| Победа Postgres | Победа Neo4j |
|---|---|
| Load time быстрее в 3×+ | Q3 (path) быстрее в 3×+ на глубине 5 |
| p95 ниже на Q1/Q2/Q4 | Load time сопоставим |
| RAM меньше в 5×+ | Cypher для доменных запросов короче и понятнее |

Если Postgres выигрывает на Q1/Q2/Q4 и лишь проигрывает 2-3× на Q3 — выбираем Postgres (path queries 5-8 hops = 5% реального use case).

Если Neo4j выигрывает на Q3 в 10×+ и сопоставим на остальных — обсуждаем.
