"""Tests for PHP Kafka (Junges/Kafka) pub/sub extractor.

Covers patterns seen in 4 Nasiya repos:
  - Producer: Kafka::publishOn('topic') chain ending in ->send()
  - Consumer: Kafka::createConsumer()->subscribe('topic') chain
  - Junges\\Kafka import guard against Centrifugo/Redis ->subscribe collisions
  - Cross-repo FQN merge via event::<topic>

AST-based — no regex. Delegates to tree-sitter-php, same stack as PR A.
"""
from __future__ import annotations

from code_graph.php_kafka import extract_php_kafka


REPO = "testrepo"
FILE = "app/Foo.php"
OWNER_FQN = "testrepo::app/Foo.php::Foo"


def _run(php: str, owner: str | None = OWNER_FQN):
    return extract_php_kafka(php.encode("utf-8"), FILE, REPO, owner)


def _events(nodes):
    return [n for n in nodes if n.label == "Event"]


def _rels_by_type(rels, t):
    return [r for r in rels if r.rel_type == t]


# ── 1. Single producer emits one Event + PUBLISHES ──────────────────────────

def test_single_producer_emits_event_and_publishes():
    php = """<?php
use Junges\\Kafka\\Facades\\Kafka;

class Foo {
    public function handle() {
        Kafka::publishOn('applications-stream')->withBodyKey('id', 1)->send();
    }
}
"""
    nodes, rels = _run(php)
    events = _events(nodes)
    pubs = _rels_by_type(rels, "PUBLISHES")
    assert len(events) == 1
    assert events[0].fqn == "event::applications-stream"
    assert events[0].name == "applications-stream"
    assert events[0].properties["transport"] == "kafka"
    assert len(pubs) == 1
    assert pubs[0].from_fqn == OWNER_FQN
    assert pubs[0].to_fqn == "event::applications-stream"


# ── 2. Two different topics in one file → 2 events, 2 PUBLISHES ─────────────

def test_two_producers_emit_two_events():
    php = """<?php
use Junges\\Kafka\\Facades\\Kafka;

class Foo {
    public function a() { Kafka::publishOn('topic-a')->send(); }
    public function b() { Kafka::publishOn('topic-b')->send(); }
}
"""
    nodes, rels = _run(php)
    events = {e.name for e in _events(nodes)}
    assert events == {"topic-a", "topic-b"}
    assert len(_rels_by_type(rels, "PUBLISHES")) == 2


# ── 3. Same topic twice → dedup via FQN (Neo4j MERGE), 1 PUBLISHES ──────────

def test_duplicate_producer_dedups_by_fqn():
    php = """<?php
use Junges\\Kafka\\Facades\\Kafka;

class Foo {
    public function a() { Kafka::publishOn('dup')->send(); }
    public function b() { Kafka::publishOn('dup')->send(); }
}
"""
    nodes, rels = _run(php)
    events = _events(nodes)
    # Same FQN, dedup guaranteed by extractor (MERGE-friendly output).
    fqns = {e.fqn for e in events}
    assert fqns == {"event::dup"}
    pubs = _rels_by_type(rels, "PUBLISHES")
    assert len({(r.from_fqn, r.to_fqn) for r in pubs}) == 1


# ── 4. Consumer with Junges\\Kafka import → 1 Event + 1 SUBSCRIBES_TO ───────

def test_consumer_with_kafka_import_emits_subscribes_to():
    php = """<?php
use Junges\\Kafka\\Facades\\Kafka;

class ClientStreamingConsumer {
    public function handle() {
        $c = Kafka::createConsumer()->subscribe('clients-stream')->withHandler(fn() => null)->build();
        $c->consume();
    }
}
"""
    nodes, rels = _run(php)
    events = _events(nodes)
    subs = _rels_by_type(rels, "SUBSCRIBES_TO")
    assert len(events) == 1
    assert events[0].fqn == "event::clients-stream"
    assert len(subs) == 1
    assert subs[0].to_fqn == "event::clients-stream"


# ── 5. ->subscribe WITHOUT Junges\\Kafka import → nothing (guard) ───────────

def test_subscribe_without_kafka_import_is_ignored():
    php = """<?php
// No Junges Kafka import - Centrifugo/Redis subscribe must not match.
class X {
    public function run() {
        $centrifugo->subscribe('some-channel');
    }
}
"""
    nodes, rels = _run(php)
    assert _events(nodes) == []
    assert _rels_by_type(rels, "SUBSCRIBES_TO") == []


# ── 6. Producer + consumer same file → 2 Events, 1 PUBLISHES, 1 SUBSCRIBES ──

def test_producer_and_consumer_in_one_file():
    php = """<?php
use Junges\\Kafka\\Facades\\Kafka;

class Mix {
    public function pub() { Kafka::publishOn('out-topic')->send(); }
    public function sub() {
        $c = Kafka::createConsumer()->subscribe('in-topic')->build();
    }
}
"""
    nodes, rels = _run(php)
    events = {e.name for e in _events(nodes)}
    assert events == {"out-topic", "in-topic"}
    assert len(_rels_by_type(rels, "PUBLISHES")) == 1
    assert len(_rels_by_type(rels, "SUBSCRIBES_TO")) == 1


# ── 7. Kafka::fake() in tests → no publish, no subscribe ────────────────────

def test_kafka_fake_does_not_emit():
    php = """<?php
use Junges\\Kafka\\Facades\\Kafka;

class FooTest {
    public function setUp() { Kafka::fake(); }
}
"""
    nodes, rels = _run(php)
    assert _events(nodes) == []
    assert _rels_by_type(rels, "PUBLISHES") == []
    assert _rels_by_type(rels, "SUBSCRIBES_TO") == []


# ── 8. No owner FQN → falls back to file FQN as publisher ───────────────────

def test_no_owner_fqn_falls_back_to_file():
    php = """<?php
use Junges\\Kafka\\Facades\\Kafka;
Kafka::publishOn('bare-topic')->send();
"""
    nodes, rels = _run(php, owner=None)
    pubs = _rels_by_type(rels, "PUBLISHES")
    assert len(pubs) == 1
    assert pubs[0].from_fqn == f"{REPO}::{FILE}"


# ── 9. Non-literal topic arg → skipped silently (not blocking) ──────────────

def test_non_literal_topic_is_skipped():
    php = """<?php
use Junges\\Kafka\\Facades\\Kafka;
class X { public function run($topic) { Kafka::publishOn($topic)->send(); } }
"""
    nodes, rels = _run(php)
    # Variable topic — acceptable to skip; Nasiya recon: 0 occurrences.
    assert _events(nodes) == []
    assert _rels_by_type(rels, "PUBLISHES") == []


# ── 10. Cross-repo FQN stability — event::<topic> is repo-agnostic ──────────

def test_event_fqn_is_cross_repo_stable():
    # Simulate same topic appearing in two repos; FQN must collapse.
    src_app = """<?php
use Junges\\Kafka\\Facades\\Kafka;
Kafka::publishOn('shared')->send();
"""
    src_core = """<?php
use Junges\\Kafka\\Facades\\Kafka;
$c = Kafka::createConsumer()->subscribe('shared')->build();
"""
    n1, _ = extract_php_kafka(src_app.encode(), "app.php", "application", None)
    n2, _ = extract_php_kafka(src_core.encode(), "core.php", "core", None)
    fqn1 = next(n.fqn for n in n1 if n.label == "Event")
    fqn2 = next(n.fqn for n in n2 if n.label == "Event")
    assert fqn1 == fqn2 == "event::shared"
