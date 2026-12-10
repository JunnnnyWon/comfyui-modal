"""Incremental sync of local custom nodes to the Modal volume.

Each top-level entry of ``custom_nodes/`` (a package directory or a single
``.py`` file) gets a fingerprint. The Modal volume keeps a manifest of the
fingerprints it holds, so only entries that changed are packaged and uploaded.

The fingerprint is built from relative paths, sizes and modification times. It
is cheap to compute and only ever compared against values produced by this same
function, so it does not need to be a content hash.

This module runs only inside the local ComfyUI process and is not shipped to
the Modal images.
"""
from __future__ import annotations

import hashlib
import io
import os
import tarfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

EXCLUDED_DIRS: Final[frozenset[str]] = frozenset(
    {".git", "__pycache__", "node_modules", ".venv", "venv"},
)
EXCLUDED_SUFFIXES: Final[tuple[str, ...]] = (".pyc", ".pyo")
# Files that hold credentials and must never leave the machine.
EXCLUDED_FILES: Final[frozenset[str]] = frozenset({".hf_token", ".env"})


@dataclass(frozen=True, slots=True)
class NodeSyncPlan:
    upload: tuple[str, ...]
    delete: tuple[str, ...]

    @property
    def changed(self) -> bool:
        return bool(self.upload or self.delete)


def is_syncable_entry(path: Path, exclude: Iterable[str] = ()) -> bool:
    """True for a custom node package directory or single-file node."""
    name = path.name
    if name.startswith(".") or name == "__pycache__" or name in set(exclude):
        return False
    if name.endswith(".disabled"):
        return False
    if path.is_dir():
        return True
    return path.is_file() and name.endswith(".py")


def list_local_entries(custom_nodes_root: Path, exclude: Iterable[str] = ()) -> list[str]:
    excluded = set(exclude)
    try:
        entries = sorted(custom_nodes_root.iterdir())
    except OSError:
        return []
    return [p.name for p in entries if is_syncable_entry(p, excluded)]


def fingerprint_entry(path: Path) -> str:
    """Fingerprint a custom node directory or file. Empty string if unreadable."""
    digest = hashlib.sha256()
    try:
        if not path.exists():
            return ""
        if path.is_file():
            stat = path.stat()
            digest.update(f"{path.name}\0{stat.st_size}\0{stat.st_mtime_ns}\n".encode())
            return digest.hexdigest()
        for file_path in _iter_files(path):
            stat = file_path.stat()
            relative = file_path.relative_to(path).as_posix()
            digest.update(f"{relative}\0{stat.st_size}\0{stat.st_mtime_ns}\n".encode())
    except OSError:
        return ""
    return digest.hexdigest()


def fingerprint_entries(custom_nodes_root: Path, names: Iterable[str]) -> dict[str, str]:
    return {name: fingerprint_entry(custom_nodes_root / name) for name in names}


def plan_sync(
    local: Mapping[str, str],
    remote: Mapping[str, str],
    remote_entries: Iterable[str] = (),
    *,
    mirror: bool = False,
) -> NodeSyncPlan:
    """Decide what to upload and delete.

    ``local`` maps entry name to fingerprint for the entries that should be on
    the volume. ``remote`` is the volume manifest. With ``mirror=True`` every
    remote entry that is not in ``local`` is deleted; otherwise nothing is.
    """
    upload = sorted(
        name
        for name, fingerprint in local.items()
        if fingerprint and remote.get(name) != fingerprint
    )
    delete: list[str] = []
    if mirror:
        known_remote = set(remote) | set(remote_entries)
        delete = sorted(known_remote - set(local))
    return NodeSyncPlan(upload=tuple(upload), delete=tuple(delete))


def build_archive(custom_nodes_root: Path, names: Iterable[str]) -> bytes:
    """Package the named entries into a tar.gz archive."""
    buffer = io.BytesIO()
    # dereference: a node that is symlinked into custom_nodes/ is packaged by content.
    with tarfile.open(fileobj=buffer, mode="w:gz", dereference=True) as tar:
        for name in names:
            path = custom_nodes_root / name
            if path.exists():
                tar.add(str(path), arcname=name, filter=_tar_filter)
    return buffer.getvalue()


def _tar_filter(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
    parts = tarinfo.name.split("/")
    if any(part in EXCLUDED_DIRS for part in parts):
        return None
    if parts[-1] in EXCLUDED_FILES or tarinfo.name.endswith(EXCLUDED_SUFFIXES):
        return None
    return tarinfo


def _iter_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
        for filename in sorted(filenames):
            if filename in EXCLUDED_FILES or filename.endswith(EXCLUDED_SUFFIXES):
                continue
            files.append(Path(current) / filename)
    return files
