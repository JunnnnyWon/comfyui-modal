"""Local zero-byte placeholders for models stored on the Modal volume.

ComfyUI only lists model files it can see on local disk, so a model that lives
only on the Modal volume never shows up in node dropdowns. For each such model
we create an empty ``modal-<filename>`` file in the matching local ``models/``
folder. Before a workflow is sent to Modal, the ``modal-`` prefix is stripped
again so the remote ComfyUI loads the real file.

Safety rules:
- Only zero-byte ``modal-*`` files are ever treated as placeholders, so a real
  model file is never deleted or overwritten.
- Folder and file names coming from the remote listing must be a single plain
  path component; anything else is ignored.

This module runs only inside the local ComfyUI process and is not shipped to
the Modal images.
"""
from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

PLACEHOLDER_PREFIX: Final[str] = "modal-"


@dataclass(frozen=True, slots=True)
class PlaceholderSyncResult:
    created: tuple[str, ...]
    removed: tuple[str, ...]

    @property
    def changed(self) -> bool:
        return bool(self.created or self.removed)


def placeholder_name(filename: str) -> str:
    return f"{PLACEHOLDER_PREFIX}{filename}"


def is_placeholder(path: Path) -> bool:
    try:
        return (
            path.name.startswith(PLACEHOLDER_PREFIX)
            and path.is_file()
            and path.stat().st_size == 0
        )
    except OSError:
        return False


def local_reference(models_root: Path, folder: str, filename: str) -> str | None:
    """Return how a remote model is visible locally.

    ``"file"``: a real (non-empty) local copy exists under the same name.
    ``"placeholder"``: a ``modal-`` placeholder exists.
    ``None``: ComfyUI cannot see the model locally.
    """
    if not (_is_plain_name(folder) and _is_plain_name(filename)):
        return None
    local_dir = models_root / folder
    if _is_real_file(local_dir / filename):
        return "file"
    if is_placeholder(local_dir / placeholder_name(filename)):
        return "placeholder"
    return None


def create_placeholder(models_root: Path, folder: str, filename: str) -> Path | None:
    """Create ``models_root/folder/modal-<filename>`` if it is needed.

    Returns the placeholder path when one exists after the call, or ``None``
    when no placeholder is needed (a real local copy exists) or allowed
    (invalid name, or a non-empty file already uses the placeholder name).
    """
    if not (_is_plain_name(folder) and _is_plain_name(filename)):
        return None
    local_dir = models_root / folder
    if _is_real_file(local_dir / filename):
        return None
    dest = local_dir / placeholder_name(filename)
    if dest.exists():
        return dest if is_placeholder(dest) else None
    local_dir.mkdir(parents=True, exist_ok=True)
    dest.touch()
    return dest


def remove_placeholder(models_root: Path, folder: str, filename: str) -> bool:
    """Remove the placeholder for a model. Never removes non-empty files."""
    if not (_is_plain_name(folder) and _is_plain_name(filename)):
        return False
    dest = models_root / folder / placeholder_name(filename)
    if not is_placeholder(dest):
        return False
    dest.unlink()
    return True


def sync_placeholders(
    models_root: Path,
    remote_models: Iterable[Mapping[str, object]],
    folders: Iterable[str] | None = None,
) -> PlaceholderSyncResult:
    """Make local placeholders match a listing of remote models.

    ``remote_models`` items need ``folder`` and ``name`` keys. Missing
    placeholders are created. Stale ones (no longer on the remote, or now
    shadowed by a real local copy) are removed, but only inside ``folders``.
    Pass ``folders`` when the listing covers only some folders; ``None`` means
    the listing is complete and every local folder is checked.
    """
    expected: set[tuple[str, str]] = set()
    for item in remote_models:
        folder = item.get("folder")
        name = item.get("name")
        if isinstance(folder, str) and isinstance(name, str):
            if _is_plain_name(folder) and _is_plain_name(name):
                expected.add((folder, name))

    created: list[str] = []
    for folder, name in sorted(expected):
        dest = models_root / folder / placeholder_name(name)
        if dest.exists():
            continue
        if create_placeholder(models_root, folder, name) is not None:
            created.append(f"{folder}/{dest.name}")

    if folders is None:
        scope = [p.name for p in _subdirectories(models_root)]
    else:
        scope = [f for f in folders if _is_plain_name(f)]

    removed: list[str] = []
    for folder in sorted(set(scope)):
        local_dir = models_root / folder
        if not local_dir.is_dir():
            continue
        for path in sorted(local_dir.iterdir()):
            if not is_placeholder(path):
                continue
            real_name = path.name[len(PLACEHOLDER_PREFIX):]
            shadowed = _is_real_file(local_dir / real_name)
            if (folder, real_name) not in expected or shadowed:
                path.unlink()
                removed.append(f"{folder}/{path.name}")

    return PlaceholderSyncResult(created=tuple(created), removed=tuple(removed))


def collect_placeholder_names(models_root: Path) -> frozenset[str]:
    """Names of all placeholder files directly inside ``models_root/<folder>/``."""
    names: set[str] = set()
    for local_dir in _subdirectories(models_root):
        try:
            entries = list(local_dir.iterdir())
        except OSError:
            continue
        names.update(path.name for path in entries if is_placeholder(path))
    return frozenset(names)


def strip_placeholder_prefixes(
    workflow: dict[str, object],
    placeholder_names: Iterable[str],
) -> dict[str, object]:
    """Return a copy of an API-format workflow with placeholder names replaced.

    Only input values that exactly match an existing placeholder file name are
    rewritten, so unrelated strings that happen to start with ``modal-`` (for
    example a SaveImage ``filename_prefix``) are left alone.
    """
    names = frozenset(placeholder_names)
    prepared = copy.deepcopy(workflow)
    if not names:
        return prepared
    for node in prepared.values():
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for key, value in inputs.items():
            if isinstance(value, str) and value in names:
                inputs[key] = value[len(PLACEHOLDER_PREFIX):]
    return prepared


def _is_plain_name(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value not in (".", "..")
        and "/" not in value
        and "\\" not in value
        and "\0" not in value
    )


def _is_real_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _subdirectories(root: Path) -> list[Path]:
    try:
        return [p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")]
    except OSError:
        return []
