"""Checks a workflow against what Modal holds before it is sent there.

Without this, a missing model or custom node is only discovered after a GPU
container has cold-started. The checks here need nothing but the listing from
the CPU-only ``get_volume_status`` function, so they are fast and free.

For every model a workflow references the outcome is one of:

- already on the Modal volume: nothing to do;
- present on the local disk: upload it before running;
- nowhere: reject the prompt with a ComfyUI-style validation error.

This module runs only inside the local ComfyUI process and is not shipped to
the Modal images.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

MODEL_EXTENSIONS: Final[tuple[str, ...]] = (
    ".safetensors", ".sft", ".ckpt", ".pt", ".pt2", ".pth", ".bin", ".gguf", ".onnx", ".pkl",
)

ComboPredicate = Callable[[str, str], bool]
# (class_type, input_name, value) -> the local ComfyUI lists this value in the dropdown.
LocalOptionPredicate = Callable[[str, str, str], bool]


@dataclass(frozen=True, slots=True)
class ModelReference:
    node_id: str
    class_type: str
    input_name: str
    value: str


@dataclass(frozen=True, slots=True)
class LocalModel:
    folder: str
    path: str
    abs_path: Path
    size: int

    @property
    def key(self) -> str:
        return f"{self.folder}/{self.path}"


@dataclass(frozen=True, slots=True)
class ModelPlan:
    uploads: tuple[LocalModel, ...]
    missing: tuple[ModelReference, ...]
    # ``folder/path`` keys of every referenced model that is, or after the
    # uploads will be, on the Modal volume.
    required: tuple[str, ...] = ()


def looks_like_model(value: object) -> bool:
    return isinstance(value, str) and value.lower().endswith(MODEL_EXTENSIONS)


def iter_model_references(
    workflow: Mapping[str, object],
    is_combo: ComboPredicate,
) -> list[ModelReference]:
    """Find inputs that select a model file.

    An input counts when its value has a model file extension and ``is_combo``
    confirms the node declares that input as a dropdown. Free-text inputs that
    merely end in ``.pt`` are therefore ignored.
    """
    references: list[ModelReference] = []
    for node_id, node in workflow.items():
        if not isinstance(node, Mapping):
            continue
        class_type = node.get("class_type")
        inputs = node.get("inputs")
        if not isinstance(class_type, str) or not isinstance(inputs, Mapping):
            continue
        for input_name, value in inputs.items():
            if not looks_like_model(value):
                continue
            if not is_combo(class_type, str(input_name)):
                continue
            references.append(ModelReference(str(node_id), class_type, str(input_name), value))
    return references


def remote_model_keys(model_files: Iterable[Mapping[str, object]]) -> frozenset[str]:
    """``folder/path`` keys for a ``get_volume_status`` listing.

    Accepts both the recursive ``model_files`` entries (``path``) and the older
    one-level ``models`` entries (``name``).
    """
    keys: set[str] = set()
    for item in model_files:
        folder = item.get("folder")
        path = item.get("path", item.get("name"))
        if isinstance(folder, str) and isinstance(path, str):
            keys.add(f"{folder}/{_normalize(path)}")
    return frozenset(keys)


def find_remote_key(remote_keys: Iterable[str], value: str) -> str | None:
    """The remote ``folder/path`` key that is ``value`` inside some model folder."""
    suffix = "/" + _normalize(value)
    matches = sorted(key for key in remote_keys if key.endswith(suffix))
    return matches[0] if matches else None


def remote_has(remote_keys: Iterable[str], value: str) -> bool:
    """True when some remote file is ``value`` inside any model folder."""
    return find_remote_key(remote_keys, value) is not None


def locate_local_model(
    value: str,
    search_roots: Sequence[Path],
    models_root: Path,
) -> LocalModel | None:
    """Find a real (non-empty) local file for a workflow model value.

    ``search_roots`` are the directories ComfyUI searches for models. The
    returned folder/path say where the file belongs on the Modal volume: files
    under ``models_root`` keep their layout, files from other roots go into a
    folder named after their root directory.
    """
    relative = _safe_relative(value)
    if relative is None:
        return None
    try:
        models_root_resolved = models_root.resolve()
    except OSError:
        models_root_resolved = models_root

    for root in search_roots:
        candidate = root / relative
        try:
            if not candidate.is_file():
                continue
            size = candidate.stat().st_size
            resolved = candidate.resolve()
        except OSError:
            continue
        if size == 0:
            continue
        try:
            inside = resolved.relative_to(models_root_resolved)
        except ValueError:
            inside = None
        if inside is not None and len(inside.parts) >= 2:
            folder, path = inside.parts[0], "/".join(inside.parts[1:])
        else:
            folder, path = root.name, relative.as_posix()
        if not folder:
            continue
        return LocalModel(folder=folder, path=path, abs_path=candidate, size=size)
    return None


def plan_models(
    workflow: Mapping[str, object],
    remote_keys: Iterable[str],
    search_roots: Sequence[Path],
    models_root: Path,
    is_combo: ComboPredicate,
    is_local_option: LocalOptionPredicate | None = None,
) -> ModelPlan:
    """Sort the workflow's model references into uploads and missing models.

    ``is_local_option`` guards against false alarms: a value the local ComfyUI
    offers in its dropdown exists on this machine even when it is not in a
    model folder (some custom nodes keep files in their own directory, which is
    synced with the node). Such values are left for Modal to validate.
    """
    remote = frozenset(remote_keys)
    uploads: dict[str, LocalModel] = {}
    missing: list[ModelReference] = []
    required: dict[str, None] = {}
    for reference in iter_model_references(workflow, is_combo):
        local = locate_local_model(reference.value, search_roots, models_root)
        # A model already on the volume is never uploaded again, even when the
        # local copy lives in a different folder (e.g. clip/ vs text_encoders/).
        remote_key = find_remote_key(remote, reference.value)
        if remote_key is not None:
            required.setdefault(remote_key)
            continue
        if local is not None:
            uploads.setdefault(local.key, local)
            required.setdefault(local.key)
            continue
        if is_local_option is not None and is_local_option(
            reference.class_type, reference.input_name, reference.value,
        ):
            continue
        missing.append(reference)
    return ModelPlan(
        uploads=tuple(uploads.values()),
        missing=tuple(missing),
        required=tuple(required),
    )


def extract_model_urls(ui_workflow: object) -> dict[str, dict[str, str]]:
    """Download hints embedded in a UI-format workflow.

    ComfyUI templates list the models they need, either at the top level or in
    each node's ``properties``, as ``{"name", "url", "directory"}``. Returns
    ``{name: {"url", "directory"}}`` for entries with an http(s) URL.
    """
    found: dict[str, dict[str, str]] = {}
    if not isinstance(ui_workflow, Mapping):
        return found

    def collect(entries: object) -> None:
        if not isinstance(entries, list):
            return
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            name, url = entry.get("name"), entry.get("url")
            if not isinstance(name, str) or not isinstance(url, str):
                continue
            if not url.startswith(("http://", "https://")):
                continue
            directory = entry.get("directory")
            found.setdefault(
                name,
                {"url": url, "directory": directory if isinstance(directory, str) else ""},
            )

    def walk(graph: Mapping[str, object]) -> None:
        collect(graph.get("models"))
        nodes = graph.get("nodes")
        if isinstance(nodes, list):
            for node in nodes:
                if isinstance(node, Mapping):
                    properties = node.get("properties")
                    if isinstance(properties, Mapping):
                        collect(properties.get("models"))

    walk(ui_workflow)
    definitions = ui_workflow.get("definitions")
    if isinstance(definitions, Mapping):
        subgraphs = definitions.get("subgraphs")
        if isinstance(subgraphs, list):
            for subgraph in subgraphs:
                if isinstance(subgraph, Mapping):
                    walk(subgraph)
    return found


def missing_model_downloads(
    missing: Iterable[ModelReference],
    urls: Mapping[str, Mapping[str, str]],
) -> list[dict[str, str]]:
    """Batch-install items for the missing models that have a known URL."""
    downloads: dict[str, dict[str, str]] = {}
    for reference in missing:
        name = Path(_normalize(reference.value)).name
        hint = urls.get(reference.value) or urls.get(name)
        if not hint or not hint.get("directory"):
            continue
        downloads.setdefault(
            name,
            {"url": hint["url"], "filename": name, "save_path": hint["directory"]},
        )
    return list(downloads.values())


def missing_model_node_errors(
    missing: Iterable[ModelReference],
) -> dict[str, dict[str, object]]:
    """ComfyUI ``node_errors`` entries for models found neither locally nor on Modal."""
    node_errors: dict[str, dict[str, object]] = {}
    for reference in missing:
        entry = node_errors.setdefault(
            reference.node_id,
            {"errors": [], "dependent_outputs": [], "class_type": reference.class_type},
        )
        entry["errors"].append(
            {
                "type": "value_not_in_list",
                "message": "Model not found locally or on Modal",
                "details": f"{reference.input_name}: '{reference.value}'",
                "extra_info": {
                    "input_name": reference.input_name,
                    "received_value": reference.value,
                },
            },
        )
    return node_errors


def missing_node_error(node_id: str, class_type: str) -> dict[str, object]:
    """ComfyUI error body for a node type that is not installed."""
    return {
        "type": "missing_node_type",
        "message": f"Node '{class_type}' not found. The custom node may not be installed.",
        "details": f"Node ID '#{node_id}'",
        "extra_info": {"node_id": node_id, "class_type": class_type},
    }


def validation_error(details: str = "") -> dict[str, object]:
    return {
        "type": "prompt_outputs_failed_validation",
        "message": "Prompt outputs failed validation",
        "details": details,
        "extra_info": {},
    }


def _normalize(value: str) -> str:
    return value.replace("\\", "/").lstrip("/")


def _safe_relative(value: str) -> Path | None:
    relative = Path(value.replace("\\", "/"))
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        return None
    return relative
