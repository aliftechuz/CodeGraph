"""Python driver for the ``codegraph/phpstan-runner`` Docker image.

The image analyses a PHP repo with PHPStan + the ``CodeGraphCallRule`` and
streams JSONL records to stdout — one per visited call expression. This
module wraps ``docker run`` so the indexer can consume those records without
shelling out by hand.

Separation of concerns:

* :meth:`PhpStanRunner._build_command` — constructs the ``docker run`` argv
  (pure, easy to unit-test).
* :meth:`PhpStanRunner.parse_stream`    — static parser turning stdout into
  dict records (pure, easy to unit-test).
* :meth:`PhpStanRunner.run`             — orchestrator that runs the image
  and returns an iterator of records (covered by an opt-in e2e test).
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Iterator
from pathlib import Path

log = logging.getLogger("code_graph.phpstan_runner")


DEFAULT_IMAGE = "codegraph/phpstan-runner:latest"


class PhpStanRunner:
    """Runs the PHPStan Docker image against a repo and yields JSONL records."""

    def __init__(
        self,
        image: str = DEFAULT_IMAGE,
        docker_binary: str = "docker",
        timeout_seconds: int = 900,
    ):
        self.image = image
        self.docker_binary = docker_binary
        self.timeout_seconds = timeout_seconds

    def _build_command(self, repo_path: Path, repo: str) -> list[str]:
        """Build the ``docker run`` argv list for this (repo_path, repo) pair."""
        return [
            self.docker_binary,
            "run",
            "--rm",
            "-v",
            f"{repo_path}:/src:ro",
            "-e",
            f"CODEGRAPH_REPO={repo}",
            self.image,
        ]

    @staticmethod
    def parse_stream(stdout: str) -> Iterator[dict]:
        """Yield one dict per valid JSONL row; skip blanks and malformed lines."""
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                log.warning("Skipping malformed JSONL line: %.120s", line)
                continue

    def run(self, repo_path: Path, repo: str) -> Iterator[dict]:
        """Invoke ``docker run`` and stream parsed records back to the caller.

        Blocks until the container exits. Stdout is fully captured before
        parsing — PHPStan output is bounded by the repo size and typically
        measured in megabytes, so streaming isn't worth the complexity yet.
        """
        cmd = self._build_command(repo_path, repo)
        log.info("Running PHPStan runner: %s", " ".join(cmd))
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=self.timeout_seconds,
        )
        if result.returncode != 0:
            log.warning(
                "phpstan-runner exited with code %d (stderr tail: %s)",
                result.returncode, result.stderr[-500:],
            )
        yield from self.parse_stream(result.stdout)
