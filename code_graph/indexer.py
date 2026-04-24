"""Orchestrator: walk repo → parse → store in Postgres."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

from .languages import EXTENSION_TO_LANGUAGE, SKIP_DIRS
from .pg_store import PgStore
from .parser import FileParseResult, content_hash, parse_file, detect_language
from .phpstan_runner import PhpStanRunner
from .resolver import ResolverLoader
from .schema import CodeNode, CodeRelationship, HandlerIntent

log = logging.getLogger("code_graph.indexer")


class Indexer:
    """Walk a repository, parse source files, and store the graph in Postgres."""

    def __init__(self, store: PgStore, max_concurrency: int = 8):
        self._store = store
        self._sem = asyncio.Semaphore(max_concurrency)

    async def index_repository(
        self,
        repo_path: str,
        repo_name: str | None = None,
        incremental: bool = True,
        resolve_types: bool = False,
    ) -> dict:
        """Index all source files in a repository.

        Args:
            repo_path: Absolute path to the repository root.
            repo_name: Human-readable repo name. Defaults to directory name.
            incremental: If True, skip files whose content hash hasn't changed.
            resolve_types: If True, skip tree-sitter call extraction and collect
                HandlerIntent records for a downstream PHPStan-based resolver
                pass. The caller is responsible for running the resolver.

        Returns:
            Summary dict with counts.
        """
        repo_root = Path(repo_path).resolve()
        if not repo_root.is_dir():
            raise ValueError(f"Not a directory: {repo_root}")

        repo = repo_name or repo_root.name
        t0 = time.monotonic()

        # Collect existing content hashes for incremental mode
        existing_hashes: dict[str, str] = {}
        if incremental:
            try:
                records = await self._store.query(
                    "MATCH (f:File {repo: $repo}) RETURN f.file_path AS path, f.content_hash AS hash",
                    {"repo": repo},
                )
                existing_hashes = {r["path"]: r["hash"] for r in records if r.get("hash")}
            except Exception:
                log.warning("Could not fetch existing hashes — doing full index")

        # Walk the repo
        source_files = list(self._collect_files(repo_root))
        log.info("Found %d source files in %s", len(source_files), repo)

        # Create Repository node
        repo_node = CodeNode(
            fqn=f"repo::{repo}",
            name=repo,
            label="Repository",
            repo=repo,
            properties={"url": str(repo_root)},
        )
        await self._store.upsert_nodes([repo_node])

        # Parse and store
        stats = {"total_files": len(source_files), "indexed": 0, "skipped": 0, "errors": 0}
        handler_intents: list[HandlerIntent] = []
        tasks = []
        for fpath in source_files:
            rel_path = str(fpath.relative_to(repo_root))
            tasks.append(self._index_file(
                fpath, rel_path, repo, existing_hashes, stats,
                resolve_types=resolve_types,
                handler_intents=handler_intents,
            ))

        await asyncio.gather(*tasks)

        if resolve_types:
            await self._run_resolver_pass(repo_root, repo, handler_intents, stats)

        elapsed = time.monotonic() - t0
        stats["elapsed_seconds"] = round(elapsed, 2)
        log.info(
            "Indexed %s: %d files in %.1fs (%d skipped, %d errors)",
            repo, stats["indexed"], elapsed, stats["skipped"], stats["errors"],
        )
        return stats

    async def _run_resolver_pass(
        self,
        repo_root: Path,
        repo: str,
        handler_intents: list[HandlerIntent],
        stats: dict,
    ) -> None:
        """Run PHPStan + resolver loader after tree-sitter indexing is done."""
        loader = ResolverLoader(self._store)
        await loader.reset_repo(repo)

        runner = PhpStanRunner()
        records = list(runner.run(repo_root, repo))
        await loader.load_calls(repo, records)
        await loader.load_handlers(repo, handler_intents)

        stats["phpstan_records"] = len(records)
        stats["handler_intents"] = len(handler_intents)

    async def _index_file(
        self,
        fpath: Path,
        rel_path: str,
        repo: str,
        existing_hashes: dict[str, str],
        stats: dict,
        *,
        resolve_types: bool = False,
        handler_intents: list[HandlerIntent] | None = None,
    ):
        async with self._sem:
            try:
                lang = detect_language(str(fpath))
                if lang is None:
                    stats["skipped"] += 1
                    return

                source = fpath.read_bytes()

                # Incremental check
                h = content_hash(source)
                if existing_hashes.get(rel_path) == h:
                    stats["skipped"] += 1
                    return

                result = parse_file(
                    str(fpath), repo, source,
                    skip_calls=resolve_types,
                    emit_handler_intents=resolve_types,
                )
                if result is None:
                    stats["skipped"] += 1
                    return

                # Normalise paths to repo-relative form.
                # Parser emits absolute paths in both fqn and file_path; if we
                # leave fqn absolute, the CONTAINS_FILE edge below (which uses
                # relative path) would not match this File node and Postgres
                # would create an orphan "Unknown" placeholder — duplicating
                # every indexed file.
                for node in result.nodes:
                    if str(fpath) in node.fqn:
                        node.fqn = node.fqn.replace(str(fpath), rel_path)
                    if node.file_path == str(fpath):
                        node.file_path = rel_path
                for rel in result.relationships:
                    if str(fpath) in rel.from_fqn:
                        rel.from_fqn = rel.from_fqn.replace(str(fpath), rel_path)
                    if str(fpath) in rel.to_fqn:
                        rel.to_fqn = rel.to_fqn.replace(str(fpath), rel_path)

                # Handler intents hold the endpoint FQN — normalise and accumulate
                # so the resolver can write HANDLED_BY edges with repo-relative
                # from_fqn that actually matches the Endpoint node.
                if handler_intents is not None and getattr(result, "handler_intents", None):
                    for intent in result.handler_intents:
                        normalized_endpoint = intent.endpoint_fqn
                        normalized_file = intent.file_path
                        if str(fpath) in normalized_endpoint:
                            normalized_endpoint = normalized_endpoint.replace(str(fpath), rel_path)
                        if normalized_file == str(fpath):
                            normalized_file = rel_path
                        handler_intents.append(HandlerIntent(
                            endpoint_fqn=normalized_endpoint,
                            target_class_fqn=intent.target_class_fqn,
                            target_method=intent.target_method,
                            file_path=normalized_file,
                            line=intent.line,
                        ))

                # Clear old data for this file, then upsert new
                await self._store.clear_file(rel_path, repo)
                await self._store.upsert_nodes(result.nodes)
                await self._store.upsert_relationships(result.relationships)

                # Link file to repo
                file_fqn = f"{repo}::{rel_path}"
                await self._store.upsert_relationships([
                    CodeRelationship(
                        from_fqn=f"repo::{repo}",
                        to_fqn=file_fqn,
                        rel_type="CONTAINS_FILE",
                    )
                ])

                stats["indexed"] += 1
            except Exception as exc:
                log.error("Error indexing %s: %s", rel_path, exc)
                stats["errors"] += 1

    def _collect_files(self, root: Path):
        """Yield all source files under root, skipping ignored directories."""
        for dirpath, dirnames, filenames in os.walk(root):
            # Prune skipped directories in-place
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]

            for fname in filenames:
                ext = Path(fname).suffix.lower()
                if ext in EXTENSION_TO_LANGUAGE:
                    yield Path(dirpath) / fname
