# phpstan-runner

PHPStan + Larastan image with the `CodeGraphCallRule` wired in. Emits one JSONL
record per call expression to the path in `CODEGRAPH_OUTPUT`, then streams that
file to stdout so the Python driver can consume it.

## Build

```bash
docker build -t codegraph/phpstan-runner:latest docker/phpstan-runner/
```

(On first build composer resolves PHPStan + Larastan; `composer.lock` is
generated then. Commit it to pin the versions.)

## Run against a repo

```bash
docker run --rm \
    -v /path/to/laravel-repo:/src:ro \
    -e CODEGRAPH_REPO=service-application \
    codegraph/phpstan-runner:latest \
    > calls.jsonl
```

## JSONL schema

One record per call expression. Shape:

```json
{"from": "<repo>::<file>::<Class>::<method>", "to": "<repo>::<file>::<TargetClass>::<method>", "kind": "call", "line": 42, "name": "foo", "target_class": "App\\Foo\\Bar"}
{"from": "...", "reason": "mixed_type", "name": "doSomething", "line": 42}
```

`reason` values: `mixed_type`, `union_type`, `closure`, `unknown_class`,
`dynamic_name`.

## Local composer install (for IDE tooling, not runtime)

```bash
cd docker/phpstan-runner
composer install
```
