"""End-to-end integration tests for the PHPStan docker runner.

These tests actually invoke ``docker run`` against a tiny PHP fixture. They
are marked with ``@pytest.mark.docker`` (opt-in) and auto-skip when the
docker binary is unavailable or the runner image has not been built.

Skip instead of fail so the rest of the suite stays green on CI that doesn't
have a local docker daemon.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker


FIXTURE = """<?php
namespace App\\Tiny;

class Callee {
    public function go(): int { return 1; }
}

class Caller {
    public function handle(Callee $c): int {
        return $c->go();
    }
}
"""


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        subprocess.run(
            ["docker", "image", "inspect", "codegraph/phpstan-runner:latest"],
            capture_output=True, timeout=10, check=True,
        )
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _docker_available(), reason="docker or phpstan-runner image unavailable")
def test_runner_resolves_simple_method_call(tmp_path: Path):
    # Given: a tiny PHP file with a caller and a callee in the same file
    from code_graph.phpstan_runner import PhpStanRunner

    (tmp_path / "Tiny.php").write_text(FIXTURE)

    # When: the runner is executed against the fixture
    records = list(PhpStanRunner().run(tmp_path, "smoke"))

    # Then: the $c->go() call is resolved with a concrete `to` fqn
    resolved = [r for r in records
                if r.get("kind") == "call"
                and r.get("target_class", "").endswith("Callee")
                and r.get("name") == "go"]
    assert len(resolved) == 1
    assert resolved[0]["to"] == "smoke::Tiny.php::Callee::go"
    assert resolved[0]["from"] == "smoke::Tiny.php::Caller::handle"
