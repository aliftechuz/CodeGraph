#!/bin/sh
set -eu

# Reset the JSONL file so each run starts clean. The rule appends to it as it
# visits calls.
: > "${CODEGRAPH_OUTPUT}"

# Pick the Laravel-aware profile only if the target tree looks like Laravel.
# Larastan's bootstrap touches LARAVEL_VERSION so running it against a plain
# PHP project crashes — hence the feature-detection.
CONFIG=/runner/phpstan.neon
if [ -f /src/bootstrap/app.php ] && [ -f /src/vendor/autoload.php ]; then
    CONFIG=/runner/phpstan-laravel.neon
fi

# Run PHPStan — its own output goes to stderr; the rule writes JSONL to the
# output file above. We ignore the exit status because PHPStan exits non-zero
# on "errors found", but we've neutralized all errors in phpstan.neon. The
# only thing we care about is the JSONL side-effect.
php -d memory_limit=-1 vendor/bin/phpstan analyse \
    --no-progress --error-format=raw \
    --configuration "${CONFIG}" >&2 || true

# Stream the collected records to stdout for the Python driver.
cat "${CODEGRAPH_OUTPUT}"
