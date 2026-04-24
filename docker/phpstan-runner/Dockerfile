FROM composer:2.7 AS composer
FROM php:8.2-cli-alpine

RUN apk add --no-cache git unzip

COPY --from=composer /usr/bin/composer /usr/bin/composer

WORKDIR /runner

# Install PHPStan + Larastan at image build time so every analysis run reuses
# the same pinned versions. composer.lock makes reproducibility deterministic.
COPY composer.json composer.lock ./
RUN composer install --no-progress --no-interaction --prefer-dist --no-dev

# Ship the CodeGraph rule and config alongside PHPStan.
COPY phpstan.neon ./phpstan.neon
COPY src/ ./src/

# Analysis target is mounted at /src (read-only). CODEGRAPH_REPO prefixes the
# emitted FQNs so ResolverLoader.load_calls can match graph nodes by repo.
ENV CODEGRAPH_REPO=unknown \
    CODEGRAPH_OUTPUT=/tmp/codegraph.jsonl

VOLUME ["/src"]

# PHPStan writes its normal output to stderr; the Rule writes JSONL to the file
# pointed at by CODEGRAPH_OUTPUT. The entrypoint streams that file to stdout
# after analysis so the Python driver can consume it via `docker run`.
ENTRYPOINT ["/runner/entrypoint.sh"]

COPY entrypoint.sh /runner/entrypoint.sh
RUN chmod +x /runner/entrypoint.sh
