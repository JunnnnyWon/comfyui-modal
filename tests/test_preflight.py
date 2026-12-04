"""Preflight decides, per referenced model: already remote, upload, or missing."""
from __future__ import annotations

import pathlib

from preflight import (
    extract_model_urls,
    iter_model_references,
    locate_local_model,
    missing_model_downloads,
    missing_model_node_errors,
    plan_models,
    remote_has,
    remote_model_keys,
)


def _always_combo(_class_type: str, _input_name: str) -> bool:
    return True


def _write(path: pathlib.Path, data: bytes = b"weights") -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_iter_model_references_requires_a_dropdown_input() -> None:
    workflow = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "sd.safetensors"}},
        "2": {"class_type": "Note", "inputs": {"text": "see model.pt", "path": "notes.pt"}},
        "3": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "steps": 20}},
    }

    refs = iter_model_references(workflow, lambda class_type, _name: class_type != "Note")

    assert [(r.node_id, r.input_name, r.value) for r in refs] == [("1", "ckpt_name", "sd.safetensors")]


def test_remote_keys_and_suffix_lookup() -> None:
    keys = remote_model_keys([
        {"folder": "loras", "path": "sdxl/detail.safetensors", "size": 1},
        {"folder": "checkpoints", "name": "sd.safetensors", "size": 1},
    ])

    assert keys == {"loras/sdxl/detail.safetensors", "checkpoints/sd.safetensors"}
    assert remote_has(keys, "sd.safetensors")
    assert remote_has(keys, "sdxl\\detail.safetensors")
    assert not remote_has(keys, "detail2.safetensors")
    # A longer name must not match a shorter remote file by accident.
    assert not remote_has(keys, "xsd.safetensors")


def test_locate_local_model_keeps_layout_under_models_root(tmp_path: pathlib.Path) -> None:
    models = tmp_path / "models"
    _write(models / "loras" / "sdxl" / "detail.safetensors")
    _write(models / "ultralytics" / "bbox" / "face.pt")
    (models / "loras" / "modal-cloud.safetensors").touch()
    roots = [models / "loras", models / "ultralytics" / "bbox"]

    nested = locate_local_model("sdxl/detail.safetensors", roots, models)
    assert nested is not None
    assert (nested.folder, nested.path) == ("loras", "sdxl/detail.safetensors")

    deep_root = locate_local_model("face.pt", roots, models)
    assert deep_root is not None
    assert (deep_root.folder, deep_root.path) == ("ultralytics", "bbox/face.pt")

    # Zero-byte placeholders and path escapes are never treated as local models.
    assert locate_local_model("modal-cloud.safetensors", roots, models) is None
    assert locate_local_model("../loras/sdxl/detail.safetensors", roots, models) is None


def test_locate_local_model_outside_models_root_uses_root_name(tmp_path: pathlib.Path) -> None:
    models = tmp_path / "models"
    models.mkdir()
    extra = tmp_path / "external" / "checkpoints"
    _write(extra / "big.safetensors")

    found = locate_local_model("big.safetensors", [extra], models)

    assert found is not None
    assert (found.folder, found.path) == ("checkpoints", "big.safetensors")


def test_plan_models_sorts_references_into_upload_remote_and_missing(
    tmp_path: pathlib.Path,
) -> None:
    models = tmp_path / "models"
    _write(models / "checkpoints" / "local-only.safetensors")
    _write(models / "vae" / "both.safetensors")
    _write(models / "clip" / "other-folder.safetensors")
    workflow = {
        "1": {"class_type": "Loader", "inputs": {"a": "local-only.safetensors"}},
        "2": {"class_type": "Loader", "inputs": {"a": "both.safetensors"}},
        "3": {"class_type": "Loader", "inputs": {"a": "remote-only.safetensors"}},
        "4": {"class_type": "Loader", "inputs": {"a": "nowhere.safetensors"}},
        "5": {"class_type": "Loader", "inputs": {"a": "local-only.safetensors"}},
        "6": {"class_type": "Loader", "inputs": {"a": "other-folder.safetensors"}},
    }
    remote = remote_model_keys([
        {"folder": "vae", "path": "both.safetensors"},
        {"folder": "loras", "path": "remote-only.safetensors"},
        {"folder": "text_encoders", "path": "other-folder.safetensors"},
    ])
    roots = [models / "checkpoints", models / "vae", models / "clip"]

    plan = plan_models(workflow, remote, roots, models, _always_combo)

    assert [m.key for m in plan.uploads] == ["checkpoints/local-only.safetensors"]
    # Everything the remote must be able to see: the upload plus what is already there.
    assert plan.required == (
        "checkpoints/local-only.safetensors",
        "vae/both.safetensors",
        "loras/remote-only.safetensors",
        "text_encoders/other-folder.safetensors",
    )
    assert [(r.node_id, r.value) for r in plan.missing] == [("4", "nowhere.safetensors")]


def test_extract_model_urls_reads_top_level_node_and_subgraph_hints() -> None:
    ui_workflow = {
        "models": [{"name": "top.safetensors", "url": "https://x/top", "directory": "vae"}],
        "nodes": [
            {"properties": {"models": [
                {"name": "node.safetensors", "url": "https://x/node", "directory": "loras"},
                {"name": "bad.safetensors", "url": "file:///etc/passwd", "directory": "loras"},
            ]}},
            {"properties": {}},
        ],
        "definitions": {"subgraphs": [
            {"nodes": [{"properties": {"models": [
                {"name": "sub.safetensors", "url": "https://x/sub", "directory": "checkpoints"},
            ]}}]},
        ]},
    }

    urls = extract_model_urls(ui_workflow)

    assert urls == {
        "top.safetensors": {"url": "https://x/top", "directory": "vae"},
        "node.safetensors": {"url": "https://x/node", "directory": "loras"},
        "sub.safetensors": {"url": "https://x/sub", "directory": "checkpoints"},
    }
    assert extract_model_urls(None) == {}


def test_missing_models_become_downloads_and_node_errors() -> None:
    workflow = {
        "4": {"class_type": "Loader", "inputs": {"a": "known.safetensors", "b": "unknown.safetensors"}},
    }
    missing = iter_model_references(workflow, _always_combo)
    urls = {"known.safetensors": {"url": "https://x/known", "directory": "checkpoints"}}

    assert missing_model_downloads(missing, urls) == [
        {"url": "https://x/known", "filename": "known.safetensors", "save_path": "checkpoints"},
    ]
    errors = missing_model_node_errors(missing)
    assert set(errors) == {"4"}
    assert errors["4"]["class_type"] == "Loader"
    assert [e["extra_info"]["input_name"] for e in errors["4"]["errors"]] == ["a", "b"]
    assert all(e["type"] == "value_not_in_list" for e in errors["4"]["errors"])


def test_plan_models_trusts_values_the_local_dropdown_offers(tmp_path: pathlib.Path) -> None:
    """A node-private file is not in any model folder but is still valid locally."""
    models = tmp_path / "models"
    models.mkdir()
    workflow = {
        "1": {"class_type": "Loader", "inputs": {"a": "private.pt"}},
        "2": {"class_type": "Loader", "inputs": {"a": "nowhere.pt"}},
    }

    plan = plan_models(
        workflow, frozenset(), [], models, _always_combo,
        lambda _class_type, _input_name, value: value == "private.pt",
    )

    assert plan.uploads == ()
    assert [r.value for r in plan.missing] == ["nowhere.pt"]
