from __future__ import annotations

import hashlib
import io
import shutil
import subprocess
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from services.repository_analysis.sandbox import ParserSandbox, SandboxViolationError


@dataclass(frozen=True)
class Snapshot:
    id: str
    repository: str
    commit_sha: str
    path: Path


class SnapshotService:
    def __init__(self, sandbox: ParserSandbox | None = None) -> None:
        self.sandbox = sandbox or ParserSandbox()

    def from_local(self, path: Path) -> Snapshot:
        resolved = path.resolve()
        if not resolved.is_dir():
            raise ValueError("Repository path must be a directory")
        content_digest = self._directory_hash(resolved, self.sandbox)
        commit = self._git_sha(resolved) or content_digest
        snapshot_id = f"snap-{content_digest[:12]}"
        return Snapshot(snapshot_id, resolved.name, commit, resolved)

    def clone_github(
        self, clone_url: str, access_token: str | None = None, workspace_root: Path | None = None
    ) -> Snapshot:
        if not clone_url.startswith("https://github.com/"):
            raise ValueError("Only HTTPS GitHub URLs are accepted")
        directory = str(workspace_root.resolve()) if workspace_root else None
        target = Path(mkdtemp(prefix="changetrace-snapshot-", dir=directory))
        url = clone_url
        if access_token:
            url = clone_url.replace("https://", f"https://x-access-token:{access_token}@", 1)
        try:
            subprocess.run(
                ["git", "clone", "--depth", "1", "--", url, str(target)],
                check=True,
                capture_output=True,
                text=True,
                timeout=180,
            )
        except Exception as exc:
            shutil.rmtree(target, ignore_errors=True)
            err_text = exc.stderr if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
            clean_msg = err_text.replace(access_token, "[REDACTED]") if access_token else err_text
            raise RuntimeError(f"Git clone failed: {clean_msg}") from None
        try:
            return self.from_local(target)
        except Exception:
            shutil.rmtree(target, ignore_errors=True)
            raise

    def materialize_git_ref(self, repository: Path, commit_sha: str) -> tuple[Snapshot, TemporaryDirectory[str]]:
        if not commit_sha or not all(character in "0123456789abcdefABCDEF" for character in commit_sha):
            raise ValueError("Git comparison must resolve to a commit SHA")
        temporary = TemporaryDirectory(prefix="changetrace-ref-")
        target = Path(temporary.name)
        try:
            archive = subprocess.run(
                ["git", "-C", str(repository), "archive", "--format=tar", commit_sha],
                check=True,
                capture_output=True,
                timeout=60,
            ).stdout
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
                bundle.extractall(target, filter="data")
        except Exception:
            temporary.cleanup()
            raise
        snapshot = Snapshot(
            id=f"snap-{commit_sha[:12]}",
            repository=repository.resolve().name,
            commit_sha=commit_sha,
            path=target,
        )
        return snapshot, temporary

    @staticmethod
    def _git_sha(path: Path) -> str | None:
        try:
            result = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, timeout=5
            )
            return result.stdout.strip()
        except (subprocess.SubprocessError, OSError):
            return None

    @staticmethod
    def _directory_hash(path: Path, sandbox: ParserSandbox | None = None) -> str:
        path = path.resolve()
        digest = hashlib.sha256()
        ignored = {".git", "node_modules", ".venv", "venv", "dist", "build", "coverage", "__pycache__", ".emergent"}
        limits = sandbox or ParserSandbox()
        started_at = time.monotonic()
        total_bytes = 0
        file_count = 0
        for file in limits.iter_files(path, ignored, started_at):
            limits.check_scan_timeout(started_at)
            safe_file = limits.validate_path(file, path)
            size = limits.check_file_size(safe_file)
            if file_count >= limits.limits.max_files_count:
                raise SandboxViolationError(f"Repository exceeds max file count ({limits.limits.max_files_count})")
            if total_bytes + size > limits.limits.max_total_bytes:
                raise SandboxViolationError(
                    f"Repository exceeds max total size ({limits.limits.max_total_bytes} bytes)"
                )
            relative = safe_file.relative_to(path)
            digest.update(relative.as_posix().encode())
            file_bytes = 0
            try:
                with safe_file.open("rb") as content:
                    while chunk := content.read(1024 * 1024):
                        file_bytes += len(chunk)
                        total_bytes += len(chunk)
                        if file_bytes > limits.limits.max_file_size_bytes:
                            raise SandboxViolationError(
                                f"File {safe_file.name} exceeds max size "
                                f"({limits.limits.max_file_size_bytes} bytes)"
                            )
                        if total_bytes > limits.limits.max_total_bytes:
                            raise SandboxViolationError(
                                f"Repository exceeds max total size ({limits.limits.max_total_bytes} bytes)"
                            )
                        digest.update(chunk)
            except OSError as exc:
                raise SandboxViolationError(f"Cannot read repository file {safe_file.name}: {exc}") from exc
            file_count += 1
        return digest.hexdigest()
