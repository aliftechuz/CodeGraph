"""Unit tests for ``code_graph.phpstan_runner.PhpStanRunner``.

Two distinct surfaces:

* ``_build_command`` — pure function, exercised with plain assertions.
* ``parse_stream``   — static JSONL parser, exercised with sample streams.

End-to-end tests that actually invoke docker live in
``tests/integration/test_phpstan_runner_docker.py`` and are marked so they can
be opted out of when Docker is unavailable.
"""

from __future__ import annotations

from pathlib import Path


def test_build_command_mounts_repo_readonly_and_sets_repo_env():
    # Given: a runner constructed with default image + explicit repo path
    from code_graph.phpstan_runner import PhpStanRunner

    runner = PhpStanRunner(image="codegraph/phpstan-runner:latest")

    # When: the docker command is built for a concrete repo
    cmd = runner._build_command(Path("/abs/repos/service-application"), "service-application")

    # Then: it pins --rm, bind-mounts :ro, passes CODEGRAPH_REPO, ends with image
    assert cmd[0] == "docker"
    assert cmd[1:3] == ["run", "--rm"]
    assert "-v" in cmd
    assert "/abs/repos/service-application:/src:ro" in cmd
    assert "-e" in cmd
    assert "CODEGRAPH_REPO=service-application" in cmd
    assert cmd[-1] == "codegraph/phpstan-runner:latest"


def test_build_command_honors_custom_docker_binary():
    # Given: a runner configured with a custom docker binary path
    from code_graph.phpstan_runner import PhpStanRunner

    runner = PhpStanRunner(docker_binary="/usr/local/bin/podman")

    # When: the command is built
    cmd = runner._build_command(Path("/tmp/r"), "r")

    # Then: the first token is the custom binary
    assert cmd[0] == "/usr/local/bin/podman"


def test_parse_stream_yields_only_valid_jsonl_rows():
    # Given: a mixed stdout blob — valid JSONL, blanks, and a garbled line
    from code_graph.phpstan_runner import PhpStanRunner

    stdout = "\n".join([
        '{"from":"r::a.php::A::m","to":"r::b.php::B::n","kind":"call","line":3}',
        "",
        "not-json",
        '{"from":"r::a.php::A::m","reason":"mixed_type","line":7}',
    ])

    # When: parse_stream is invoked
    records = list(PhpStanRunner.parse_stream(stdout))

    # Then: blanks and garbled lines are dropped; valid rows come through in order
    assert len(records) == 2
    assert records[0]["kind"] == "call"
    assert records[1]["reason"] == "mixed_type"


def test_parse_stream_handles_empty_input():
    # Given / When: empty stdout
    from code_graph.phpstan_runner import PhpStanRunner

    records = list(PhpStanRunner.parse_stream(""))

    # Then: no rows — nothing to yield, no error
    assert records == []
