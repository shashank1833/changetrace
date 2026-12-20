from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

from changetrace_schemas import ChangeSet

from .analyzer import IGNORED_PARTS, SUPPORTED_SUFFIXES, IndexedRepository, RepositoryAnalyzer

logger = logging.getLogger("changetrace.incremental")


@dataclass
class IncrementalIndexResult:
    index: IndexedRepository
    reused_files: int
    reindexed_files: int
    duration_seconds: float
    fallback_used: bool = False
    invalidated_calls: int = 0


class IncrementalIndexer:
    """Incremental index reuse with safe cross-file relationship rebuilding and full-analysis fallback."""

    def __init__(self, analyzer: RepositoryAnalyzer | None = None) -> None:
        self.analyzer = analyzer or RepositoryAnalyzer()

    def update(
        self,
        base_index: IndexedRepository,
        new_root: Path,
        new_snapshot_id: str,
        new_commit_sha: str,
        repository_id: str = "unknown",
        change_set: ChangeSet | None = None,
    ) -> IncrementalIndexResult:
        started = time.perf_counter()
        new_root = new_root.resolve()

        if not new_root.exists() or not new_root.is_dir():
            raise ValueError(f"New repository path does not exist: {new_root}")

        try:
            return self._incremental_scan(
                base_index=base_index,
                new_root=new_root,
                new_snapshot_id=new_snapshot_id,
                new_commit_sha=new_commit_sha,
                repository_id=repository_id,
                change_set=change_set,
                started=started,
            )
        except Exception as exc:
            logger.warning(
                "Incremental indexing failed, safely falling back to full analysis: %s",
                exc,
                exc_info=True,
            )
            fallback_index = self.analyzer.scan(
                new_root, new_snapshot_id, new_commit_sha, repository_id=repository_id
            )
            return IncrementalIndexResult(
                index=fallback_index,
                reused_files=0,
                reindexed_files=len(fallback_index.file_text),
                duration_seconds=round(time.perf_counter() - started, 4),
                fallback_used=True,
            )

    def _incremental_scan(
        self,
        base_index: IndexedRepository,
        new_root: Path,
        new_snapshot_id: str,
        new_commit_sha: str,
        repository_id: str,
        change_set: ChangeSet | None,
        started: float,
    ) -> IncrementalIndexResult:
        if not base_index.file_text:
            raise ValueError("Base index is empty")

        new_index = IndexedRepository(
            root=new_root,
            snapshot_id=new_snapshot_id,
            commit_sha=new_commit_sha,
            repository_id=repository_id,
        )

        current_files: dict[str, Path] = {}
        import os
        paths: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(new_root):
            dirnames[:] = sorted([d for d in dirnames if d not in IGNORED_PARTS and not d.startswith(".")])
            for filename in filenames:
                paths.append(Path(dirpath) / filename)
        paths.sort()
        for path in paths:
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in SUPPORTED_SUFFIXES:
                continue
            rel = path.relative_to(new_root).as_posix()
            current_files[rel] = path

        # Identify explicitly changed, added, and deleted files
        explicit_changed_files: set[str] = set()
        if change_set:
            for item in change_set.files:
                if item.new_path:
                    explicit_changed_files.add(item.new_path)
                if item.old_path:
                    explicit_changed_files.add(item.old_path)

        deleted_files = set(base_index.file_text.keys()) - set(current_files.keys())

        reused_count = 0
        reindexed_count = 0
        files_to_reindex: list[tuple[str, Path, str]] = []

        # Pre-group base index entries by file path for O(F + N) reuse
        from collections import defaultdict
        evidence_by_file: dict[str, list] = defaultdict(list)
        for ev in base_index.evidence:
            evidence_by_file[ev.location.file].append(ev)
        components_by_file: dict[str, list] = defaultdict(list)
        for comp in base_index.components:
            components_by_file[comp.location.file].append(comp)
        imports_by_file: dict[str, list] = defaultdict(list)
        for imp in base_index.imports:
            imports_by_file[imp[0]].append(imp)
        calls_by_file: dict[str, list] = defaultdict(list)
        for call in base_index.calls:
            calls_by_file[call[2]].append(call)

        import time as _time

        from services.repository_analysis.sandbox import SandboxViolationError
        scan_started_at = _time.monotonic()
        total_bytes = 0
        file_count = 0
        sandbox = self.analyzer.sandbox

        for rel, path in current_files.items():
            try:
                sandbox.check_scan_timeout(scan_started_at)
            except SandboxViolationError as exc:
                new_index.parse_warnings.append(str(exc))
                break
            try:
                sandbox.validate_path(path, new_root)
                file_size = sandbox.check_file_size(path)
            except SandboxViolationError as exc:
                new_index.parse_warnings.append(f"Sandbox limit exceeded for {path}: {exc}")
                continue
            if file_count >= sandbox.limits.max_files_count:
                new_index.parse_warnings.append(f"Reached max file scan count limit ({sandbox.limits.max_files_count})")
                break
            if total_bytes + file_size > sandbox.limits.max_total_bytes:
                new_index.parse_warnings.append(
                    f"Reached max repository size limit ({sandbox.limits.max_total_bytes} bytes)"
                )
                break
            try:
                text = path.read_text(encoding="utf-8")
                sandbox.check_binary_content(text, path.name)
            except (UnicodeDecodeError, OSError, SandboxViolationError) as exc:
                new_index.parse_warnings.append(f"Skipped {path}: {exc}")
                continue
            total_bytes += file_size
            file_count += 1

            is_changed = (
                rel in explicit_changed_files
                or rel not in base_index.file_text
                or base_index.file_text[rel] != text
            )

            if not is_changed:
                # Strong evidence invariant check: verify line bounds match text
                lines = text.splitlines()
                file_evidence = evidence_by_file.get(rel, [])
                evidence_valid = all(
                    0 <= ev.location.line_start - 1 and ev.location.line_end <= len(lines)
                    for ev in file_evidence
                )

                if not evidence_valid:
                    files_to_reindex.append((rel, path, text))
                    continue

                reused_count += 1
                new_index.file_text[rel] = text

                for ev in file_evidence:
                    new_index.evidence.append(
                        ev.model_copy(
                            update={
                                "repository_snapshot_id": new_snapshot_id,
                                "commit_sha": new_commit_sha,
                                "repository_id": repository_id,
                            }
                        )
                    )
                for comp in components_by_file.get(rel, []):
                    new_index.components.append(comp.model_copy())
                new_index.imports.extend(imports_by_file.get(rel, []))
                new_index.calls.extend(calls_by_file.get(rel, []))
                self.analyzer._index_terms(new_index, rel, text)
            else:
                files_to_reindex.append((rel, path, text))

        total_files = len(current_files)
        if total_files > 0 and (len(files_to_reindex) / total_files) > 0.60:
            raise ValueError(
                f"Too many modified files ({len(files_to_reindex)}/{total_files}); falling back to full scan"
            )

        # Parse reindexed files using unified RepositoryAnalyzer.index_file
        for rel, path, text in files_to_reindex:
            reindexed_count += 1
            self.analyzer.index_file(new_index, rel, path.suffix.lower(), text)

        # Rebuild and sanitize cross-file relationships:
        # Purge imports and calls that point to deleted files or vanished symbols
        invalidated_calls_count = 0
        valid_imports = []
        for imp in new_index.imports:
            _source_file, mod_name = imp[0], imp[1]
            # Check if imported module matches a deleted file
            if any(mod_name in dfile or dfile.startswith(mod_name) for dfile in deleted_files):
                continue
            valid_imports.append(imp)
        new_index.imports = valid_imports

        valid_calls = []
        for caller, called, file in new_index.calls:
            # Check if call was defined in a deleted file
            if file in deleted_files:
                invalidated_calls_count += 1
                continue
            valid_calls.append((caller, called, file))
        new_index.calls = valid_calls

        if not new_index.components:
            raise ValueError("Incremental indexing produced zero components")

        duration = round(time.perf_counter() - started, 4)
        return IncrementalIndexResult(
            index=new_index,
            reused_files=reused_count,
            reindexed_files=reindexed_count,
            duration_seconds=duration,
            fallback_used=False,
            invalidated_calls=invalidated_calls_count,
        )

    def save_cache(self, cache_file: Path, index: IndexedRepository) -> None:
        """Persist indexed repository metadata to disk cache."""
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "snapshot_id": index.snapshot_id,
                "commit_sha": index.commit_sha,
                "repository_id": index.repository_id,
                "file_text": index.file_text,
                "imports": index.imports,
                "calls": index.calls,
                "components": [c.model_dump(mode="json") for c in index.components],
                "evidence": [e.model_dump(mode="json") for e in index.evidence],
            }
            cache_file.write_text(json.dumps(data), encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed to save index cache to %s: %s", cache_file, exc)

    def load_cache(self, cache_file: Path, root: Path) -> IndexedRepository | None:
        """Load indexed repository from disk cache."""
        if not cache_file.exists():
            return None
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            from changetrace_schemas import Component, Evidence
            index = IndexedRepository(
                root=root,
                snapshot_id=data["snapshot_id"],
                commit_sha=data["commit_sha"],
                repository_id=data.get("repository_id", "unknown"),
            )
            index.file_text = data.get("file_text", {})
            index.imports = [tuple(item) for item in data.get("imports", [])]
            index.calls = [tuple(item) for item in data.get("calls", [])]
            index.components = [Component.model_validate(c) for c in data.get("components", [])]
            index.evidence = [Evidence.model_validate(e) for e in data.get("evidence", [])]
            return index
        except Exception as exc:
            logger.warning("Failed to load index cache from %s: %s", cache_file, exc)
            return None
