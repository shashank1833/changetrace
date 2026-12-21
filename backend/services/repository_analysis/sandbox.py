from __future__ import annotations

import logging
import os
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("changetrace.sandbox")


class SandboxViolationError(RuntimeError):
    """Raised when repository parsing exceeds configured CPU, memory, or size safety limits."""

    pass


@dataclass
class SandboxLimits:
    max_file_size_bytes: int = 5_000_000  # 5 MB
    max_total_bytes: int = 100_000_000  # 100 MB
    max_files_count: int = 5_000
    max_scan_seconds: float = 60.0
    memory_limit_mb: int = 1024
    max_open_files: int = 1024

    @classmethod
    def from_settings(cls, settings: object | None = None) -> SandboxLimits:
        if settings is None:
            from apps.api.changetrace_api.config import get_settings

            settings = get_settings()
        return cls(
            max_file_size_bytes=int(getattr(settings, "sandbox_max_file_size_bytes", 5_000_000)),
            max_total_bytes=int(getattr(settings, "sandbox_max_total_bytes", 100_000_000)),
            max_files_count=int(getattr(settings, "sandbox_max_files_count", 5_000)),
            max_scan_seconds=float(getattr(settings, "sandbox_max_scan_seconds", 60.0)),
            memory_limit_mb=int(getattr(settings, "sandbox_memory_limit_mb", 1024)),
            max_open_files=int(getattr(settings, "sandbox_max_open_files", 1024)),
        )


class ParserSandbox:
    """Enforces configured repository size, path, and scan-time boundaries."""

    def __init__(self, limits: SandboxLimits | None = None) -> None:
        self.limits = limits or SandboxLimits.from_settings()

    def validate_path(self, path: Path, root: Path) -> Path:
        """Verify that path does not escape the repository boundary via symlinks or traversal."""
        resolved = path.resolve()
        resolved_root = root.resolve()
        try:
            resolved.relative_to(resolved_root)
        except ValueError:
            raise SandboxViolationError(f"Symlink or path traversal outside repository root: {path}") from None
        return resolved

    def check_file_size(self, path: Path) -> int:
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise SandboxViolationError(f"Cannot stat file {path}: {exc}") from exc
        if size > self.limits.max_file_size_bytes:
            raise SandboxViolationError(
                f"File {path.name} exceeds max size ({size} > {self.limits.max_file_size_bytes} bytes)"
            )
        return size

    def check_binary_content(self, text: str, file_name: str = "") -> None:
        """Reject binary/NUL-byte payloads before indexing."""
        if "\x00" in text:
            raise SandboxViolationError(f"Binary/NUL content rejected in {file_name or 'file'}")

    def check_scan_timeout(self, scan_started_at: float) -> None:
        """Enforce wall-clock scan timeout across repository traversal."""
        elapsed = time.monotonic() - scan_started_at
        if elapsed > self.limits.max_scan_seconds:
            raise SandboxViolationError(
                f"Repository scan exceeded max duration ({elapsed:.2f}s > {self.limits.max_scan_seconds:.2f}s)"
            )

    def iter_files(self, root: Path, ignored_directories: set[str], scan_started_at: float) -> Iterator[Path]:
        """Yield repository files in stable order with bounded directory enumeration."""
        root = root.resolve()
        pending = [root]
        visited_entries = 0
        max_entries = max(1, self.limits.max_files_count * 2)
        while pending:
            self.check_scan_timeout(scan_started_at)
            directory = pending.pop()
            subdirectories: list[Path] = []
            files: list[Path] = []
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        self.check_scan_timeout(scan_started_at)
                        if entry.name.startswith("."):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name in ignored_directories:
                                continue
                            subdirectories.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            files.append(Path(entry.path))
                        else:
                            continue
                        visited_entries += 1
                        if visited_entries > max_entries:
                            raise SandboxViolationError(
                                f"Repository exceeds max traversal entry count ({max_entries})"
                            )
            except OSError as exc:
                raise SandboxViolationError(f"Cannot enumerate repository directory {directory.name}: {exc}") from exc

            subdirectories.sort(key=lambda path: path.name, reverse=True)
            files.sort(key=lambda path: path.name)
            pending.extend(subdirectories)
            yield from files

    def apply_process_limits(self) -> None:
        """Apply OS limits when called inside a dedicated parser process.

        Do not call this from the API process: resource limits apply to the whole
        process and can interfere with unrelated requests.
        """
        if sys.platform != "win32":
            try:
                import resource

                mem_limit = self.limits.memory_limit_mb * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_AS, (mem_limit, mem_limit))
                if hasattr(resource, "RLIMIT_NOFILE"):
                    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
                    target = min(self.limits.max_open_files, hard) if hard > 0 else self.limits.max_open_files
                    if target > 0 and (soft <= 0 or target < soft):
                        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
                logger.info("Configured POSIX resource limits (RLIMIT_AS=%sMB)", self.limits.memory_limit_mb)
            except Exception as exc:
                logger.debug("Could not set POSIX resource limits: %s", exc)
