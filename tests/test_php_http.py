"""Tests for PHP cross-repo HTTP call extractor.

Closes Q6 by linking caller classes to target-repo Endpoint nodes via
CALLS_HTTP edges. Target repo comes from `local_services.<key>.domain`
config key; path comes from the first string arg of ->get/post/put/... call.

Detection shape (seen in all 4 Nasiya repos):

    Http::baseUrl(config('local_services.service_core.domain'))  // target
        ->acceptJson();
    $this->request()->get("clients/$id/is-suspicious")            // verb + path

Target FQN is `endpoint::<target_repo>::<METHOD>::<normalized_path>` —
same shape PR A emits for Laravel routes, so Neo4j MERGE collapses them
across repos when paths line up.

Scope cuts for MVP (recon 2026-04-21):
  - Dynamic config keys (e.g. `config($var)`) — skipped.
  - Unknown target keys (Mobi, Paymo, MyID…) — skipped.
  - Path concat with >1 variable slot — collapsed to a single `{}`.
"""
from __future__ import annotations

from code_graph.php_http import extract_php_http


REPO = "scoringprocess"
FILE = "app/HttpRepositories/Core/CoreHttpRepository.php"
OWNER_FQN = f"{REPO}::{FILE}::CoreHttpRepository"


def _run(php: str, owner: str | None = OWNER_FQN, repo: str = REPO, file: str = FILE):
    return extract_php_http(php.encode("utf-8"), file, repo, owner)


def _endpoints(nodes):
    return [n for n in nodes if n.label == "Endpoint"]


def _calls(rels):
    return [r for r in rels if r.rel_type == "CALLS_HTTP"]


# ── 1. Minimal GET — emit endpoint + CALLS_HTTP ─────────────────────────────

def test_single_get_emits_endpoint_and_calls_http():
    php = """<?php
class CoreHttpRepository {
    protected function request() {
        return Http::baseUrl(config('local_services.service_core.domain'));
    }
    public function suspicious(int $id): bool {
        return $this->request()->get("clients/$id/is-suspicious")->json();
    }
}
"""
    nodes, rels = _run(php)
    eps = _endpoints(nodes)
    calls = _calls(rels)
    assert len(eps) == 1
    assert eps[0].fqn == "endpoint::core::GET::clients/{}/is-suspicious"
    assert eps[0].properties["method"] == "GET"
    assert eps[0].properties["path"] == "clients/{}/is-suspicious"
    assert eps[0].repo == "core"
    assert len(calls) == 1
    assert calls[0].from_fqn == OWNER_FQN
    assert calls[0].to_fqn == eps[0].fqn
    assert calls[0].properties["method"] == "GET"


# ── 2. POST with literal path — no variable, no leading-slash noise ─────────

def test_post_with_literal_path():
    php = """<?php
class CoreHttpRepository {
    protected function request() {
        return Http::baseUrl(config('local_services.service_core.domain'));
    }
    public function rejectClient($dto) {
        return $this->request()->post('/reject-client', $dto->toArray())->json();
    }
}
"""
    nodes, rels = _run(php)
    eps = _endpoints(nodes)
    calls = _calls(rels)
    assert len(eps) == 1
    # Leading slash normalized away — matches how PR A stores route paths.
    assert eps[0].fqn == "endpoint::core::POST::reject-client"
    assert calls[0].properties["method"] == "POST"


# ── 3. Multiple verbs in one class → multiple edges, one per call ──────────

def test_multiple_calls_in_one_class():
    php = """<?php
class CoreHttpRepository {
    protected function request() {
        return Http::baseUrl(config('local_services.service_core.domain'));
    }
    public function a(int $id) { return $this->request()->get("clients/$id")->json(); }
    public function b($dto)     { return $this->request()->post('/reject-client', $dto)->json(); }
    public function c(int $id)  { return $this->request()->put("clients/$id/limit", [])->json(); }
}
"""
    nodes, rels = _run(php)
    eps = _endpoints(nodes)
    calls = _calls(rels)
    paths = sorted((e.properties["method"], e.properties["path"]) for e in eps)
    assert paths == [
        ("GET", "clients/{}"),
        ("POST", "reject-client"),
        ("PUT", "clients/{}/limit"),
    ]
    assert len(calls) == 3


# ── 4. Concatenation path: 'clients/' . $id → normalize to clients/{} ──────

def test_concat_path_normalized():
    php = """<?php
class ClientHttpRepository {
    private function baseRequest() {
        return Http::baseUrl(config('local_services.service_client.domain'));
    }
    public function getById(int $id) {
        return $this->baseRequest()->get('/clients/' . $id . '/passports')->json();
    }
}
"""
    nodes, rels = _run(php)
    eps = _endpoints(nodes)
    assert len(eps) == 1
    assert eps[0].properties["path"] == "clients/{}/passports"
    # `service_client` is the historical config key for service-core.
    assert eps[0].repo == "core"


# ── 5. Encapsed with {$var} syntax — same as $var ──────────────────────────

def test_curly_brace_interpolation():
    php = """<?php
class R {
    private function req() { return Http::baseUrl(config('local_services.service_core.domain')); }
    public function get($id) { return $this->req()->get("limits/{$id}/reduce-amount")->json(); }
}
"""
    nodes, _ = _run(php)
    assert _endpoints(nodes)[0].properties["path"] == "limits/{}/reduce-amount"


# ── 6. Unknown target (Mobi / Paymo / 3rd-party) — silently ignored ────────

def test_unknown_target_is_skipped():
    php = """<?php
class MobiRepo {
    private function req() { return Http::baseUrl(config('local_services.mobi.domain')); }
    public function ping() { return $this->req()->get('/health')->json(); }
}
"""
    nodes, rels = _run(php)
    assert _endpoints(nodes) == []
    assert _calls(rels) == []


# ── 7. No Http::baseUrl in file → cheap pre-filter exits early ─────────────

def test_no_http_base_url_means_no_output():
    php = """<?php
class PlainService {
    public function add(int $a, int $b) { return $a + $b; }
}
"""
    nodes, rels = _run(php)
    assert nodes == []
    assert rels == []


# ── 8. No owner class → CALLS_HTTP from file-level FQN ─────────────────────

def test_no_owner_falls_back_to_file_fqn():
    php = """<?php
$client = Http::baseUrl(config('local_services.service_core.domain'))
    ->get('/clients/1/is-suspicious')
    ->json();
"""
    _, rels = _run(php, owner=None)
    calls = _calls(rels)
    assert len(calls) == 1
    assert calls[0].from_fqn == f"{REPO}::{FILE}"


# ── 9. Cross-repo FQN matches PR A route shape — MERGE-friendly ────────────

def test_endpoint_fqn_matches_pr_a_route_shape():
    # PR A stores Laravel routes as `endpoint::<repo>::<METHOD>::<path>`.
    # PR C must emit the exact same shape so Neo4j MERGE collapses them.
    php = """<?php
class R {
    private function req() { return Http::baseUrl(config('local_services.service_credit.domain')); }
    public function foo() { return $this->req()->get('/credits')->json(); }
}
"""
    nodes, _ = _run(php)
    fqn = _endpoints(nodes)[0].fqn
    # Matches what PR A emits for `Route::get('credits', ...)` in service-credit.
    assert fqn == "endpoint::credit::GET::credits"


# ── 10. Dedup: same verb+path twice in file → one Endpoint, one edge ───────

def test_duplicate_call_dedups_by_fqn():
    php = """<?php
class R {
    private function req() { return Http::baseUrl(config('local_services.service_core.domain')); }
    public function a(int $id) { return $this->req()->get("clients/$id")->json(); }
    public function b(int $id) { return $this->req()->get("clients/$id")->json(); }
}
"""
    nodes, rels = _run(php)
    eps = _endpoints(nodes)
    calls = _calls(rels)
    # One FQN, extractor emits dedup-friendly output.
    assert len({e.fqn for e in eps}) == 1
    assert len({(r.from_fqn, r.to_fqn) for r in calls}) == 1
