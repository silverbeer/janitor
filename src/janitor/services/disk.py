"""Disk service: usage stats and large file/directory discovery."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from pathlib import Path

from janitor.models.disk import CargoCleanResult, DiskUsage, FileEntry
from janitor.services.shell import ShellRunner

__all__ = ["CARGO_HINT", "KNOWN_OFFENDERS", "DiskService", "categorize", "without_nested"]

#: ``st_blocks`` is always in 512-byte units, whatever the filesystem block size.
_BLOCK_SIZE = 512

#: Directory-name → category for highlighting common offenders.
_CATEGORY_DIRS: dict[str, str] = {
    "node_modules": "node_modules",
    ".venv": "python-cache",
    "venv": "python-cache",
    "__pycache__": "python-cache",
    ".mypy_cache": "python-cache",
    ".pytest_cache": "python-cache",
    ".ruff_cache": "python-cache",
    "Downloads": "downloads",
    "target": "build-artifact",
    "dist": "build-artifact",
    "build": "build-artifact",
    ".next": "build-artifact",
    ".gradle": "build-artifact",
    "Library/Caches": "cache",
    ".cache": "cache",
    ".npm": "cache",
    "ms-playwright": "cache",
    ".docker": "docker",
    "Logs": "logs",
}


#: Known space sinks a scan of the home folder's immediate children cannot see
#: (SB-1992): ``~/Library`` as a whole has no category, so ``Library/Caches``
#: never showed. Path under home -> (category, what to do). Report only.
KNOWN_OFFENDERS: dict[str, tuple[str, str]] = {
    "Library/Caches": (
        "cache",
        "app caches and updater staging; clear an app's folder while the app is quit",
    ),
    ".cache/uv": ("uv-cache", "`uv cache prune` — waits while any `uv run` holds the lock"),
    ".npm": ("cache", "`npm cache clean --force`"),
    "Library/Developer/CoreSimulator": ("xcode", "`xcrun simctl delete unavailable`"),
    "Library/Developer/Xcode/DerivedData": ("xcode", "Xcode build output; safe to delete"),
    ".local/share/claude/versions": ("tool-versions", "managed by Claude Code — report only"),
}


#: Shown beside every Rust ``target/`` jt finds (SB-2064).
CARGO_HINT = "Rust build output; `jt disk cargo-clean` runs `cargo clean`"


def without_nested(entries: list[FileEntry]) -> list[FileEntry]:
    """Drop entries inside another listed entry, so a total counts bytes once."""
    paths = [e.path for e in entries]
    return [e for e in entries if not any(p != e.path and e.path.is_relative_to(p) for p in paths)]


def categorize(path: Path) -> str | None:
    """Classify ``path`` into a known offender category, if any."""
    parts = path.parts
    for needle, category in _CATEGORY_DIRS.items():
        # Multi-component needles ("Library/Caches") must match as a contiguous run.
        seq = tuple(needle.split("/"))
        if any(parts[i : i + len(seq)] == seq for i in range(len(parts) - len(seq) + 1)):
            return category
    if path.suffix in {".log"}:
        return "logs"
    return None


class DiskService:
    """Inspect disk usage and scan for large files and directories."""

    def __init__(self, runner: ShellRunner | None = None) -> None:
        #: Only :meth:`cargo_clean` shells out; every other method is read-only.
        self.runner = runner

    def usage(self, path: Path | None = None) -> DiskUsage:
        """Return filesystem usage for ``path`` (defaults to root)."""
        target = path or Path("/")
        total, used, free = shutil.disk_usage(target)
        return DiskUsage(path=target, total=total, used=used, free=free)

    def largest_files(
        self,
        roots: list[Path],
        *,
        top_n: int = 20,
        min_size: int = 0,
    ) -> list[FileEntry]:
        """Walk ``roots`` and return the largest files by size."""
        entries: list[FileEntry] = []
        for root in roots:
            for file_path, size in self._iter_files(root, min_size=min_size):
                entries.append(
                    FileEntry(
                        path=file_path,
                        size=size,
                        is_dir=False,
                        category=categorize(file_path),
                    )
                )
        entries.sort(key=lambda e: e.size, reverse=True)
        return entries[:top_n]

    def known_offenders(self, home: Path, *, min_size: int = 0) -> list[FileEntry]:
        """Size each :data:`KNOWN_OFFENDERS` location that exists under ``home``."""
        entries: list[FileEntry] = []
        for relative, (category, hint) in KNOWN_OFFENDERS.items():
            path = home / relative
            if path.is_symlink() or not path.is_dir():
                continue
            size = self._dir_size(path)
            if size >= min_size:
                entries.append(
                    FileEntry(path=path, size=size, is_dir=True, category=category, hint=hint)
                )
        return entries

    def largest_dirs(
        self,
        roots: list[Path],
        *,
        top_n: int = 20,
        min_size: int = 0,
    ) -> list[FileEntry]:
        """Return the largest immediate subdirectories under ``roots``."""
        entries: list[FileEntry] = []
        for root in roots:
            if not root.is_dir():
                continue
            root_dev = self._device(root)
            for child in self._safe_iterdir(root):
                if child.is_symlink() or not child.is_dir():
                    continue
                if self._device(child) != root_dev:
                    continue
                size = self._dir_size(child)
                if size < min_size:
                    continue
                entries.append(
                    FileEntry(
                        path=child,
                        size=size,
                        is_dir=True,
                        category=categorize(child),
                    )
                )
        entries.sort(key=lambda e: e.size, reverse=True)
        return entries[:top_n]

    def cargo_targets(self, roots: list[Path], *, min_size: int = 0) -> list[FileEntry]:
        """Rust ``target/`` dirs in each root and its immediate children (SB-2064).

        Cargo never garbage-collects ``target/``: every toolchain or dependency
        bump leaves the previous build behind, and a GPUI app reached 46 GB.
        A repo lives one level below ``~/gitrepos``, so a scan of ``~``'s
        immediate children never saw it. Only a ``target`` beside a
        ``Cargo.toml`` counts: a folder merely called ``target`` may be data.
        """
        entries: list[FileEntry] = []
        seen: set[Path] = set()
        for root in roots:
            if not root.is_dir():
                continue
            root_dev = self._device(root)
            for project in [root, *self._safe_iterdir(root)]:
                target = project / "target"
                if target in seen or not (project / "Cargo.toml").is_file():
                    continue
                if target.is_symlink() or not target.is_dir():
                    continue
                if self._device(target) != root_dev:
                    continue
                seen.add(target)
                size = self._dir_size(target)
                if size >= min_size:
                    entries.append(
                        FileEntry(
                            path=target,
                            size=size,
                            is_dir=True,
                            category="cargo-target",
                            hint=CARGO_HINT,
                        )
                    )
        entries.sort(key=lambda e: e.size, reverse=True)
        return entries

    def cargo_clean(self, target: FileEntry) -> CargoCleanResult:
        """Run ``cargo clean`` for the project that owns ``target``.

        ``--manifest-path`` rather than a working directory: the runner has no
        ``cwd``, and the manifest names the project unambiguously. Mutating, so
        ``--dry-run`` reports what would be freed and deletes nothing.
        """
        if self.runner is None:
            msg = "cargo_clean needs a ShellRunner"
            raise RuntimeError(msg)
        manifest = target.path.parent / "Cargo.toml"
        result = self.runner.run(
            ["cargo", "clean", "--manifest-path", str(manifest)],
            mutating=True,
            timeout=600.0,
        )
        if not result.ok:
            return CargoCleanResult(
                path=target.path,
                size_before=target.size,
                error=(result.stderr or result.stdout).strip() or f"exit {result.returncode}",
            )
        if self.runner.dry_run:
            return CargoCleanResult(path=target.path, size_before=target.size, dry_run=True)
        after = self._dir_size(target.path) if target.path.is_dir() else 0
        return CargoCleanResult(path=target.path, size_before=target.size, size_after=after)

    @staticmethod
    def _safe_iterdir(path: Path) -> list[Path]:
        try:
            return list(path.iterdir())
        except PermissionError, OSError:
            return []

    @staticmethod
    def _device(path: Path) -> int | None:
        try:
            return path.stat().st_dev
        except OSError:
            return None

    @staticmethod
    def _allocated(stat: os.stat_result) -> int:
        """Bytes actually on disk — a sparse VM image counts what it stores, not its cap."""
        return stat.st_blocks * _BLOCK_SIZE

    @staticmethod
    def _walk_one_fs(root: Path, root_dev: int) -> Iterator[tuple[str, list[str]]]:
        """``os.walk`` that, like ``du -x``, never descends into another mount.

        A mount under the scan root is not local usage, and may not even be local:
        ``~/Library/Developer/CoreDevice/DeviceFS`` is a live view of an iPhone.
        """
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            kept = []
            for d in dirnames:
                if d == ".git":
                    continue
                try:
                    if os.lstat(os.path.join(dirpath, d)).st_dev != root_dev:
                        continue
                except OSError:
                    continue
                kept.append(d)
            dirnames[:] = kept
            yield dirpath, filenames

    def _iter_files(self, root: Path, *, min_size: int) -> list[tuple[Path, int]]:
        found: list[tuple[Path, int]] = []
        root_dev = self._device(root)
        if root_dev is None:
            return found
        for dirpath, filenames in self._walk_one_fs(root, root_dev):
            for name in filenames:
                fp = Path(dirpath) / name
                try:
                    stat = fp.lstat()
                except OSError, ValueError:
                    continue
                size = self._allocated(stat)
                if size >= min_size:
                    found.append((fp, size))
        return found

    def _dir_size(self, root: Path) -> int:
        root_dev = self._device(root)
        if root_dev is None:
            return 0
        total = 0
        seen: set[int] = set()
        for dirpath, filenames in self._walk_one_fs(root, root_dev):
            for name in filenames:
                try:
                    stat = (Path(dirpath) / name).lstat()
                except OSError, ValueError:
                    continue
                # Hardlinked files (uv's cache is full of them) count once, as du does.
                if stat.st_nlink > 1:
                    if stat.st_ino in seen:
                        continue
                    seen.add(stat.st_ino)
                total += self._allocated(stat)
        return total
